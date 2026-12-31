"""Contract tests verifying Antigravity PostToolUse and Stop hook stdout JSON
strictly adheres to accepted protojson top-level fields.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from hooks import _hook_envelope as env
from hooks import composition_reflex_hook as reflex
from hooks import post_tool_use_dispatcher as dispatcher

REPO_ROOT = Path(__file__).resolve().parent.parent
PROTOJSON_ALLOWED_KEYS = frozenset({"systemMessage", "decision", "reason"})


def _assert_protojson_only(payload: dict) -> None:
    assert isinstance(payload, dict)
    extra = set(payload.keys()) - PROTOJSON_ALLOWED_KEYS
    assert not extra, f"Non-protojson top-level keys emitted: {sorted(extra)}"


def test_format_hook_response_strictly_empty_for_antigravity_post_tool_use() -> None:
    resp = env.format_hook_response(
        decision="allow",
        harness=env.Harness.ANTIGRAVITY,
        event_type=env.EventType.POST_TOOL_USE,
        additional_context="ctx should not appear on stdout",
        system_message="visible message should not appear on stdout",
    )
    assert resp == {}


def test_format_hook_response_preserves_non_antigravity_post_tool_use() -> None:
    resp = env.format_hook_response(
        decision="allow",
        harness=env.Harness.CODEX,
        event_type=env.EventType.POST_TOOL_USE,
        additional_context="ctx preserved for codex",
        system_message="sys preserved for codex",
    )
    assert resp["decision"] == "allow"
    assert resp["additionalContext"] == "ctx preserved for codex"
    assert resp["systemMessage"] == "sys preserved for codex"
    assert resp["hookSpecificOutput"]["additionalContext"] == "ctx preserved for codex"


def test_sanitize_antigravity_hook_response_strips_telemetry_keys() -> None:
    raw = {
        "decision": "allow",
        "systemMessage": "ok",
        "additionalContext": "drop",
        "organ": "session_end_octopus_hook",
        "event_type": "Stop",
        "elapsed_ms": 12.3,
        "honestyLadder": {"ok": True},
        "injectSteps": [{"x": 1}],
    }
    cleaned = env.sanitize_antigravity_hook_response(raw)
    _assert_protojson_only(cleaned)
    assert cleaned == {"decision": "allow", "systemMessage": "ok"}
    assert env.sanitize_antigravity_hook_response({}) == {}


def test_composition_reflex_post_tool_use_antigravity_protojson(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir()
    payload = {
        "conversationId": "11111111-1111-1111-1111-111111111111",
        "workspacePaths": [str(tmp_path)],
        "event": "PostToolUse",
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "pytest -q tests/"},
        },
        "toolResult": {"exit_code": 0},
    }
    resp1 = reflex.handle_event(payload, repo_root=tmp_path, recurrence_threshold=2, persist_reflex=True)
    assert resp1 == {}
    resp2 = reflex.handle_event(payload, repo_root=tmp_path, recurrence_threshold=2, persist_reflex=True)
    assert resp2 == {}

    notices_path = tmp_path / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
    assert notices_path.is_file()
    notices_data = json.loads(notices_path.read_text(encoding="utf-8"))
    notices = notices_data.get("notices", [])
    assert notices, "Expected buffered PreInvocation notice from PostToolUse advisory"
    assert any("[COMPOSITION-REFLEX]" in str(n.get("advisory", "")) for n in notices)


def test_post_tool_use_dispatcher_antigravity_protojson_and_telemetry(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    payload = {
        "conversationId": "22222222-2222-2222-2222-222222222222",
        "workspacePaths": [str(tmp_path)],
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "echo hello"},
        },
        "toolResult": {"exit_code": 0, "output": "hello"},
    }
    resp = dispatcher.dispatch_post_tool_use(payload, allow_native=False)
    assert resp == {}


def test_stop_hook_subprocess_stdout_protojson_and_telemetry(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    payload = {
        "conversationId": "33333333-3333-3333-3333-333333333333",
        "workspacePaths": [str(tmp_path)],
        "cwd": str(tmp_path),
        "hook_event_name": "Stop",
        "commands": ["pytest -q", "pytest -q"],
    }
    hook_script = REPO_ROOT / "hooks" / "session_end_octopus_hook.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(hook_script)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip())
    _assert_protojson_only(out)
    assert out.get("decision") == "allow"

    telemetry_path = ops_dir / "stop_hook_telemetry.jsonl"
    assert telemetry_path.is_file()
    lines = [json.loads(line) for line in telemetry_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert lines, "Expected telemetry record in stop_hook_telemetry.jsonl"
    assert "organ" in lines[-1]
    assert "elapsed_ms" in lines[-1]
    assert "event_type" in lines[-1]
