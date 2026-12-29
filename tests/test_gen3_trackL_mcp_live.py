"""Live unmocked stdio JSON-RPC 2.0 MCP round-trip tests for Gen-3 Track L.

Spawns the real ``python -m fractalpus.mcp_server --repo-root <tmp_repo>``
subprocess over real stdin/stdout pipes (no transport mocks) and validates:
- NDJSON and LSP Content-Length framing
- Curated ``tools/list`` count (18..26) and ``fractalpus_do`` organ schema
- Dynamic ``organ: "list"`` discovery of all 6 Gen-3 organs
- Live ``tools/call`` round-trips for every Gen-3 organ
- Structured ``UNKNOWN_ORGAN`` error response with ``discovered_organs``
- Dynamic cellular discovery contract for ``discover_gen3_organs`` and
  ``discover_tool_modules`` including fail-open error recording
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

EXPECTED_GEN3_ORGANS = (
    "do",
    "cone_context",
    "rsi_cockpit",
    "speculative_race",
    "cerebellum_status",
    "depot_explain",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _spawn_mcp_server(repo_root: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-m", "fractalpus.mcp_server", "--repo-root", str(repo_root)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(_repo_root()),
    )


def _send_ndjson(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    proc.stdin.write(raw)
    proc.stdin.flush()


def _recv_ndjson(proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line, f"Unexpected EOF from MCP server stdout (stderr={_drain_stderr(proc)!r})"
    return json.loads(line.decode("utf-8"))


def _send_content_length(proc: subprocess.Popen[bytes], payload: dict[str, Any]) -> None:
    assert proc.stdin is not None
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
    proc.stdin.write(header + body)
    proc.stdin.flush()


def _recv_content_length(proc: subprocess.Popen[bytes]) -> dict[str, Any]:
    assert proc.stdout is not None
    content_length: int | None = None
    while True:
        line = proc.stdout.readline()
        assert line, f"Unexpected EOF reading LSP header (stderr={_drain_stderr(proc)!r})"
        stripped = line.strip()
        if not stripped:
            break
        key, _, value = stripped.decode("ascii").partition(":")
        if key.lower() == "content-length":
            content_length = int(value.strip())
    assert content_length is not None and content_length > 0, "Missing Content-Length header"
    body = proc.stdout.read(content_length)
    assert len(body) == content_length, "Short read on LSP message body"
    return json.loads(body.decode("utf-8"))


def _drain_stderr(proc: subprocess.Popen[bytes]) -> str:
    if proc.stderr is None or proc.poll() is None:
        return ""
    try:
        return proc.stderr.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _parse_tool_call_json(resp: dict[str, Any]) -> dict[str, Any]:
    assert "error" not in resp, f"Unexpected JSON-RPC error: {resp}"
    result = resp.get("result")
    assert isinstance(result, dict), f"Expected dict result, got {type(result)}"
    content = result.get("content")
    assert isinstance(content, list) and content, f"Expected non-empty content list: {result}"
    text = content[0].get("text")
    assert isinstance(text, str), f"Expected text content item: {content[0]}"
    parsed = json.loads(text)
    assert isinstance(parsed, dict), f"Expected JSON object payload, got {type(parsed)}"
    return parsed


def test_mcp_stdio_ndjson_full_gen3_roundtrip(tmp_path: Path) -> None:
    """Real unmocked NDJSON stdio round-trip covering initialize, tools/list, and all 6 organs."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    proc = _spawn_mcp_server(tmp_path)
    try:
        # 1. initialize
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-gen3-trackL", "version": "1.0.0"},
                },
            },
        )
        init_resp = _recv_ndjson(proc)
        assert init_resp.get("id") == 1
        assert "result" in init_resp
        assert init_resp["result"].get("serverInfo", {}).get("name") == "fractalpus"

        # 2. notifications/initialized
        _send_ndjson(proc, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})

        # 3. tools/list
        _send_ndjson(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        list_resp = _recv_ndjson(proc)
        assert list_resp.get("id") == 2
        tools = list_resp["result"]["tools"]
        assert 18 <= len(tools) <= 26, f"Expected curated 18..26 tools, got {len(tools)}"

        by_name = {t["name"]: t for t in tools}
        assert "fractalpus_do" in by_name
        organ_prop = by_name["fractalpus_do"]["inputSchema"]["properties"]["organ"]
        organ_desc = str(organ_prop.get("description", ""))
        for organ in EXPECTED_GEN3_ORGANS:
            assert organ in organ_desc, f"Organ {organ!r} not advertised in schema: {organ_desc!r}"

        # 4. tools/call organ="list"
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "fractalpus_do",
                    "arguments": {"intent": "list organs", "organ": "list"},
                },
            },
        )
        list_organs_payload = _parse_tool_call_json(_recv_ndjson(proc))
        assert list_organs_payload.get("ok") is True
        discovered_names = {
            item["name"] if isinstance(item, dict) else str(item)
            for item in list_organs_payload.get("organs", [])
        }
        for organ in EXPECTED_GEN3_ORGANS:
            assert organ in discovered_names, f"Missing organ {organ!r} in {discovered_names!r}"

        # 5. tools/call round-trip for each of the 6 Gen-3 organs
        next_id = 10
        for organ in EXPECTED_GEN3_ORGANS:
            _send_ndjson(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": next_id,
                    "method": "tools/call",
                    "params": {
                        "name": "fractalpus_do",
                        "arguments": {
                            "intent": f"probe {organ}",
                            "organ": organ,
                            "dry_run": True,
                        },
                    },
                },
            )
            resp = _recv_ndjson(proc)
            assert resp.get("id") == next_id
            payload = _parse_tool_call_json(resp)
            assert isinstance(payload, dict), f"Organ {organ!r} did not return dict JSON"
            next_id += 1

        # 6. Unknown organ returns structured UNKNOWN_ORGAN error JSON
        _send_ndjson(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {
                    "name": "fractalpus_do",
                    "arguments": {"intent": "probe unknown", "organ": "nonexistent_organ_xyz"},
                },
            },
        )
        unknown_resp = _recv_ndjson(proc)
        assert unknown_resp.get("id") == 99
        unknown_payload = _parse_tool_call_json(unknown_resp)
        assert unknown_payload.get("ok") is False
        assert unknown_payload.get("code") == "UNKNOWN_ORGAN"
        err_discovered = unknown_payload.get("discovered_organs")
        assert isinstance(err_discovered, list)
        for organ in EXPECTED_GEN3_ORGANS:
            assert organ in err_discovered

        assert proc.stdin is not None
        proc.stdin.close()
        rc = proc.wait(timeout=10.0)
        elapsed = time.monotonic() - start
        assert rc == 0, f"Server exited with {rc}, stderr={_drain_stderr(proc)!r}"
        assert elapsed < 30.0, f"MCP round-trip took too long: {elapsed:.2f}s"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_mcp_stdio_content_length_framing(tmp_path: Path) -> None:
    """Real unmocked LSP Content-Length framing round-trip."""
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    proc = _spawn_mcp_server(tmp_path)
    try:
        _send_content_length(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "test-gen3-lsp", "version": "1.0.0"},
                },
            },
        )
        init_resp = _recv_content_length(proc)
        assert init_resp.get("id") == 1
        assert "result" in init_resp

        _send_content_length(
            proc,
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        )

        _send_content_length(
            proc,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        list_resp = _recv_content_length(proc)
        assert list_resp.get("id") == 2
        tools = list_resp["result"]["tools"]
        assert 18 <= len(tools) <= 26

        _send_content_length(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "fractalpus_do",
                    "arguments": {"intent": "list organs", "organ": "list"},
                },
            },
        )
        organs_payload = _parse_tool_call_json(_recv_content_length(proc))
        assert organs_payload.get("ok") is True

        assert proc.stdin is not None
        proc.stdin.close()
        rc = proc.wait(timeout=10.0)
        assert rc == 0, f"Server exited with {rc}, stderr={_drain_stderr(proc)!r}"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


def test_dynamic_gen3_organ_discovery_contract(tmp_path: Path) -> None:
    """Dropping a new organ cell into a temp dir is discovered with zero registry edits."""
    from fractalpus.mcp_server.discovery import discover_gen3_organs

    good_cell = tmp_path / "alpha_probe_organ.py"
    good_cell.write_text(
        'ORGAN_META = {"name": "alpha_probe", "description": "Dynamic test organ", "priority": 50}\n'
        "def handle(args, repo_root):\n"
        '    return {"ok": True, "organ": "alpha_probe", "echo": args.get("intent", "")}\n',
        encoding="utf-8",
    )
    broken_cell = tmp_path / "broken_sample_organ.py"
    broken_cell.write_text("raise RuntimeError('intentional broken organ cell')\n", encoding="utf-8")

    errors: list[dict[str, str]] = []
    organs = discover_gen3_organs(organs_dir=tmp_path, record_errors=errors)
    organ_names = [o["name"] for o in organs]
    assert "alpha_probe" in organ_names
    assert errors, "Expected broken optional organ cell error to be recorded"
    assert any("broken_sample_organ" in str(e) for e in errors)


def test_dynamic_tool_module_discovery_contract(tmp_path: Path) -> None:
    """A module declaring MCP_AUTO_REGISTER = True is discovered without hardcoded names."""
    from fractalpus.mcp_server.discovery import discover_tool_modules

    marker_file = tmp_path / "registered.flag"
    good_mod = tmp_path / "dynamic_sample_tools.py"
    good_mod.write_text(
        "from pathlib import Path\n"
        "MCP_AUTO_REGISTER = True\n"
        "def register_dynamic_sample_tools():\n"
        f"    Path({str(marker_file)!r}).write_text('ok', encoding='utf-8')\n",
        encoding="utf-8",
    )
    broken_mod = tmp_path / "broken_sample_tools.py"
    broken_mod.write_text("raise ImportError('intentional broken tool module')\n", encoding="utf-8")

    errors: list[dict[str, str]] = []
    registered = discover_tool_modules(package_dir=tmp_path, record_errors=errors)
    assert "dynamic_sample_tools" in registered
    assert marker_file.is_file() and marker_file.read_text(encoding="utf-8") == "ok"
    assert errors, "Expected broken optional tool module error to be recorded"
    assert any("broken_sample_tools" in str(e) for e in errors)
