"""Tests for mid-session urgent bus inbox draining in hooks/post_tool_use_dispatcher.py."""

from __future__ import annotations

import json
from pathlib import Path
import time

from fractalpus.comms.directory import list_inbox, spool_to_inbox
from fractalpus.comms.envelope import make_envelope
from hooks.post_tool_use_dispatcher import dispatch_post_tool_use


def test_absent_or_empty_inbox_is_sub_5ms_noop(tmp_path: Path) -> None:
    payload = {
        "conversationId": "cid-fast-path-1",
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "arguments": {"Path": "README.md"}},
    }
    # Warm module cache once
    assert dispatch_post_tool_use(payload) == {}

    # Timed check with absent .ops/bus_inbox
    t0 = time.perf_counter()
    res_absent = dispatch_post_tool_use(payload)
    elapsed_absent_ms = (time.perf_counter() - t0) * 1000.0
    assert res_absent == {}
    assert elapsed_absent_ms < 5.0

    # Timed check with empty .ops/bus_inbox
    (tmp_path / ".ops" / "bus_inbox").mkdir(parents=True, exist_ok=True)
    t1 = time.perf_counter()
    res_empty = dispatch_post_tool_use(payload)
    elapsed_empty_ms = (time.perf_counter() - t1) * 1000.0
    assert res_empty == {}
    assert elapsed_empty_ms < 5.0


def test_drains_urgent_and_high_jsonl_while_preserving_digest_and_normal(tmp_path: Path) -> None:
    cid = "cid-coord-urgent-1"
    ops_dir = tmp_path / ".ops"

    urgent_env = make_envelope(
        to=cid,
        kind="HEARTBEAT_ALERT",
        priority="URGENT",
        message="Child sniper stalled for 250s",
        payload={"child_cid": "child-9", "reason": "stalled"},
        sender_cid="hb-daemon",
        sender_role="heartbeat_supervisor",
    )
    digest_env = make_envelope(
        to=cid,
        kind="DIGEST",
        priority="DIGEST",
        message="Daily progress digest",
        sender_cid="worker-1",
        sender_role="builder",
    )
    normal_env = make_envelope(
        to=cid,
        kind="PR_READY",
        priority="NORMAL",
        message="PR #999 opened",
        sender_cid="worker-2",
        sender_role="builder",
    )

    spool_to_inbox(cid, urgent_env, ops_dir=ops_dir)
    spool_to_inbox(cid, digest_env, ops_dir=ops_dir)
    spool_to_inbox(cid, normal_env, ops_dir=ops_dir)

    # Also append a raw HIGH priority record directly to verify HIGH priority handling.
    inbox_file = ops_dir / "bus_inbox" / f"{cid}.jsonl"
    high_record = {
        "recipient_key": cid,
        "idempotency_key": "high-idem-1",
        "envelope": {
            "kind": "BLOCKED",
            "priority": "HIGH",
            "message": "Need glob lock release",
            "sender_role": "sniper",
            "envelope_id": "env-high-1",
        },
    }
    with inbox_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(high_record) + "\n")

    # On Antigravity, PostToolUse must NOT drain urgent envelopes (preserved for PreInvocation injectSteps).
    ag_payload = {
        "conversationId": cid,
        "cwd": str(tmp_path),
        "toolCall": {"name": "read_file", "arguments": {"Path": "foo.py"}},
    }
    ag_res = dispatch_post_tool_use(ag_payload)
    assert "[COMMS-V2-INBOX]" not in ag_res.get("additionalContext", "")
    assert len(list_inbox(cid, ops_dir=ops_dir)) == 4

    # On Codex/Claude (where PostToolUse additionalContext is preserved), PostToolUse drains URGENT/HIGH.
    payload = {
        "hook_event_name": "PostToolUse",
        "codex": True,
        "session_id": cid,
        "cwd": str(tmp_path),
        # Non-write tool (Read) to prove drain runs on ALL tools.
        "tool_name": "Read",
        "tool_input": {"file_path": "foo.py"},
    }
    res1 = dispatch_post_tool_use(payload)
    ctx = res1.get("additionalContext", "")
    assert "[COMMS-V2-INBOX]" in ctx
    assert "Child sniper stalled for 250s" in ctx
    assert "Need glob lock release" in ctx
    assert "Daily progress digest" not in ctx
    assert "PR #999 opened" not in ctx

    # DIGEST and NORMAL records must remain intact in the JSONL spool!
    remaining = list_inbox(cid, ops_dir=ops_dir)
    remaining_msgs = [r["envelope"]["message"] for r in remaining]
    assert remaining_msgs == ["Daily progress digest", "PR #999 opened"]

    # Second call is a clean idempotent no-op (no duplicate delivery).
    res2 = dispatch_post_tool_use(payload)
    assert res2 == {}


def test_drains_legacy_urgent_json_and_marks_delivered(tmp_path: Path) -> None:
    cid = "cid-legacy-urgent-1"
    inbox_dir = tmp_path / ".ops" / "bus_inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    msg_file = inbox_dir / f"{cid}_001.json"
    msg_file.write_text(
        json.dumps(
            {
                "id": "legacy-1",
                "from": "heartbeat_supervisor",
                "priority": "URGENT",
                "subject": "Heartbeat escalation",
                "body": "Lane stalled and rescued",
                "status": "queued",
            }
        ),
        encoding="utf-8",
    )

    # Antigravity PostToolUse preserves legacy urgent file untouched for PreInvocation.
    ag_payload = {
        "conversationId": cid,
        "cwd": str(tmp_path),
        "toolCall": {"name": "list_dir", "arguments": {}},
    }
    assert dispatch_post_tool_use(ag_payload) == {}
    assert json.loads(msg_file.read_text(encoding="utf-8"))["status"] == "queued"

    # Codex/Claude PostToolUse drains legacy urgent message and marks delivered.
    payload = {
        "hook_event_name": "PostToolUse",
        "codex": True,
        "session_id": cid,
        "cwd": str(tmp_path),
        "tool_name": "list_dir",
        "tool_input": {},
    }
    res1 = dispatch_post_tool_use(payload)
    ctx = res1.get("additionalContext", "")
    assert "[COMMS-V2-INBOX]" in ctx
    assert "Heartbeat escalation" in ctx
    assert "Lane stalled and rescued" in ctx

    updated = json.loads(msg_file.read_text(encoding="utf-8"))
    assert updated["status"] == "delivered"
    assert updated["last_surfaced_by"] == "post_tool_use_dispatcher"

    # Second call is a clean no-op.
    assert dispatch_post_tool_use(payload) == {}
