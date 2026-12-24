"""W2 regression tests for P2-6 (unbranched shell guard after child retirement)."""

from __future__ import annotations

import json
from pathlib import Path

from hooks import fractal_topology_guard as guard
from hooks import wire_lexicon_guard as wire_guard


def _make_pre_tool_use_payload(
    *,
    ws_root: Path,
    caller_cid: str,
    level: str,
    command: str,
    art_dir: Path,
) -> dict:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": command},
        "cwd": str(ws_root),
        "workspacePaths": [str(ws_root)],
        "conversation_id": caller_cid,
        "level": level,
        "artifactDirectoryPath": str(art_dir),
    }


def _seed_unbranched_state(art_dir: Path, caller_cid: str, steps: int = 7) -> None:
    state_path = art_dir / "scratch" / ".topology_l2_state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "child_launches": 0,
                "unbranched_cmd_steps": steps,
            }
        ),
        encoding="utf-8",
    )


def test_has_child_shift_card_recognizes_retired_and_archived(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    archive_dir = shifts_dir / "archive"
    archive_dir.mkdir(parents=True)

    parent_retired = "parent-retired-001"
    parent_archived = "parent-archived-002"
    parent_none = "parent-none-003"

    (shifts_dir / "child_retired.json").write_text(
        json.dumps(
            {
                "conversation_id": "child-1",
                "parent_conversation_id": parent_retired,
                "status": "retired",
                "retired_utc": "2026-12-24T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (archive_dir / "child_archived.json").write_text(
        json.dumps(
            {
                "conversation_id": "child-2",
                "parent_conversation_id": parent_archived,
                "status": "completed",
                "archived": True,
            }
        ),
        encoding="utf-8",
    )

    assert guard._has_child_shift_card(tmp_path, parent_retired, shifts_dir=shifts_dir) is True
    assert guard._has_child_shift_card(tmp_path, parent_archived, shifts_dir=shifts_dir) is True
    assert guard._has_child_shift_card(tmp_path, parent_none, shifts_dir=shifts_dir) is False


def test_p2_6_retired_child_card_allows_closeout_gh_issue_comment(
    tmp_path: Path,
    monkeypatch,
) -> None:
    ws_root = tmp_path / "repo"
    shifts_dir = ws_root / ".ops" / "shifts"
    archive_dir = shifts_dir / "archive"
    art_dir = tmp_path / "artifacts"
    archive_dir.mkdir(parents=True)

    caller_cid = "l1-closeout-cid"
    (archive_dir / "l2_child.json").write_text(
        json.dumps(
            {
                "conversation_id": "l2-child-cid",
                "parent_conversation_id": caller_cid,
                "status": "retired",
                "archived": True,
            }
        ),
        encoding="utf-8",
    )
    _seed_unbranched_state(art_dir, caller_cid, steps=7)
    monkeypatch.setattr(
        guard.config_loader,
        "resolve_paths",
        lambda cwd=None, cfg=None: {"shifts_dir": str(shifts_dir)},
    )

    payload = _make_pre_tool_use_payload(
        ws_root=ws_root,
        caller_cid=caller_cid,
        level="L1",
        command='gh issue comment 123 --body "Closeout complete"',
        art_dir=art_dir,
    )
    res = guard.handle_payload(payload)
    hso = res.get("hookSpecificOutput") if isinstance(res.get("hookSpecificOutput"), dict) else {}
    decision = hso.get("permissionDecision") or res.get("decision")
    reason = str(hso.get("permissionDecisionReason") or res.get("reason") or "")
    assert decision != "deny", f"Unexpected deny after child retirement: {res}"


def test_p2_6_zero_children_and_no_shift_cards_still_hard_blocks(
    tmp_path: Path,
    monkeypatch,
) -> None:
    ws_root = tmp_path / "repo"
    shifts_dir = ws_root / ".ops" / "shifts"
    art_dir = tmp_path / "artifacts"
    shifts_dir.mkdir(parents=True)

    caller_cid = "l1-no-children-cid"
    _seed_unbranched_state(art_dir, caller_cid, steps=7)
    monkeypatch.setattr(
        guard.config_loader,
        "resolve_paths",
        lambda cwd=None, cfg=None: {"shifts_dir": str(shifts_dir)},
    )

    payload = _make_pre_tool_use_payload(
        ws_root=ws_root,
        caller_cid=caller_cid,
        level="L1",
        command='gh issue comment 123 --body "Should be blocked"',
        art_dir=art_dir,
    )
    res = guard.handle_payload(payload)
    hso = res.get("hookSpecificOutput") if isinstance(res.get("hookSpecificOutput"), dict) else {}
    decision = hso.get("permissionDecision") or res.get("decision")
    reason = str(hso.get("permissionDecisionReason") or res.get("reason") or "")
    assert decision == "deny", f"Expected deny, got: {res}"
    assert "HARD BLOCK" in reason


def test_wire_lexicon_guard_default_shifts_dir_removed() -> None:
    # Unused DEFAULT_SHIFTS_DIR was removed; _check_recipient_uuid uses resolve_shifts_dir().
    assert not hasattr(wire_guard, "DEFAULT_SHIFTS_DIR")
