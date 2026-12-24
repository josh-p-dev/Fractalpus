"""Tests for hooks/shift_staleness_guard.py and hooks.json wiring."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
GUARD_PATH = REPO_ROOT / "hooks" / "shift_staleness_guard.py"
HOOKS_JSON_PATH = REPO_ROOT / "hooks.json"


def _load_guard():
    spec = importlib.util.spec_from_file_location("shift_staleness_guard", GUARD_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_guard()


def _write_turns(path: Path, count: int, *, start_idx: int = 0) -> None:
    lines = [
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": f"resp {i}",
                "input_tokens": 1000 + i,
                "cache_read_tokens": 2000,
                "output_tokens": 100,
            }
        )
        for i in range(start_idx, start_idx + count)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_incremental_byte_offset_scan_and_state_cache(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_turns(tr, 3)

    # First call via PreInvocation populates scan_meta in .fractalpus_shift_state.json
    res1 = guard.handle_payload(
        {
            "invocationNum": 0,
            "initialNumSteps": 5,
            "conversationId": "inc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    assert res1 == {}

    sf = art / "scratch" / ".fractalpus_shift_state.json"
    assert sf.is_file()
    state = json.loads(sf.read_text(encoding="utf-8"))
    scan = state["inc-1"]["scan"]
    assert scan["turns_offset"] == tr.stat().st_size
    assert scan["planner_responses"] == 3
    assert scan["user_inputs"] == 0
    assert scan["latest_token_total"] == 3102.0
    assert scan["total_text_bytes"] == tr.stat().st_size
    assert scan["fingerprint"]

    # Append 2 more turns and invoke via PreToolUse -> should resume from turns_offset
    with tr.open("a", encoding="utf-8") as fh:
        for i in range(3, 5):
            fh.write(
                json.dumps(
                    {
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": f"resp {i}",
                        "input_tokens": 5000,
                        "cache_read_tokens": 1000,
                        "output_tokens": 200,
                    }
                )
                + "\n"
            )

    res2 = guard.handle_payload(
        {
            "hook_event_name": "PreToolUse",
            "conversationId": "inc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "edit_file", "args": {"Path": str(tmp_path / "a.py")}},
        }
    )
    assert res2 == {}

    state2 = json.loads(sf.read_text(encoding="utf-8"))
    scan2 = state2["inc-1"]["scan"]
    assert scan2["turns_offset"] == tr.stat().st_size
    assert scan2["planner_responses"] == 5
    assert scan2["latest_token_total"] == 6200.0
    assert scan2["total_text_bytes"] == tr.stat().st_size


def test_truncation_resets_incremental_scan(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript.jsonl"
    _write_turns(tr, 10)

    guard.handle_payload(
        {
            "invocationNum": 0,
            "initialNumSteps": 5,
            "conversationId": "trunc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    sf = art / "scratch" / ".fractalpus_shift_state.json"
    old_offset = json.loads(sf.read_text(encoding="utf-8"))["trunc-1"]["scan"]["turns_offset"]
    assert old_offset > 0

    # Truncate file to 2 turns (st_size < old_offset)
    _write_turns(tr, 2)
    assert tr.stat().st_size < old_offset

    guard.handle_payload(
        {
            "hook_event_name": "PreToolUse",
            "conversationId": "trunc-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
            "toolCall": {"name": "read_file", "args": {"Path": str(tmp_path / "a.py")}},
        }
    )
    scan_after = json.loads(sf.read_text(encoding="utf-8"))["trunc-1"]["scan"]
    assert scan_after["planner_responses"] == 2
    assert scan_after["turns_offset"] == tr.stat().st_size


def test_turns_vs_steps_not_skipped_when_has_transcript(tmp_path: Path) -> None:
    tr = tmp_path / "transcript.jsonl"
    _write_turns(tr, 2)  # Low turns (2), well below yellow/red turns
    art = tmp_path / "art"

    # High steps (450 >= red_steps=400) MUST trigger RED even though has_transcript=True
    res = guard.handle_payload(
        {
            "invocationNum": 0,
            "initialNumSteps": 450,
            "conversationId": "steps-1",
            "artifactDirectoryPath": str(art),
            "transcriptPath": str(tr),
            "level": "L3",
        }
    )
    msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "RED" in msg
    assert "steps=450" in msg


def test_pre_tool_use_red_hard_block_and_allowlist(tmp_path: Path) -> None:
    art = tmp_path / "art"
    tr = tmp_path / "transcript_red.jsonl"
    # 250 turns >= red_turns for L3 (with initialNumSteps=0, or 250+ turns)
    _write_turns(tr, 260)

    base: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "conversationId": "red-1",
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "level": "L3",
    }

    # Blocked: product edit, arbitrary command, compound bypass, new wave
    for tc in (
        {"name": "edit_file", "args": {"Path": str(tmp_path / "src" / "app.py")}},
        {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
        {"name": "run_command", "args": {"CommandLine": "git status && rm -rf src"}},
        {"name": "invoke_subagent", "args": {"prompt": "new"}},
        {"name": "swarm", "args": {"action": "add", "name": "w1"}},
    ):
        res = guard.handle_payload({**base, "toolCall": tc})
        assert res.get("decision") == "deny", f"Expected deny for {tc}, got {res}"
        assert res.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    # Allowed: read_file, manage_task list/status, swarm status/kill
    for tc in (
        {"name": "read_file", "args": {"Path": str(tmp_path / "src" / "app.py")}},
        {"name": "manage_task", "args": {"Action": "list"}},
        {"name": "manage_task", "args": {"Action": "status"}},
        {"name": "swarm", "args": {"action": "status"}},
        {"name": "swarm", "args": {"action": "kill", "name": "w1"}},
    ):
        res = guard.handle_payload({**base, "toolCall": tc})
        assert res == {}, f"Expected allow for {tc}, got {res}"

    # Allowed: handoff & continuity files
    for rel in (
        ".ops/CURRENT.md",
        ".ops/shifts/s1/SHIFT_HANDOFF.md",
        ".ops/shifts/s1/SHIFT_HANDOFF.json",
        ".ops/shifts/s1/HANDOFF_ACK.json",
        ".ops/shifts/s1/brief.md",
        ".ops/runs/r1/DONE.json",
        ".ops/runs/r1/deliverable.md",
    ):
        res = guard.handle_payload(
            {**base, "toolCall": {"name": "write_file", "args": {"Path": str(tmp_path / rel)}}}
        )
        assert res == {}, f"Expected allow for {rel}, got {res}"

    # Allowed: safe commands
    for cmd in (
        "git status",
        "git diff HEAD",
        "git rev-parse --abbrev-ref HEAD",
        "git branch",
        "git log -n 5",
        "gh issue list",
        "gh issue view 12",
        "gh issue comment 12 --body ok",
        "fractalpus board comment 12 ok",
        "fractalpus board transition 12 done",
        "fractalpus bus status",
        "fractalpus bus watch",
        "fractalpus bus inbox",
        "fractalpus bus rotate",
        "fractalpus bus rotate-shift",
        "fractalpus bus retire",
        "fractalpus bus rebind",
        "fractalpus bus launch-one --handoff-file .ops/shifts/s1/brief.md",
        "fractalpus bus launch-one --retire-old-cid abc",
    ):
        res = guard.handle_payload(
            {**base, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
        )
        assert res == {}, f"Expected allow for {cmd!r}, got {res}"

    # Codex format
    codex_res = guard.handle_payload(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "red-cx",
            "artifactDirectoryPath": str(art),
            "transcript_path": str(tr),
            "level": "L3",
            "tool_name": "write_file",
            "tool_input": {"Path": str(tmp_path / "hooks" / "foo.py")},
        }
    )
    assert codex_res.get("decision") == "deny"
    assert codex_res.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def test_hooks_json_wiring() -> None:
    data = json.loads(HOOKS_JSON_PATH.read_text(encoding="utf-8"))
    staleness = data["fractalpus-shift-staleness"]
    assert "PreInvocation" in staleness
    assert "PreToolUse" in staleness
    matchers = {entry["matcher"] for entry in staleness["PreToolUse"]}
    assert {"edit_file", "write_file", "run_command", "swarm", "invoke_subagent"}.issubset(matchers)
