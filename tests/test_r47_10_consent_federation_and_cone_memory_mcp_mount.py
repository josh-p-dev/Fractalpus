"""Behavioral tests for scripts/mount_living_mcp.py (R47-10 Living MCP mount).

All tests are ``python -I`` safe, avoid hardcoded personal paths, and exercise
real filesystem writes, JSON-RPC stdio calls, capability ledger emission, and
isolated subprocess execution with ``PYTHONPATH=""``.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "mount_living_mcp.py"

CORE_TOOL_CATEGORIES = (
    "status",
    "doctor",
    "memory_query",
    "smartscript",
    "architect",
)


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("mount_living_mcp", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["mount_living_mcp"] = module
    spec.loader.exec_module(module)
    return module


def _missing_categories(tool_names: list[str]) -> list[str]:
    lowered = [name.lower() for name in tool_names]
    return [cat for cat in CORE_TOOL_CATEGORIES if not any(cat in name for name in lowered)]


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _stdio_roundtrip(repo_root: Path, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    from fractalpus.mcp_server.server import MCPServer

    raw_in = "".join(json.dumps(req) + "\n" for req in requests).encode("utf-8")
    out_stream = io.BytesIO()
    server = MCPServer(repo_root=repo_root.resolve())
    server.serve_stdio(in_stream=io.BytesIO(raw_in), out_stream=out_stream)
    lines = [line for line in out_stream.getvalue().decode("utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _isolated_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    return env


def test_constants_and_descriptor_contract(tmp_path: Path) -> None:
    mod = _load_module()
    assert mod.DEFAULT_DESCRIPTOR_REL_PATH == ".ops/mcp_server_descriptor.json"
    assert mod.SERVER_NAME == "fractalpus"

    with pytest.raises(ValueError):
        mod.build_mcp_server_descriptor(tmp_path, command_mode="invalid_mode")

    py_desc = mod.build_mcp_server_descriptor(tmp_path, command_mode="python_module")
    resolved = str(tmp_path.resolve())
    assert py_desc["schema_version"] == "1.0"
    assert py_desc["server_name"] == "fractalpus"
    assert py_desc["isolation"] == "workspace_local"
    assert py_desc["cross_project_leakage_blocked"] is True
    assert py_desc["workspace_root"] == resolved
    assert isinstance(py_desc["tools"], list) and py_desc["tools"]
    assert _missing_categories(py_desc["tools"]) == []

    py_entry = py_desc["mcpServers"]["fractalpus"]
    assert py_entry["command"] == sys.executable
    assert py_entry["args"] == ["-m", "fractalpus", "mcp", "serve", "--repo-root", resolved]
    assert py_entry["cwd"] == resolved
    assert py_entry["env"] == {"PYTHONPATH": ""}
    assert py_entry["transport"] == "stdio"

    cli_desc = mod.build_mcp_server_descriptor(tmp_path, command_mode="cli")
    cli_entry = cli_desc["mcpServers"]["fractalpus"]
    assert cli_entry["command"] == "fractalpus"
    assert cli_entry["args"] == ["mcp", "serve", "--repo-root", resolved]
    assert cli_entry["env"] == {"PYTHONPATH": ""}


def test_idempotent_mount_and_dry_run(tmp_path: Path) -> None:
    mod = _load_module()
    descriptor_path = tmp_path / mod.DEFAULT_DESCRIPTOR_REL_PATH
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"

    dry = mod.mount_living_mcp(tmp_path, dry_run=True, record_ledger=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert not descriptor_path.exists()
    assert not ledger_path.exists()

    first = mod.mount_living_mcp(tmp_path, record_ledger=False)
    assert first["ok"] is True
    assert first["changed"] is True
    assert descriptor_path.is_file()
    first_bytes = descriptor_path.read_bytes()
    first_mtime_ns = descriptor_path.stat().st_mtime_ns

    second = mod.mount_living_mcp(tmp_path, record_ledger=False)
    assert second["ok"] is True
    assert second["changed"] is False
    assert descriptor_path.read_bytes() == first_bytes
    assert descriptor_path.stat().st_mtime_ns == first_mtime_ns


def test_merge_into_existing_mcp_config_preserves_unrelated_entries(tmp_path: Path) -> None:
    mod = _load_module()
    config_path = tmp_path / "external" / "mcp_config.json"
    existing_other = {
        "command": "other-tool",
        "args": ["--flag", "value"],
        "env": {"CUSTOM_VAR": "1"},
    }
    initial = {
        "theme": "dark",
        "custom_flag": True,
        "mcpServers": {
            "other_tool": existing_other,
        },
    }
    _write_json(config_path, initial)

    first = mod.mount_living_mcp(
        tmp_path,
        target_config_path=config_path,
        record_ledger=False,
    )
    assert first["ok"] is True
    assert first["changed"] is True

    merged = _read_json(config_path)
    assert merged["theme"] == "dark"
    assert merged["custom_flag"] is True
    assert merged["mcpServers"]["other_tool"] == existing_other
    assert "fractalpus" in merged["mcpServers"]
    assert merged["mcpServers"]["fractalpus"]["env"] == {"PYTHONPATH": ""}
    assert merged["mcpServers"]["fractalpus"]["cwd"] == str(tmp_path.resolve())

    merged_bytes = config_path.read_bytes()
    merged_mtime_ns = config_path.stat().st_mtime_ns

    second = mod.mount_living_mcp(
        tmp_path,
        target_config_path=config_path,
        record_ledger=False,
    )
    assert second["ok"] is True
    assert second["changed"] is False
    assert config_path.read_bytes() == merged_bytes
    assert config_path.stat().st_mtime_ns == merged_mtime_ns


def test_verify_catches_pythonpath_tampering(tmp_path: Path) -> None:
    mod = _load_module()
    descriptor_path = tmp_path / mod.DEFAULT_DESCRIPTOR_REL_PATH
    mod.mount_living_mcp(tmp_path, record_ledger=False)

    # Non-empty PYTHONPATH
    data = _read_json(descriptor_path)
    data["mcpServers"]["fractalpus"]["env"]["PYTHONPATH"] = "C:/other"
    _write_json(descriptor_path, data)
    res_non_empty = mod.verify_living_mcp_mount(tmp_path, probe_stdio=False)
    assert res_non_empty["ok"] is False
    assert res_non_empty["errors"]

    # Missing PYTHONPATH key
    data = _read_json(descriptor_path)
    del data["mcpServers"]["fractalpus"]["env"]["PYTHONPATH"]
    _write_json(descriptor_path, data)
    res_missing = mod.verify_living_mcp_mount(tmp_path, probe_stdio=False)
    assert res_missing["ok"] is False
    assert res_missing["errors"]


def test_verify_catches_cross_project_repo_root_and_cwd(tmp_path: Path) -> None:
    mod = _load_module()
    repo_dir = tmp_path / "repo_a"
    sibling_dir = tmp_path / "repo_b"
    repo_dir.mkdir()
    sibling_dir.mkdir()
    descriptor_path = repo_dir / mod.DEFAULT_DESCRIPTOR_REL_PATH

    mod.mount_living_mcp(repo_dir, record_ledger=False)
    baseline = _read_json(descriptor_path)

    # Tampered --repo-root
    bad_root = json.loads(json.dumps(baseline))
    args = bad_root["mcpServers"]["fractalpus"]["args"]
    idx = args.index("--repo-root")
    args[idx + 1] = str(sibling_dir.resolve())
    _write_json(descriptor_path, bad_root)
    res_root = mod.verify_living_mcp_mount(repo_dir, probe_stdio=False)
    assert res_root["ok"] is False
    assert res_root["errors"]

    # Tampered cwd
    bad_cwd = json.loads(json.dumps(baseline))
    bad_cwd["mcpServers"]["fractalpus"]["cwd"] = str(sibling_dir.resolve())
    _write_json(descriptor_path, bad_cwd)
    res_cwd = mod.verify_living_mcp_mount(repo_dir, probe_stdio=False)
    assert res_cwd["ok"] is False
    assert res_cwd["errors"]


@pytest.mark.parametrize(
    "bad_command",
    [
        "powershell.exe",
        "cmd",
        "bash",
        "pwsh",
        "fractalpus && whoami",
        "fractalpus; echo pwned",
        "fractalpus | cat",
    ],
)
def test_verify_rejects_shell_wrappers_and_metacharacters(
    tmp_path: Path,
    bad_command: str,
) -> None:
    mod = _load_module()
    descriptor_path = tmp_path / mod.DEFAULT_DESCRIPTOR_REL_PATH
    mod.mount_living_mcp(tmp_path, record_ledger=False)

    data = _read_json(descriptor_path)
    data["mcpServers"]["fractalpus"]["command"] = bad_command
    _write_json(descriptor_path, data)

    res = mod.verify_living_mcp_mount(tmp_path, probe_stdio=False)
    assert res["ok"] is False
    assert res["errors"]


def test_real_stdio_jsonrpc_and_path_traversal_rejection(tmp_path: Path) -> None:
    mod = _load_module()
    mod.mount_living_mcp(tmp_path, record_ledger=False)

    res = mod.verify_living_mcp_mount(tmp_path, probe_stdio=True)
    assert res["ok"] is True, res.get("errors")
    assert res["errors"] == []

    # Independently verify tools/list, fractalpus_status, and fail-closed path traversal.
    responses = _stdio_roundtrip(
        tmp_path,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}},
            },
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "fractalpus_status", "arguments": {}},
            },
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "fractalpus_exorcise", "arguments": {"subpath": "../"}},
            },
        ],
    )
    by_id = {resp["id"]: resp for resp in responses}

    assert "result" in by_id[1]
    tool_names = [t["name"] for t in by_id[2]["result"]["tools"]]
    assert _missing_categories(tool_names) == []
    assert by_id[3]["result"]["isError"] is False
    assert by_id[4]["result"]["isError"] is True


def test_live_capability_ledger_records_invoked_and_effective(tmp_path: Path) -> None:
    mod = _load_module()
    result = mod.mount_living_mcp(tmp_path, verify_live=True, record_ledger=True)
    assert result["ok"] is True
    assert result["verification"]["ok"] is True

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    events = [
        json.loads(line)
        for line in ledger_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    matching = [
        ev
        for ev in events
        if ev.get("capability_id") == "living_mcp_mount" and ev.get("kind") == "mcp_server"
    ]
    states = {ev.get("state") for ev in matching}
    assert "invoked" in states
    assert "effective" in states


def test_cli_isolated_subprocess_verify_and_dry_run(tmp_path: Path) -> None:
    repo_dir = tmp_path / "cli_repo"
    repo_dir.mkdir()

    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT_PATH),
            "--repo",
            str(repo_dir),
            "--verify",
            "--probe-subprocess",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=_isolated_env(),
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["verification"]["ok"] is True

    dry_repo = tmp_path / "dry_repo"
    dry_repo.mkdir()
    dry_proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(SCRIPT_PATH),
            "--repo",
            str(dry_repo),
            "--dry-run",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=_isolated_env(),
        timeout=30,
    )
    assert dry_proc.returncode == 0, f"stdout={dry_proc.stdout}\nstderr={dry_proc.stderr}"
    dry_payload = json.loads(dry_proc.stdout)
    assert dry_payload["ok"] is True
    assert dry_payload["dry_run"] is True
    assert not (dry_repo / ".ops" / "mcp_server_descriptor.json").exists()
    assert not (dry_repo / ".ops" / "capability_ledger.jsonl").exists()
