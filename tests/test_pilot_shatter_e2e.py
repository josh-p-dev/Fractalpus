"""End-to-end tests for ``fractalpus shatter`` CLI, MCP tool, and SKILL.md (#3474)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.commands import discover_commands
from fractalpus.mcp_server.shatter_tool import (
    call_shatter_tool,
    list_shatter_tools,
    register_shatter_tools,
    unregister_shatter_tools,
)
from fractalpus.mcp_server.tools import MCPToolError, get_tool

REPO_ROOT = Path(__file__).resolve().parents[1]


def _create_multi_module_fixture(root: Path) -> Path:
    """Create a real multi-module Python repository with disjoint subsystems."""
    modules = {
        "pkg/__init__.py": "",
        "pkg/auth/__init__.py": "",
        "pkg/auth/tokens.py": (
            "def issue_token(user_id: str) -> str:\n"
            "    return f'tok:{user_id}'\n"
        ),
        "pkg/auth/service.py": (
            "from pkg.auth.tokens import issue_token\n\n"
            "def authenticate(user_id: str) -> str:\n"
            "    return issue_token(user_id)\n"
        ),
        "pkg/billing/__init__.py": "",
        "pkg/billing/ledger.py": (
            "def record_charge(account_id: str, cents: int) -> dict:\n"
            "    return {'account_id': account_id, 'cents': cents}\n"
        ),
        "pkg/billing/invoice.py": (
            "from pkg.billing.ledger import record_charge\n\n"
            "def charge_invoice(account_id: str, cents: int) -> dict:\n"
            "    return record_charge(account_id, cents)\n"
        ),
        "pkg/notifications/__init__.py": "",
        "pkg/notifications/mailer.py": (
            "def send_email(recipient: str, subject: str) -> bool:\n"
            "    return bool(recipient and subject)\n"
        ),
    }
    for rel, content in modules.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        cwd=str(cwd or REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_pairwise_disjoint_files(slices: list[dict]) -> None:
    seen: dict[str, str] = {}
    for slc in slices:
        sid = str(slc["slice_id"])
        for fpath in slc.get("files") or []:
            assert fpath not in seen, (
                f"File {fpath!r} appears in both {seen[fpath]!r} and {sid!r}"
            )
            seen[fpath] = sid


def test_shatter_command_self_registers() -> None:
    registry = discover_commands()
    assert "shatter" in registry
    spec = registry["shatter"]
    assert spec.group == "orchestration"
    assert spec.dispatch is not None


def test_cli_partition_emits_verified_disjoint_slice_plan(tmp_path: Path) -> None:
    fixture = _create_multi_module_fixture(tmp_path / "repo")
    proc = _run_cli(
        "shatter",
        "partition",
        "--repo-root",
        str(fixture),
        "--goal",
        "Refactor auth, billing, and notifications",
        "--dry-run",
        "--json",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "ShatterSlicePlanV1"
    assert payload["ok"] is True
    assert payload["disjoint_verified"] is True
    assert payload["overlap_count"] == 0
    assert payload["lane_count"] >= 2
    assert len(payload["slices"]) == payload["lane_count"]
    _assert_pairwise_disjoint_files(payload["slices"])


def test_cli_partition_status_handoff_roundtrip(tmp_path: Path) -> None:
    fixture = _create_multi_module_fixture(tmp_path / "repo")
    plan_file = fixture / ".ops" / "custom_plan.json"
    part = _run_cli(
        "shatter",
        "partition",
        "--repo-root",
        str(fixture),
        "--goal",
        "Split modules",
        "--out",
        str(plan_file),
        "--dry-run",
        "--json",
    )
    assert part.returncode == 0, part.stderr
    assert plan_file.is_file()

    stat = _run_cli(
        "shatter",
        "status",
        "--repo-root",
        str(fixture),
        "--plan",
        str(plan_file),
        "--json",
    )
    assert stat.returncode == 0, stat.stderr
    stat_data = json.loads(stat.stdout)
    assert stat_data["found"] is True
    assert stat_data["disjoint_verified"] is True
    assert stat_data["lane_count"] >= 2

    handoff = _run_cli(
        "shatter",
        "handoff",
        "--repo-root",
        str(fixture),
        "--plan",
        str(plan_file),
        "--parent-cid",
        "parent-cid-test",
        "--json",
    )
    assert handoff.returncode == 0, handoff.stderr
    handoff_data = json.loads(handoff.stdout)
    assert handoff_data["schema_version"] == "ShatterHandoffV1"
    assert handoff_data["ok"] is True
    assert handoff_data["parent_cid"] == "parent-cid-test"
    assert handoff_data["slice_count"] == stat_data["lane_count"]


def test_cli_dispatch_defaults_to_dry_run(tmp_path: Path) -> None:
    fixture = _create_multi_module_fixture(tmp_path / "repo")
    proc = _run_cli(
        "shatter",
        "dispatch",
        "--repo-root",
        str(fixture),
        "--goal",
        "Dry dispatch check",
        "--json",
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["action"] == "dispatch"
    assert data["dispatched"] is False
    assert data["execute_requested"] is False
    assert data["plan"]["disjoint_verified"] is True
    assert "bus" in data["launch_command"]
    assert "launch" in data["launch_command"]


def test_mcp_shatter_tool_lifecycle_and_path_guard(tmp_path: Path) -> None:
    fixture = _create_multi_module_fixture(tmp_path / "repo")
    tools = list_shatter_tools()
    assert [t["name"] for t in tools] == ["shatter"]

    registered = register_shatter_tools()
    try:
        assert registered == ["shatter"]
        assert get_tool("shatter") is not None

        result = call_shatter_tool(
            "shatter",
            {
                "action": "partition",
                "goal": "MCP partition check",
                "dry_run": True,
            },
            repo_root=fixture,
        )
        assert result["schema_version"] == "ShatterSlicePlanV1"
        assert result["ok"] is True
        assert result["disjoint_verified"] is True
        _assert_pairwise_disjoint_files(result["slices"])

        with pytest.raises(MCPToolError):
            call_shatter_tool(
                "shatter",
                {"action": "status", "plan_path": "../escape.json"},
                repo_root=fixture,
            )
    finally:
        unregister_shatter_tools()


def test_skill_md_is_autonomic_first() -> None:
    skill_path = REPO_ROOT / "skills" / "shatter" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    assert "PreInvocation" in text
    assert "bus launch" in text
    assert "/shatter" in text
    assert text.index("PreInvocation") < text.index("/shatter")


def test_cli_mcp_subcommand_lists_shatter_tool() -> None:
    proc = _run_cli("shatter", "mcp", "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    assert data["action"] == "mcp"
    assert [t["name"] for t in data["tools"]] == ["shatter"]


@pytest.mark.parametrize(
    ("scope_args", "expected_files"),
    [
        (["--scope", "pkg/auth"], {"pkg/auth/__init__.py", "pkg/auth/service.py", "pkg/auth/tokens.py"}),
        (["--scope", "pkg/auth/"], {"pkg/auth/__init__.py", "pkg/auth/service.py", "pkg/auth/tokens.py"}),
        (["--scope", r"pkg\auth"], {"pkg/auth/__init__.py", "pkg/auth/service.py", "pkg/auth/tokens.py"}),
        (["--scope", r"pkg\auth\\"], {"pkg/auth/__init__.py", "pkg/auth/service.py", "pkg/auth/tokens.py"}),
        (["--scope", "pkg/auth/**"], {"pkg/auth/__init__.py", "pkg/auth/service.py", "pkg/auth/tokens.py"}),
        (["--scope", "pkg/auth/*.py"], {"pkg/auth/__init__.py", "pkg/auth/service.py", "pkg/auth/tokens.py"}),
        (["--scope", r"pkg\notifications\mailer.py"], {"pkg/notifications/mailer.py"}),
        (
            ["--scope", "pkg/auth,pkg/billing"],
            {
                "pkg/auth/__init__.py",
                "pkg/auth/service.py",
                "pkg/auth/tokens.py",
                "pkg/billing/__init__.py",
                "pkg/billing/invoice.py",
                "pkg/billing/ledger.py",
            },
        ),
        (
            ["--scope", "pkg/auth", "--scope", "pkg/billing"],
            {
                "pkg/auth/__init__.py",
                "pkg/auth/service.py",
                "pkg/auth/tokens.py",
                "pkg/billing/__init__.py",
                "pkg/billing/invoice.py",
                "pkg/billing/ledger.py",
            },
        ),
        (
            ["--scope", r"pkg\auth,pkg\billing\ledger.py"],
            {
                "pkg/auth/__init__.py",
                "pkg/auth/service.py",
                "pkg/auth/tokens.py",
                "pkg/billing/ledger.py",
            },
        ),
    ],
)
def test_cli_partition_scope_directories_globs_and_windows_paths(
    tmp_path: Path,
    scope_args: list[str],
    expected_files: set[str],
) -> None:
    fixture = _create_multi_module_fixture(tmp_path / "repo")
    proc = _run_cli(
        "shatter",
        "partition",
        "--repo-root",
        str(fixture),
        *scope_args,
        "--dry-run",
        "--json",
    )
    assert proc.returncode == 0, f"scope={scope_args}\nstderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    assert payload["ok"] is True
    assert payload["disjoint_verified"] is True
    assert payload["overlap_count"] == 0
    assert payload["file_count"] == len(expected_files)
    assert payload["lane_count"] >= 1
    actual_files = {
        fpath
        for slc in payload["slices"]
        for fpath in (slc.get("files") or [])
    }
    assert actual_files == expected_files
    assert all("\\" not in f for f in actual_files)
    _assert_pairwise_disjoint_files(payload["slices"])


def test_expand_scope_globs_rejects_escape_and_normalizes_backslashes(tmp_path: Path) -> None:
    from fractalpus.bus.shatter import expand_scope_globs

    fixture = _create_multi_module_fixture(tmp_path / "repo")
    pycache_file = fixture / "pkg" / "auth" / "__pycache__" / "service.cpython-313.pyc"
    pycache_file.parent.mkdir(parents=True, exist_ok=True)
    pycache_file.write_bytes(b"bytecode")
    expanded = expand_scope_globs(
        fixture,
        [r"pkg\auth", r"pkg\billing\ledger.py"],
        emit_ledger=False,
    )
    assert expanded == [
        "pkg/auth/__init__.py",
        "pkg/auth/service.py",
        "pkg/auth/tokens.py",
        "pkg/billing/ledger.py",
    ]
    assert not any("__pycache__" in path for path in expanded)
    with pytest.raises(ValueError, match="traversal"):
        expand_scope_globs(fixture, [r"..\outside"], emit_ledger=False)

