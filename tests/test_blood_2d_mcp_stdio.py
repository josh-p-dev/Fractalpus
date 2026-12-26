"""Real stdio integration, security audit, and benchmark suite for Blood 2D MCP server."""

from __future__ import annotations

import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MCP_PKG_DIR = REPO_ROOT / "fractalpus-native" / "mcp"
PINNED_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")

EXPECTED_TOOLS = {
    "fractalpus_status",
    "fractalpus_memory_query",
    "fractalpus_architect_scan",
    "fractalpus_smartscripts_run",
    "fractalpus_comms_send",
    "fractalpus_federation_status",
}
EXPECTED_RESOURCES = {
    "fractalpus://ops/current",
    "fractalpus://ops/mission",
    "fractalpus://federation/consent",
}


def _resolve_blood_bin() -> str:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    if PINNED_BLOOD_BIN.is_file():
        return str(PINNED_BLOOD_BIN)
    found = shutil.which("blood")
    if found:
        return found
    pytest.skip("Blood compiler binary not available")


def _run_blood(blood_bin: str, db_dir: Path, *args: str, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    cmd = [blood_bin, "--db", str(db_dir), *args]
    return subprocess.run(
        cmd,
        cwd=str(MCP_PKG_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _seed_tmp_repo(tmp_repo: Path) -> None:
    ops = tmp_repo / ".ops"
    (ops / "memory").mkdir(parents=True, exist_ok=True)
    (ops / "smartscripts").mkdir(parents=True, exist_ok=True)
    (ops / "captures").mkdir(parents=True, exist_ok=True)
    (tmp_repo / "src").mkdir(parents=True, exist_ok=True)

    (ops / "CURRENT.md").write_text(
        "# Current State\nWave Blood 2D MCP integration test.\n",
        encoding="utf-8",
    )
    (ops / "MISSION.json").write_text(
        json.dumps({"title": "Stdio Integration Mission", "state": "ACTIVE"}),
        encoding="utf-8",
    )
    (ops / "memory" / "scar.md").write_text(
        "# Scar\nZero-trust federation keeps secrets inside the repo.\n",
        encoding="utf-8",
    )
    (ops / "smartscripts" / "demo.json").write_text(
        json.dumps({"id": "demo", "description": "Read-only demo script"}),
        encoding="utf-8",
    )
    (ops / "captures" / "shot.cul-capture.png").write_bytes(b"synthetic-png-placeholder")
    (ops / "captures" / "trace.json").write_text(
        json.dumps({"marker": "CAPTURE_TRACE_MARKER_DO_NOT_LEAK"}),
        encoding="utf-8",
    )
    (tmp_repo / ".env").write_text(
        "SUPER_SECRET_KEY=do_not_expose_env_marker\n",
        encoding="utf-8",
    )
    (tmp_repo / "src" / "big_file.py").write_text(
        "\n".join(f"line_{i} = {i}" for i in range(450)) + "\n",
        encoding="utf-8",
    )


def _send_rpc(proc: subprocess.Popen[str], message: dict[str, Any]) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(message) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, f"EOF waiting for response to {message!r}"
    return json.loads(line)


def _send_raw_line(proc: subprocess.Popen[str], raw: str) -> dict[str, Any]:
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(raw + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, f"EOF waiting for response to raw line {raw!r}"
    return json.loads(line)


def _parse_tool_payload(rpc_resp: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    result = rpc_resp["result"]
    is_error = bool(result.get("isError", False))
    text = result["content"][0]["text"]
    return is_error, json.loads(text)


@pytest.fixture(scope="module")
def blood_env(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    blood_bin = _resolve_blood_bin()
    db_dir = tmp_path_factory.mktemp("blood_2d_mcp_db")
    build_dir = tmp_path_factory.mktemp("blood_2d_mcp_bin")
    exe_name = "fractalpus_mcp.exe" if sys.platform == "win32" else "fractalpus_mcp"
    exe_path = build_dir / exe_name

    yield {"blood_bin": blood_bin, "db_dir": db_dir, "exe_path": exe_path}

    try:
        _run_blood(blood_bin, db_dir, "cache", "prune", timeout=60)
    except Exception:
        pass


@pytest.fixture(scope="module")
def built_mcp_exe(blood_env: dict[str, Any]) -> Path:
    blood_bin = blood_env["blood_bin"]
    db_dir = blood_env["db_dir"]
    exe_path: Path = blood_env["exe_path"]

    chk = _run_blood(blood_bin, db_dir, "check")
    assert chk.returncode == 0, f"blood check failed:\nSTDOUT:\n{chk.stdout}\nSTDERR:\n{chk.stderr}"

    lnt = _run_blood(blood_bin, db_dir, "lint")
    assert lnt.returncode == 0, f"blood lint failed:\nSTDOUT:\n{lnt.stdout}\nSTDERR:\n{lnt.stderr}"
    lint_out = (lnt.stdout + lnt.stderr).strip()
    assert lint_out == "" or "0 lint findings" in lint_out.lower() or "0 findings" in lint_out.lower(), (
        f"blood lint reported findings:\nSTDOUT:\n{lnt.stdout}\nSTDERR:\n{lnt.stderr}"
    )

    tst = _run_blood(blood_bin, db_dir, "test")
    assert tst.returncode == 0, f"blood test failed:\nSTDOUT:\n{tst.stdout}\nSTDERR:\n{tst.stderr}"

    bld = _run_blood(blood_bin, db_dir, "build", "--release", "-o", str(exe_path))
    assert bld.returncode == 0, f"blood build --release failed:\nSTDOUT:\n{bld.stdout}\nSTDERR:\n{bld.stderr}"
    assert exe_path.is_file(), f"Expected compiled binary at {exe_path}"
    return exe_path


def test_static_security_audit_mcp_sources() -> None:
    blood_files = sorted(MCP_PKG_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found under {MCP_PKG_DIR}"

    combined = ""
    unseeded_re = re.compile(r"\bstd\.(?:Map|Set|OrderedMap)\b")
    for bf in blood_files:
        text = bf.read_text(encoding="utf-8")
        combined += "\n" + text
        assert "std.Unsafe" not in text, f"Forbidden std.Unsafe found in {bf.name}"
        for idx, line in enumerate(text.splitlines(), start=1):
            code = line.split("//", 1)[0]
            assert not unseeded_re.search(code), f"Unseeded map/set type in {bf.name}:{idx}: {line}"

    assert "std.SecureMap" in combined or "decode_secure_map" in combined, (
        "Expected std.SecureMap / decode_secure_map usage in fractalpus-native/mcp"
    )


def test_native_mcp_stdio_end_to_end(built_mcp_exe: Path, tmp_path: Path) -> None:
    tmp_repo = tmp_path / "repo"
    _seed_tmp_repo(tmp_repo)

    proc = subprocess.Popen(
        [str(built_mcp_exe), "--repo-root", str(tmp_repo)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    try:
        # initialize (numeric id)
        init_resp = _send_rpc(
            proc,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        )
        assert init_resp["id"] == 1
        assert init_resp["result"]["protocolVersion"] == "2024-11-05"
        assert init_resp["result"]["serverInfo"]["name"] == "fractalpus-native-mcp"

        # notifications/initialized produces NO response line
        assert proc.stdin is not None
        proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        proc.stdin.flush()

        # ping with string id (also proves notification emitted nothing before it)
        ping_str = _send_rpc(proc, {"jsonrpc": "2.0", "id": "ping-id-1", "method": "ping"})
        assert ping_str["id"] == "ping-id-1"
        assert ping_str["result"] == {}

        # ping with null id
        ping_null = _send_rpc(proc, {"jsonrpc": "2.0", "id": None, "method": "ping"})
        assert ping_null["id"] is None
        assert ping_null["result"] == {}

        # tools/list
        tools_resp = _send_rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        assert EXPECTED_TOOLS.issubset(tool_names)

        # resources/list
        res_resp = _send_rpc(proc, {"jsonrpc": "2.0", "id": 3, "method": "resources/list"})
        res_uris = {r["uri"] for r in res_resp["result"]["resources"]}
        assert EXPECTED_RESOURCES.issubset(res_uris)

        # 1. fractalpus_status
        is_err, payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "fractalpus_status", "arguments": {}}},
            )
        )
        assert not is_err
        assert payload["ok"] is True
        assert "Wave Blood 2D MCP" in payload["current_excerpt"]
        assert "Stdio Integration Mission" in payload["mission_raw"]

        # 2. fractalpus_memory_query
        is_err, payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_memory_query",
                        "arguments": {"query": "federation", "glob": "*.md"},
                    },
                },
            )
        )
        assert not is_err
        raw_mem = json.dumps(payload)
        assert "scar.md" in raw_mem
        assert "do_not_expose_env_marker" not in raw_mem

        # 3. fractalpus_architect_scan
        is_err, payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 12,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_architect_scan",
                        "arguments": {"subpath": "src", "line_threshold": 400},
                    },
                },
            )
        )
        assert not is_err
        assert "big_file.py" in json.dumps(payload)

        # 4. fractalpus_smartscripts_run
        is_err, payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 13,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_smartscripts_run", "arguments": {"mode": "dry_run"}},
                },
            )
        )
        assert not is_err
        assert "demo.json" in json.dumps(payload)

        is_err, _payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 14,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_smartscripts_run", "arguments": {"mode": "execute"}},
                },
            )
        )
        assert is_err

        # 5. fractalpus_comms_send
        is_err, payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 15,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_comms_send",
                        "arguments": {
                            "topic": "wave-2d",
                            "priority": "HIGH",
                            "sender": "pytest",
                            "payload": {"ok": True},
                        },
                    },
                },
            )
        )
        assert not is_err
        assert payload["spooled"] is True
        inbox_files = list((tmp_repo / ".ops" / "bus_inbox").glob("*.json"))
        assert len(inbox_files) == 1
        spool_doc = json.loads(inbox_files[0].read_text(encoding="utf-8"))
        assert spool_doc["topic"] == "wave-2d"

        # 6. fractalpus_federation_status full state machine + redaction
        is_err, st0 = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 20,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_federation_status", "arguments": {"action": "status"}},
                },
            )
        )
        assert not is_err
        assert st0["state"] == "unasked"
        assert st0["auto_consent_prompt"]["required"] is True

        is_err, prev0 = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 21,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {"action": "publish_preview", "peer": "peer-alpha", "content": "hi"},
                    },
                },
            )
        )
        assert not is_err
        assert prev0["allowed"] is False

        is_err, dec = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 22,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_federation_status", "arguments": {"action": "decline"}},
                },
            )
        )
        assert not is_err
        assert dec["state"] == "declined"

        is_err, prev_dec = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 23,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {"action": "publish_preview", "peer": "peer-alpha", "content": "hi"},
                    },
                },
            )
        )
        assert not is_err
        assert prev_dec["allowed"] is False

        is_err, gr = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 24,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {
                            "action": "grant",
                            "peers": ["peer-alpha"],
                            "allow_read": True,
                            "allow_publish": True,
                        },
                    },
                },
            )
        )
        assert not is_err
        assert gr["state"] == "granted"

        # Assemble synthetic secrets dynamically to avoid inline secret scanner hits
        fake_sk = "sk-" + "test1234567890abcdef"
        fake_ghp = "ghp_" + "test1234567890abcdef"
        fake_aiza = "AIza" + "Test1234567890"
        fake_akia = "AKIA" + "1234567890ABCDEF"
        fake_bearer = "Bearer " + "mysecret"
        fake_apikey = "api_key=" + "abc"
        mixed = f"{fake_sk} {fake_ghp} {fake_aiza} {fake_akia} {fake_bearer} {fake_apikey} .ops/captures/shot.cul-capture.png"

        is_err, prev_ok = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 25,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {"action": "publish_preview", "peer": "peer-alpha", "content": mixed},
                    },
                },
            )
        )
        assert not is_err
        assert prev_ok["allowed"] is True
        redacted = prev_ok["redacted_content"]
        assert "[REDACTED]" in redacted
        for leak in (
            "test1234567890abcdef",
            "Test1234567890",
            "1234567890ABCDEF",
            "mysecret",
            ".ops/captures/shot.cul-capture.png",
        ):
            assert leak not in redacted

        is_err, prev_env = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 26,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {
                            "action": "publish_preview",
                            "peer": "peer-alpha",
                            "content": "note",
                            "source_path": ".env",
                        },
                    },
                },
            )
        )
        assert not is_err
        assert prev_env["allowed"] is False
        assert prev_env["source_blocked"] is True

        is_err, prev_beta = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 27,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {"action": "publish_preview", "peer": "peer-beta", "content": "hi"},
                    },
                },
            )
        )
        assert not is_err
        assert prev_beta["allowed"] is False

        # JSON-RPC error cases and path traversal
        assert _send_raw_line(proc, "{bad-json")["error"]["code"] == -32700
        assert _send_rpc(proc, {"jsonrpc": "2.0", "id": 30})["error"]["code"] == -32600
        assert _send_rpc(proc, {"jsonrpc": "2.0", "id": 31, "method": "no/such"})["error"]["code"] == -32601
        trav_err, _trav_payload = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 32,
                    "method": "tools/call",
                    "params": {"name": "fractalpus_architect_scan", "arguments": {"subpath": "../etc"}},
                },
            )
        )
        assert trav_err

        assert proc.stdin is not None
        proc.stdin.close()
        rc = proc.wait(timeout=10)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_security_blocker_regressions(built_mcp_exe: Path, tmp_path: Path) -> None:
    tmp_repo = tmp_path / "sec_repo"
    _seed_tmp_repo(tmp_repo)

    proc = subprocess.Popen(
        [str(built_mcp_exe), "--repo-root", str(tmp_repo)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    try:
        # Initialize session and grant peer-alpha for publish_preview checks
        init_resp = _send_rpc(
            proc,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        )
        assert init_resp["id"] == 1

        is_err, gr = _parse_tool_payload(
            _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_federation_status",
                        "arguments": {
                            "action": "grant",
                            "peers": ["peer-alpha"],
                            "allow_read": True,
                            "allow_publish": True,
                        },
                    },
                },
            )
        )
        assert not is_err
        assert gr["state"] == "granted"

        # 1. JSON-quoted, JSON-escaped, and lowercase PEM secret redaction (dynamically assembled)
        sec_cases = [
            ('{"' + 'api_key' + '": "' + 'supersecretval123' + '"}', "supersecretval123"),
            ('{"' + 'token' + '": "' + 'tokval999' + '"}', "tokval999"),
            ('{"' + 'secret' + '": "' + 'secval888' + '"}', "secval888"),
            ('{"' + 'password' + '": "' + 'pwval777' + '"}', "pwval777"),
            ('\\"' + 'api_key' + '\\": \\"' + 'supersecretval123' + '\\"', "supersecretval123"),
            (
                "-----begin ec " + "private key-----\nMHcCAQEE\n-----end ec " + "private key-----",
                "private key",
            ),
        ]
        rpc_id = 10
        for content, raw_leak in sec_cases:
            is_err, prev = _parse_tool_payload(
                _send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "method": "tools/call",
                        "params": {
                            "name": "fractalpus_federation_status",
                            "arguments": {"action": "publish_preview", "peer": "peer-alpha", "content": content},
                        },
                    },
                )
            )
            rpc_id += 1
            assert not is_err
            assert prev["allowed"] is True
            assert prev["redaction_count"] >= 1
            redacted = prev["redacted_content"]
            assert "[REDACTED]" in redacted
            assert raw_leak not in redacted.lower()

        # 2. .ops/./captures and .ops//captures path normalization bypass tests
        for bypass_dir in (".ops/./captures", ".ops//captures"):
            mem_resp = _send_rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_memory_query",
                        "arguments": {"query": "CAPTURE", "ops_dir": bypass_dir},
                    },
                },
            )
            rpc_id += 1
            mem_err, _mem_payload = _parse_tool_payload(mem_resp)
            assert mem_err is True
            assert "CAPTURE_TRACE_MARKER_DO_NOT_LEAK" not in json.dumps(mem_resp)

            scan_err, _scan_payload = _parse_tool_payload(
                _send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "method": "tools/call",
                        "params": {
                            "name": "fractalpus_architect_scan",
                            "arguments": {"subpath": bypass_dir},
                        },
                    },
                )
            )
            rpc_id += 1
            assert scan_err is True

            bypass_file = f"{bypass_dir}/trace.json"
            is_err, prev_src = _parse_tool_payload(
                _send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "method": "tools/call",
                        "params": {
                            "name": "fractalpus_federation_status",
                            "arguments": {
                                "action": "publish_preview",
                                "peer": "peer-alpha",
                                "content": "note",
                                "source_path": bypass_file,
                            },
                        },
                    },
                )
            )
            rpc_id += 1
            assert not is_err
            assert prev_src["allowed"] is False
            assert prev_src["source_blocked"] is True

            is_err, prev_txt = _parse_tool_payload(
                _send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": rpc_id,
                        "method": "tools/call",
                        "params": {
                            "name": "fractalpus_federation_status",
                            "arguments": {
                                "action": "publish_preview",
                                "peer": "peer-alpha",
                                "content": bypass_file,
                            },
                        },
                    },
                )
            )
            rpc_id += 1
            assert not is_err
            assert prev_txt["redaction_count"] >= 1
            assert bypass_file not in prev_txt["redacted_content"]

        # 3. JSON-RPC protocol hardening tests
        assert _send_rpc(proc, {"jsonrpc": "1.0", "id": 100, "method": "ping"})["error"]["code"] == -32600
        assert _send_rpc(proc, {"jsonrpc": "2.0", "id": True, "method": "ping"})["error"]["code"] == -32600
        assert _send_rpc(proc, {"jsonrpc": "2.0", "id": {}, "method": "ping"})["error"]["code"] == -32600
        assert _send_rpc(proc, {"jsonrpc": "2.0", "id": [], "method": "ping"})["error"]["code"] == -32600

        # 4. Rapid-fire same-topic fractalpus_comms_send spool uniqueness
        sent_seqs = list(range(5))
        for i in sent_seqs:
            is_err, comm = _parse_tool_payload(
                _send_rpc(
                    proc,
                    {
                        "jsonrpc": "2.0",
                        "id": 200 + i,
                        "method": "tools/call",
                        "params": {
                            "name": "fractalpus_comms_send",
                            "arguments": {
                                "topic": "rapid-fire",
                                "priority": "HIGH",
                                "sender": "pytest",
                                "payload": {"seq": i},
                            },
                        },
                    },
                )
            )
            assert not is_err
            assert comm["spooled"] is True

        inbox_files = list((tmp_repo / ".ops" / "bus_inbox").glob("*.json"))
        assert len(inbox_files) == len(sent_seqs)

        assert proc.stdin is not None
        proc.stdin.close()
        rc = proc.wait(timeout=10)
        assert rc == 0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def _measure_server(cmd: list[str], cold_runs: int = 5, ping_iters: int = 100) -> tuple[float, float]:
    cold_ms: list[float] = []
    init_msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"

    for _ in range(cold_runs):
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(init_msg)
            proc.stdin.flush()
            line = proc.stdout.readline()
            t1 = time.perf_counter()
            assert line
            data = json.loads(line)
            assert data["id"] == 1
            cold_ms.append((t1 - t0) * 1000.0)
            proc.stdin.close()
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    rtt_ms: list[float] = []
    proc = subprocess.Popen(
        cmd,
        cwd=str(REPO_ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(init_msg)
        proc.stdin.flush()
        assert proc.stdout.readline()

        for i in range(ping_iters):
            msg = json.dumps({"jsonrpc": "2.0", "id": i + 2, "method": "ping"}) + "\n"
            t0 = time.perf_counter()
            proc.stdin.write(msg)
            proc.stdin.flush()
            line = proc.stdout.readline()
            t1 = time.perf_counter()
            assert line
            rtt_ms.append((t1 - t0) * 1000.0)
        proc.stdin.close()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    return statistics.median(cold_ms), statistics.median(rtt_ms)


def test_benchmark_native_blood_vs_python_mcp(built_mcp_exe: Path, tmp_path: Path) -> None:
    tmp_repo = tmp_path / "bench_repo"
    _seed_tmp_repo(tmp_repo)

    blood_cmd = [str(built_mcp_exe), "--repo-root", str(tmp_repo)]
    py_cmd = [
        sys.executable,
        "-c",
        (
            "from fractalpus.mcp_server.server import serve_stdio; "
            f"raise SystemExit(serve_stdio(repo_root={str(tmp_repo)!r}))"
        ),
    ]

    blood_cold, blood_rtt = _measure_server(blood_cmd, cold_runs=5, ping_iters=100)
    py_cold, py_rtt = _measure_server(py_cmd, cold_runs=5, ping_iters=100)

    print(
        f"\n[MCP BENCHMARK] Blood native: cold_start_median={blood_cold:.2f}ms, ping_rtt_median={blood_rtt:.3f}ms"
        f" | Python stdlib: cold_start_median={py_cold:.2f}ms, ping_rtt_median={py_rtt:.3f}ms"
    )
    assert blood_cold < py_cold, (
        f"Expected Blood native cold start ({blood_cold:.2f}ms) to beat Python ({py_cold:.2f}ms)"
    )
