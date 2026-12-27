"""Regression tests for P0 pre-compaction shift rotation cure (#2819)."""
from __future__ import annotations

import json
from pathlib import Path

from hooks import shift_staleness_guard as ssg

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_config_shift_budgets_calibrated_below_compaction_ceiling() -> None:
    cfg = json.loads((REPO_ROOT / "fractalpus.config.json").read_text(encoding="utf-8"))
    sb = cfg["shift_budgets"]
    assert sb["yellow_context_pct"] == 0.28
    assert sb["red_context_pct"] == 0.36
    assert sb["yellow_transcript_mb"] == 0.55
    assert sb["red_transcript_mb"] == 0.72
    assert sb["red_compactions"] == 1
    assert sb["pcp_rotation_compactions"] == 1

    by_level = sb["by_level"]
    assert by_level["L0"] == {
        "yellow_turns": 75,
        "red_turns": 95,
        "yellow_steps": 280,
        "red_steps": 360,
    }
    for tier in ("L1", "L2", "L3"):
        assert by_level[tier] == {
            "yellow_turns": 45,
            "red_turns": 60,
            "yellow_steps": 240,
            "red_steps": 320,
        }


def test_hooks_json_matches_send_message_in_pre_tool_use() -> None:
    hooks_cfg = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    pre_tool_entries = hooks_cfg["fractalpus-pre-tool-use"]["PreToolUse"]
    send_msg_entries = [e for e in pre_tool_entries if e.get("matcher") == "send_message"]
    assert len(send_msg_entries) == 1
    hook_cmd = send_msg_entries[0]["hooks"][0]
    assert hook_cmd["command"] == "python ./hooks/pre_tool_use_dispatcher.py"
    assert hook_cmd["timeout"] == 5


def test_pre_tool_use_yellow_surfaces_warning_on_send_message(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    # 300K tokens >= 28% (280K) -> YELLOW, < 36% (360K) -> not RED
    tr.write_text(
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 250_000,
                "cache_read_tokens": 45_000,
                "output_tokens": 5_000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    payload = {
        "conversationId": "p0_yellow_send",
        "level": "L0",
        "cwd": str(REPO_ROOT),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "initialNumSteps": 20,
        "toolCall": {
            "name": "send_message",
            "args": {"Recipient": "child-1", "Message": "Continue wave 2"},
        },
    }
    resp = ssg.handle_pre_tool_use(payload)
    assert resp.get("decision") == "allow"
    assert "[SHIFT-STALENESS YELLOW]" in resp.get("additionalContext", "")
    assert "[SHIFT-STALENESS YELLOW]" in resp.get("systemMessage", "")


def test_pre_tool_use_red_blocks_normal_send_message_but_allows_rotation_markers(
    tmp_path: Path,
) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    # 380K tokens >= 36% (360K) -> RED well below 511K host compaction ceiling
    tr.write_text(
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "input_tokens": 300_000,
                "cache_read_tokens": 75_000,
                "output_tokens": 5_000,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    base_payload = {
        "conversationId": "p0_red_send",
        "level": "L0",
        "cwd": str(REPO_ROOT),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "initialNumSteps": 50,
    }

    blocked = ssg.handle_pre_tool_use(
        {
            **base_payload,
            "toolCall": {
                "name": "send_message",
                "args": {"Recipient": "child-1", "Message": "Please start feature X"},
            },
        }
    )
    assert blocked.get("decision") == "deny"
    assert "RED — SHIFT ROTATION REQUIRED" in blocked.get("reason", "")

    for marker in (
        "[HANDOFF_ACK] Shift 47 active",
        "[L0-REBIND] new_cid=shift47",
        "[SHIFT_HANDOFF] rotating L0",
    ):
        allowed = ssg.handle_pre_tool_use(
            {
                **base_payload,
                "toolCall": {
                    "name": "send_message",
                    "args": {"Recipient": "shift-47", "Message": marker},
                },
            }
        )
        assert allowed == {}, f"Expected rotation marker {marker!r} to be allowed at RED"
