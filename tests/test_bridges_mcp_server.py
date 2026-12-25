"""Behavioral E2E tests for Fractalpus Living-Organism MCP Server & GitHub Actions Bridge."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
from typing import Any

import pytest

import fractalpus
from fractalpus.bridges.gh_actions_bridge import (
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
    write_gh_actions_workflow,
)
from fractalpus.commands.mcp_cmd import COMMAND_SPEC, cmd_mcp, register_parser
from fractalpus.mcp_server.server import (
    JSONRPC_METHOD_NOT_FOUND,
    JSONRPC_PARSE_ERROR,
    MCPServer,
    serve_stdio,
)
from fractalpus.mcp_server.tools import (
    MCPToolError,
    call_tool,
    list_tools,
    register_mcp_tool,
    unregister_mcp_tool,
    validate_safe_repo_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _encode_ndjson(messages: list[dict[str, Any] | str]) -> bytes:
    chunks: list[bytes] = []
    for msg in messages:
        if isinstance(msg, str):
            chunks.append(msg.encode("utf-8") + b"\n")
        else:
            chunks.append(json.dumps(msg).encode("utf-8") + b"\n")
    return b"".join(chunks)


def _decode_ndjson(raw: bytes) -> list[dict[str, Any]]:
    lines = [line for line in raw.decode("utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _encode_content_length(messages: list[dict[str, Any] | str]) -> bytes:
    chunks: list[bytes] = []
    for msg in messages:
        body = msg.encode("utf-8") if isinstance(msg, str) else json.dumps(msg).encode("utf-8")
        chunks.append(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body)
    return b"".join(chunks)


def _decode_content_length(raw: bytes) -> list[dict[str, Any]]:
    stream = io.BytesIO(raw)
    responses: list[dict[str, Any]] = []
    while True:
        header = stream.readline()
        if not header:
            break
        if header in (b"\r\n", b"\n"):
            continue
        assert header.lower().startswith(b"content-length:")
        length = int(header.split(b":", 1)[1].strip())
        blank = stream.readline()
        assert blank in (b"\r\n", b"\n")
        body = stream.read(length)
        responses.append(json.loads(body.decode("utf-8")))
    return responses


@pytest.mark.parametrize("framing", ["ndjson", "content_length"])
def test_mcp_stdio_handshake_and_real_organs_e2e(framing: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Full stdio JSON-RPC 2.0 handshake + real organ tool calls across both framing modes."""
    monkeypatch.setenv("JEV_API_KEY", "")

    requests: list[dict[str, Any]] = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "test"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "fractalpus_status", "arguments": {"include_telemetry": False}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "fractalpus_capabilities", "arguments": {"max_hints": 3}},
        },
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "fractalpus_architect_scan", "arguments": {"top_n": 3, "max_commits": 10}},
        },
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "fractalpus_vitals", "arguments": {"fast_local_only": True}},
        },
    ]

    in_bytes = _encode_ndjson(requests) if framing == "ndjson" else _encode_content_length(requests)
    in_stream = io.BytesIO(in_bytes)
    out_stream = io.BytesIO()

    server = MCPServer(repo_root=REPO_ROOT)
    rc = server.serve_stdio(in_stream, out_stream)
    assert rc == 0
    assert server.initialized is True

    responses = (
        _decode_ndjson(out_stream.getvalue())
        if framing == "ndjson"
        else _decode_content_length(out_stream.getvalue())
    )
    # notifications/initialized produces no response -> 7 responses for 8 messages.
    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5, 6, 7]

    init_res = responses[0]["result"]
    assert init_res["serverInfo"]["name"] == "fractalpus"
    assert init_res["serverInfo"]["version"] == fractalpus.__version__
    assert init_res["capabilities"]["tools"]["listChanged"] is False

    assert responses[1]["result"] == {}

    tool_names = {t["name"] for t in responses[2]["result"]["tools"]}
    for expected in (
        "fractalpus_status",
        "fractalpus_doctor",
        "fractalpus_capabilities",
        "fractalpus_architect_scan",
        "fractalpus_exorcise",
        "fractalpus_smartscript_run",
        "fractalpus_vitals",
    ):
        assert expected in tool_names

    # Every real organ tool call must succeed with valid JSON payload and isError=False.
    for resp in responses[3:]:
        res = resp["result"]
        assert res["isError"] is False
        assert isinstance(res["content"], list) and res["content"][0]["type"] == "text"
        parsed = json.loads(res["content"][0]["text"])
        assert isinstance(parsed, dict)


def test_mcp_error_handling_and_security_fail_closed(tmp_path: Path) -> None:
    """Malformed JSON (-32700), unknown method (-32601), unknown tool, and path-traversal/secret guards."""
    messages: list[dict[str, Any] | str] = [
        "{not valid json",
        {"jsonrpc": "2.0", "id": 10, "method": "nonexistent/method"},
        {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "no_such_tool"}},
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "fractalpus_exorcise", "arguments": {"subpath": "../../etc/passwd"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "fractalpus_exorcise", "arguments": {"subpath": ".env"}},
        },
    ]

    in_stream = io.BytesIO(_encode_ndjson(messages))
    out_stream = io.BytesIO()
    assert serve_stdio(in_stream, out_stream, repo_root=tmp_path) == 0

    responses = _decode_ndjson(out_stream.getvalue())
    assert [r["id"] for r in responses] == [None, 10, 11, 12, 13]

    assert responses[0]["error"]["code"] == JSONRPC_PARSE_ERROR
    assert responses[1]["error"]["code"] == JSONRPC_METHOD_NOT_FOUND
    assert responses[2]["result"]["isError"] is True
    assert responses[3]["result"]["isError"] is True
    assert "traversal" in responses[3]["result"]["content"][0]["text"].lower()
    assert responses[4]["result"]["isError"] is True
    assert "privacy" in responses[4]["result"]["content"][0]["text"].lower()

    with pytest.raises(MCPToolError):
        validate_safe_repo_path("../outside.txt", tmp_path, allow_none=False)
    with pytest.raises(MCPToolError):
        validate_safe_repo_path("secrets/server.key", tmp_path, allow_none=False)
    with pytest.raises(MCPToolError):
        validate_safe_repo_path("cert.pem", tmp_path, allow_none=False)


def test_custom_cellular_tool_registration_dynamic_discovery(tmp_path: Path) -> None:
    """Registering a tool via @register_mcp_tool is picked up dynamically by tools/list & tools/call."""
    tool_name = "_test_dynamic_echo_tool"
    try:

        @register_mcp_tool(
            name=tool_name,
            description="Dynamic echo test tool.",
            input_schema={
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        )
        def _echo(args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
            return {"echo": args.get("message", ""), "root": str(repo_root)}

        assert any(t["name"] == tool_name for t in list_tools())

        server = MCPServer(repo_root=tmp_path)
        list_resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert list_resp is not None
        assert any(t["name"] == tool_name for t in list_resp["result"]["tools"])

        call_resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": {"message": "hello-cellular"}},
            }
        )
        assert call_resp is not None
        assert call_resp["result"]["isError"] is False
        payload = json.loads(call_resp["result"]["content"][0]["text"])
        assert payload["echo"] == "hello-cellular"
        assert Path(payload["root"]).resolve() == tmp_path.resolve()
    finally:
        unregister_mcp_tool(tool_name)


def test_gh_actions_bridge_generator_e2e(tmp_path: Path) -> None:
    """Generate workflow YAML to temp repo, verify valid YAML, zero raw secrets, jobs, and determinism."""
    cfg = WorkflowGenConfig(
        python_version="3.11",
        stacks=("python", "typescript"),
        enable_self_heal=True,
        fail_on_warn=True,
    )
    first = generate_gh_actions_workflow(cfg)
    second = generate_gh_actions_workflow(cfg)
    assert first == second

    validation = validate_workflow_yaml(first)
    assert validation["valid"] is True
    assert validation["errors"] == []

    # Verify required jobs, doctor/hygiene/self-heal steps, and safe secret reference only.
    assert "fractalpus-guard:" in first
    assert "self-healing-triage:" in first
    assert "fractalpus doctor --json --strict" in first
    assert "fractalpus capabilities" in first
    assert "anti_theater_guard.py" in first
    assert "check_public_hygiene.py" in first
    assert "${{ secrets.JEV_API_KEY }}" in first

    receipt = write_gh_actions_workflow(tmp_path, config=cfg)
    assert receipt["written"] is True
    written_file = Path(receipt["path"])
    assert written_file.is_file()
    assert written_file.read_text(encoding="utf-8") == first


def test_mcp_cli_cmd_e2e_unkeyed_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI E2E via mcp_cmd with JEV_API_KEY='' parity."""
    monkeypatch.setenv("JEV_API_KEY", "")
    assert COMMAND_SPEC.name == "mcp"

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)

    # list-tools --json
    ns_list = parser.parse_args(["mcp", "list-tools", "--json"])
    assert cmd_mcp(ns_list) == 0
    listed = json.loads(capsys.readouterr().out)
    assert any(t["name"] == "fractalpus_status" for t in listed["tools"])

    # call fractalpus_status
    ns_call = parser.parse_args(
        ["mcp", "call", "fractalpus_status", "--args-json", '{"include_telemetry": false}', "--repo-root", str(REPO_ROOT)]
    )
    assert cmd_mcp(ns_call) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert isinstance(status_out, dict)

    # gh-action-gen --out ... --enable-self-heal --json
    out_yml = tmp_path / ".github" / "workflows" / "fractalpus-guard.yml"
    ns_gen = parser.parse_args(
        ["mcp", "gh-action-gen", "--repo-root", str(tmp_path), "--out", str(out_yml), "--enable-self-heal", "--json"]
    )
    assert cmd_mcp(ns_gen) == 0
    gen_out = json.loads(capsys.readouterr().out)
    assert gen_out["written"] is True
    assert out_yml.is_file()

    # Direct call_tool parity for read-only exorcise on tmp_path
    exorcise_res = call_tool("fractalpus_exorcise", {"max_files": 20}, repo_root=tmp_path)
    assert exorcise_res["mode"] == "read_only_diagnosis"
    assert exorcise_res["mutated"] is False
