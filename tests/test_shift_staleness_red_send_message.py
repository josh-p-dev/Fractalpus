"""Behavioral regression tests for RED-zone send_message allowlist and external ops_dir level resolution."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hooks import shift_staleness_guard as ssg


def _write_red_transcript(tr_path: Path, turns: int = 180) -> None:
    lines = [
        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"turn {i}"})
        for i in range(turns)
    ]
    tr_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.mark.parametrize(
    "tool_name",
    [
        "send_message",
        "default_api:send_message",
        "bus_send",
        "mcp_fractalpus_fractalpus_bus_send",
        "mcp__fractalpus__bus_send",
    ],
)
def test_red_zone_allows_send_message_variants(tmp_path: Path, tool_name: str) -> None:
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True)
    (ws / ".ops" / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": {"yellow_turns": 150, "red_turns": 175}}),
        encoding="utf-8",
    )
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_red_transcript(tr, turns=180)

    payload = {
        "conversationId": "88ea79a9-0000-4000-8000-000000000001",
        "cwd": str(ws),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "toolCall": {
            "name": tool_name,
            "args": {"Recipient": "parent-l0", "Message": "RED shift rotation needed"},
        },
    }
    resp = ssg.handle_pre_tool_use(payload)
    assert resp == {}, f"Expected {tool_name!r} allowed in RED zone, got: {resp}"


def test_red_zone_still_denies_non_handoff_edits_and_unrelated_commands(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True)
    (ws / ".ops" / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": {"yellow_turns": 150, "red_turns": 175}}),
        encoding="utf-8",
    )
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_red_transcript(tr, turns=180)

    base = {
        "conversationId": "88ea79a9-0000-4000-8000-000000000002",
        "cwd": str(ws),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
    }

    edit_resp = ssg.handle_pre_tool_use({
        **base,
        "toolCall": {"name": "edit_file", "args": {"Path": str(ws / "src" / "app.py")}},
    })
    assert edit_resp.get("decision") == "deny", f"Expected non-handoff edit denied at RED: {edit_resp}"

    cmd_resp = ssg.handle_pre_tool_use({
        **base,
        "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest tests/"}},
    })
    assert cmd_resp.get("decision") == "deny", f"Expected unrelated shell command denied at RED: {cmd_resp}"

    handoff_resp = ssg.handle_pre_tool_use({
        **base,
        "toolCall": {"name": "write_file", "args": {"Path": str(ws / ".ops" / "SHIFT_HANDOFF.md")}},
    })
    assert handoff_resp == {}, f"Expected SHIFT_HANDOFF.md allowed at RED: {handoff_resp}"


def test_level_resolution_from_external_ops_dir_shift_card_returns_l1(tmp_path: Path) -> None:
    ws = tmp_path / "repo"
    ext_ops = tmp_path / "external-ops"
    (ws / ".ops").mkdir(parents=True)
    (ext_ops / "shifts").mkdir(parents=True)

    (ws / ".ops" / "fractalpus.json").write_text(
        json.dumps({
            "ops_dir": str(ext_ops),
            "shift_budgets": {
                "yellow_turns": 150,
                "red_turns": 175,
                "by_level": {
                    "L0": {"yellow_turns": 300, "red_turns": 450},
                    "L1": {"yellow_turns": 150, "red_turns": 175},
                },
            },
        }),
        encoding="utf-8",
    )

    cid = "1ad0df46-0000-4000-8000-000000000001"
    (ext_ops / "shifts" / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "level": "L1", "role": "chief_of_staff"}),
        encoding="utf-8",
    )

    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_red_transcript(tr, turns=154)

    payload = {
        "invocationNum": 0,
        "initialNumSteps": 20,
        "conversationId": cid,
        "cwd": str(ws),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
    }

    assert ssg._resolve_conversation_level(payload) == "L1"
    resp = ssg.handle_pre_invocation(payload)
    msg = resp["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "level=L1" in msg, f"Expected level=L1 in watchdog message, got: {msg}"
    assert "level=L0" not in msg, f"Unexpected L0 fallback in watchdog message: {msg}"
