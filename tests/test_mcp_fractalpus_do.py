"""Behavioral tests for `fractalpus_do` MCP door, progressive stage collapse, and cross-harness parity."""

from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.mcp_server.server import MCPServer
from fractalpus.mcp_server.tools import (
    MCPToolError,
    call_tool,
    filter_tools_for_stage,
    get_active_do_stage,
    get_tool,
    list_tools,
    register_mcp_tool,
    unregister_mcp_tool,
)


def _make_repo(tmp_path: Path) -> Path:
    """Create a minimal workspace with `.ops/` directory."""
    repo = tmp_path / "repo"
    (repo / ".ops").mkdir(parents=True)
    return repo


def _decode_content_length_stream(raw: bytes) -> list[dict[str, Any]]:
    """Decode one or more LSP-style `Content-Length` framed JSON-RPC messages."""
    messages: list[dict[str, Any]] = []
    pos = 0
    total = len(raw)
    while pos < total:
        sep = raw.find(b"\r\n\r\n", pos)
        assert sep != -1, f"Missing header terminator in {raw[pos:]!r}"
        header_block = raw[pos:sep].decode("ascii")
        length = None
        for line in header_block.split("\r\n"):
            if line.lower().startswith("content-length:"):
                length = int(line.split(":", 1)[1].strip())
                break
        assert length is not None, f"Missing Content-Length header in {header_block!r}"
        body_start = sep + 4
        body_end = body_start + length
        body = raw[body_start:body_end]
        assert len(body) == length
        messages.append(json.loads(body.decode("utf-8")))
        pos = body_end
    return messages


def test_fractalpus_do_registration_and_schema_completeness() -> None:
    """`fractalpus_do` is registered with required schema properties plus injected `repo_root`."""
    spec = get_tool("fractalpus_do")
    assert spec is not None
    assert spec.name == "fractalpus_do"
    assert spec.read_only is False
    assert "do" in spec.tags

    tools = list_tools(stage=0)
    entry = next((t for t in tools if t["name"] == "fractalpus_do"), None)
    assert entry is not None

    schema = entry["inputSchema"]
    assert schema["type"] == "object"
    assert "intent" in schema.get("required", [])
    props = schema["properties"]
    for key in (
        "intent",
        "target_paths",
        "dry_run",
        "allow_auto_compose",
        "escape_valve_reason",
        "repo_root",
    ):
        assert key in props, f"Missing schema property: {key}"


@pytest.mark.parametrize(
    "bad_path",
    [
        ".env",
        ".ssh/id_rsa",
        "../outside.py",
    ],
)
def test_fractalpus_do_target_paths_privacy_and_traversal_rejected(
    tmp_path: Path,
    bad_path: str,
) -> None:
    """Hard Privacy Rail and path-traversal attempts in `target_paths` fail closed with `MCPToolError`."""
    repo = _make_repo(tmp_path)
    with pytest.raises(MCPToolError):
        call_tool(
            "fractalpus_do",
            {"intent": "inspect file", "target_paths": [bad_path]},
            repo_root=repo,
        )


def test_fractalpus_do_fail_closed_when_router_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `fractalpus.do_router` is absent, both direct call and JSON-RPC fail closed."""
    repo = _make_repo(tmp_path)
    monkeypatch.setitem(sys.modules, "fractalpus.do_router", None)

    direct = call_tool("fractalpus_do", {"intent": "status check"}, repo_root=repo)
    assert direct["ok"] is False
    assert direct["available"] is False
    assert direct["code"] == "DO_ROUTER_UNAVAILABLE"
    assert direct["effective"] == 0

    server = MCPServer(repo_root=repo)
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "fractalpus_do", "arguments": {"intent": "status check"}},
        }
    )
    assert resp is not None
    result = resp["result"]
    assert result["isError"] is True
    payload = json.loads(result["content"][0]["text"])
    assert payload["ok"] is False
    assert payload["code"] == "DO_ROUTER_UNAVAILABLE"


def test_fractalpus_do_delegation_contract_and_subset_signature(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Delegates exact kwargs to `dispatch_do` and adapts cleanly to subset signatures."""
    repo = _make_repo(tmp_path)
    target = repo / "src" / "demo.py"
    target.parent.mkdir(parents=True)
    target.write_text("x = 1\n", encoding="utf-8")

    captured: dict[str, Any] = {}
    fake_mod = types.ModuleType("fractalpus.do_router")

    def fake_dispatch_do(
        *,
        intent: str,
        repo_root: Path,
        target_paths: list[str] | None = None,
        dry_run: bool = False,
        allow_auto_compose: bool = True,
        escape_valve_reason: str | None = None,
    ) -> dict[str, Any]:
        captured.update(
            {
                "intent": intent,
                "repo_root": repo_root,
                "target_paths": target_paths,
                "dry_run": dry_run,
                "allow_auto_compose": allow_auto_compose,
                "escape_valve_reason": escape_valve_reason,
            }
        )
        return {"ok": True, "status": "routed", "handler": "demo"}

    fake_mod.dispatch_do = fake_dispatch_do  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.do_router", fake_mod)

    out = call_tool(
        "fractalpus_do",
        {
            "intent": "route demo",
            "target_paths": ["src/demo.py"],
            "dry_run": True,
            "allow_auto_compose": False,
            "escape_valve_reason": "test_lease",
        },
        repo_root=repo,
    )
    assert out == {"ok": True, "status": "routed", "handler": "demo"}
    assert json.loads(json.dumps(out)) == out
    assert captured["intent"] == "route demo"
    assert Path(captured["repo_root"]).resolve() == repo.resolve()
    assert captured["target_paths"] == [str(target.resolve())]
    assert captured["dry_run"] is True
    assert captured["allow_auto_compose"] is False
    assert captured["escape_valve_reason"] == "test_lease"

    subset_captured: dict[str, Any] = {}
    subset_mod = types.ModuleType("fractalpus.do_router")

    def subset_dispatch_do(intent: str, repo_root: Path) -> dict[str, Any]:
        subset_captured["intent"] = intent
        subset_captured["repo_root"] = repo_root
        return {"ok": True, "status": "subset_routed"}

    subset_mod.dispatch_do = subset_dispatch_do  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.do_router", subset_mod)

    subset_out = call_tool("fractalpus_do", {"intent": "minimal"}, repo_root=repo)
    assert subset_out == {"ok": True, "status": "subset_routed"}
    assert subset_captured["intent"] == "minimal"
    assert Path(subset_captured["repo_root"]).resolve() == repo.resolve()


def test_progressive_tool_collapse_across_stages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stages 0/1 keep full surface; Stages 2/3 collapse to `fractalpus_do` + essential tools."""
    s0 = list_tools(stage=0)
    s1 = list_tools(stage=1)
    s2 = list_tools(stage=2)
    s3 = list_tools(stage=3)

    names_s0 = {t["name"] for t in s0}
    names_s1 = {t["name"] for t in s1}
    names_s2 = {t["name"] for t in s2}
    names_s3 = {t["name"] for t in s3}

    assert "fractalpus_do" in names_s0
    assert len(s0) == len(s1)
    assert names_s0 == names_s1

    assert len(s2) < len(s0)
    assert len(s3) < len(s0)
    assert "fractalpus_do" in names_s2
    assert "fractalpus_do" in names_s3

    verbose_tools = {
        "fractalpus_exorcise",
        "fractalpus_architect_scan",
        "octopus_brain",
        "octopus_quality",
        "octopus_mesh",
        "wave_compile",
        "blood_bench",
    }
    for vname in verbose_tools:
        if vname in names_s0:
            assert vname not in names_s2, f"{vname} should collapse at stage 2"
            assert vname not in names_s3, f"{vname} should collapse at stage 3"

    # Dynamic future `board_batch` tool is automatically retained at Stage 2/3.
    register_mcp_tool(
        name="board_batch",
        description="Dynamic test board batch tool.",
        tags=("board",),
    )(lambda args, root: {"ok": True})
    try:
        dyn_s2 = {t["name"] for t in filter_tools_for_stage(list_tools(stage=0), 2)}
        dyn_s3 = {t["name"] for t in filter_tools_for_stage(list_tools(stage=0), 3)}
        assert "board_batch" in dyn_s2
        assert "board_batch" in dyn_s3
    finally:
        unregister_mcp_tool("board_batch")

    # End-to-end via capability_stages.json and MCPServer.handle_message("tools/list").
    repo = _make_repo(tmp_path)
    stages_file = repo / ".ops" / "smartscripts" / "capability_stages.json"
    stages_file.parent.mkdir(parents=True, exist_ok=True)
    stages_file.write_text(json.dumps({"stage": 2}), encoding="utf-8")

    server = MCPServer(repo_root=repo)
    resp = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp is not None
    listed = {t["name"] for t in resp["result"]["tools"]}
    assert "fractalpus_do" in listed
    assert len(listed) == len(s2)

    live_manifest_path = repo / ".ops" / "mcp_server_live.json"
    assert live_manifest_path.is_file()
    manifest = json.loads(live_manifest_path.read_text(encoding="utf-8"))
    assert manifest["do_stage"] == 2

    # StageController takes precedence over capability_stages.json when importable.
    fake_ctrl_mod = types.ModuleType("fractalpus.do_cells.stage_controller")

    class _FakeStageController:
        def __init__(self, root: Path | None = None) -> None:
            self.root = root

        def get_stage(self) -> int:
            return 3

    fake_ctrl_mod.StageController = _FakeStageController  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.do_cells.stage_controller", fake_ctrl_mod)
    assert get_active_do_stage(repo) == 3


def test_cross_harness_stdio_framing_and_pre_tool_use_parity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`MCPServer` serves `fractalpus_do` over both stdio framings; PreToolUse sanitizer keeps parity."""
    repo = _make_repo(tmp_path)
    fake_mod = types.ModuleType("fractalpus.do_router")
    fake_mod.dispatch_do = lambda intent, repo_root: {"ok": True, "routed_intent": intent}  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.do_router", fake_mod)

    req = {
        "jsonrpc": "2.0",
        "id": 42,
        "method": "tools/call",
        "params": {"name": "fractalpus_do", "arguments": {"intent": "framing check"}},
    }
    encoded = json.dumps(req).encode("utf-8")

    # 1. NDJSON framing
    nd_in = io.BytesIO(encoded + b"\n")
    nd_out = io.BytesIO()
    assert MCPServer(repo_root=repo).serve_stdio(in_stream=nd_in, out_stream=nd_out) == 0
    nd_resp = json.loads(nd_out.getvalue().decode("utf-8").strip())
    assert nd_resp["id"] == 42
    assert nd_resp["result"]["isError"] is False
    assert json.loads(nd_resp["result"]["content"][0]["text"])["routed_intent"] == "framing check"

    # 2. Content-Length framing
    cl_frame = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded
    cl_in = io.BytesIO(cl_frame)
    cl_out = io.BytesIO()
    assert MCPServer(repo_root=repo).serve_stdio(in_stream=cl_in, out_stream=cl_out) == 0
    cl_msgs = _decode_content_length_stream(cl_out.getvalue())
    assert len(cl_msgs) == 1
    assert cl_msgs[0]["id"] == 42
    assert cl_msgs[0]["result"]["isError"] is False

    # 3. PreToolUse sanitizer parity across Antigravity, Codex, and Claude Code.
    from hooks import _hook_envelope as env
    from hooks import pre_tool_use_dispatcher as dispatcher

    redirect_resp = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "Use fractalpus_do instead.",
        }
    }

    ag = dispatcher._sanitize_pre_tool_use_response(redirect_resp, env.Harness.ANTIGRAVITY)
    assert ag["decision"] == "deny"
    assert ag["reason"] == "Use fractalpus_do instead."
    assert "hookSpecificOutput" not in ag

    codex = dispatcher._sanitize_pre_tool_use_response(redirect_resp, env.Harness.CODEX)
    assert "hookSpecificOutput" in codex
    assert codex["hookSpecificOutput"]["permissionDecision"] == "deny"

    claude = dispatcher._sanitize_pre_tool_use_response(redirect_resp, env.Harness.CLAUDE_CODE)
    assert "hookSpecificOutput" in claude
    assert claude["hookSpecificOutput"]["permissionDecision"] == "deny"
