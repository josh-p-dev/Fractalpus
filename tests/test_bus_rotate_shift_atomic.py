"""Behavioral tests for atomic bus shift rotation and forwarding aliases."""
from __future__ import annotations

import json
import pathlib

import pytest

from fractalpus.bus import directory as bus_directory
from fractalpus.bus import rotate_shift as bus_rotate_shift


def _write_card(shifts_dir: pathlib.Path, name: str, payload: dict) -> pathlib.Path:
    path = shifts_dir / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_rotate_shift_single_snapshot_goal_mode_and_rebind(tmp_path: pathlib.Path) -> None:
    old_cid = "old-shift-1"
    new_cid = "new-shift-2"
    _write_card(
        tmp_path,
        old_cid,
        {
            "conversation_id": old_cid,
            "parent_conversation_id": "parent-0",
            "role": "builder",
            "level": "L2",
            "slot": "s1",
            "status": "active",
            "goal_mode": "autonomous_deep",
        },
    )
    live_child = _write_card(
        tmp_path,
        "child-live",
        {
            "conversation_id": "child-live",
            "parent_conversation_id": old_cid,
            "status": "active",
        },
    )
    archived_child = _write_card(
        tmp_path,
        "child-archived",
        {
            "conversation_id": "child-archived",
            "parent_conversation_id": old_cid,
            "status": "archived",
        },
    )
    unrelated_card = _write_card(
        tmp_path,
        "unrelated-card",
        {
            "conversation_id": "unrelated-card",
            "parent_conversation_id": "other-parent",
            "status": "active",
        },
    )

    capsule = {"summary": "continue wave 3", "pending_items": ["PR-1", "PR-2"]}
    result = bus_rotate_shift.rotate_shift(
        tmp_path, old_cid, new_cid, handoff_capsule=capsule
    )
    assert result["ok"] is True

    # goal_mode and handoff_capsule preserved on new card
    new_card = json.loads((tmp_path / f"{new_cid}.json").read_text(encoding="utf-8"))
    assert new_card["goal_mode"] == "autonomous_deep"
    assert new_card["handoff_capsule"] == capsule
    assert new_card["rotated_from"] == old_cid

    # old card marked rotated
    old_card = json.loads((tmp_path / f"{old_cid}.json").read_text(encoding="utf-8"))
    assert old_card["status"] == "rotated"
    assert old_card["rotated_to"] == new_cid

    # only live child rebound; archived and unrelated untouched
    assert json.loads(live_child.read_text(encoding="utf-8"))["parent_conversation_id"] == new_cid
    assert json.loads(archived_child.read_text(encoding="utf-8"))["parent_conversation_id"] == old_cid
    assert json.loads(unrelated_card.read_text(encoding="utf-8"))["parent_conversation_id"] == "other-parent"

    # single-snapshot consistency between SHIFT_HANDOFF.json and SHIFT_HANDOFF.md
    handoff_json = json.loads((tmp_path / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    handoff_md = (tmp_path / "SHIFT_HANDOFF.md").read_text(encoding="utf-8")
    assert handoff_json["old_cid"] == old_cid
    assert handoff_json["new_cid"] == new_cid
    assert handoff_json["goal_mode"] == "autonomous_deep"
    assert handoff_json["rebound_children"] == ["child-live"]
    assert handoff_json["handoff_capsule"] == capsule
    assert f"`{old_cid}`" in handoff_md
    assert f"`{new_cid}`" in handoff_md
    assert "`autonomous_deep`" in handoff_md
    assert "`child-live`" in handoff_md
    assert "continue wave 3" in handoff_md
    assert f"`{handoff_json['rotated_utc']}`" in handoff_md

    # forwarding alias registered and resolvable
    assert bus_directory.resolve_forwarding_alias(tmp_path, old_cid) == new_cid


def test_forwarding_alias_chain_and_cycle_safety(tmp_path: pathlib.Path) -> None:
    bus_directory.register_forwarding_alias(tmp_path, "cid-a", "cid-b")
    bus_directory.register_forwarding_alias(tmp_path, "cid-b", "cid-c")
    assert bus_directory.resolve_forwarding_alias(tmp_path, "cid-a") == "cid-c"
    assert bus_directory.resolve_forwarding_alias(tmp_path, "cid-unknown") == "cid-unknown"

    # cycle safety: c -> a -> b -> c terminates without infinite loop
    bus_directory.register_forwarding_alias(tmp_path, "cid-c", "cid-a")
    resolved = bus_directory.resolve_forwarding_alias(tmp_path, "cid-a")
    assert resolved in {"cid-a", "cid-b", "cid-c"}


def test_rotate_shift_rolls_back_on_partial_failure(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_cid = "old-fail-1"
    new_cid = "new-fail-2"
    old_path = _write_card(
        tmp_path,
        old_cid,
        {
            "conversation_id": old_cid,
            "status": "active",
            "goal_mode": "focused",
        },
    )
    child_path = _write_card(
        tmp_path,
        "child-1",
        {
            "conversation_id": "child-1",
            "parent_conversation_id": old_cid,
            "status": "active",
        },
    )
    orig_old_bytes = old_path.read_bytes()
    orig_child_bytes = child_path.read_bytes()

    def _boom(_shifts_dir: pathlib.Path | str, _old: str, _new: str) -> dict:
        raise RuntimeError("simulated alias write failure")

    monkeypatch.setattr(bus_rotate_shift, "register_forwarding_alias", _boom)

    with pytest.raises(RuntimeError, match="simulated alias write failure"):
        bus_rotate_shift.rotate_shift(
            tmp_path, old_cid, new_cid, handoff_capsule={"k": "v"}
        )

    # Zero torn state: originals restored, new files removed
    assert old_path.read_bytes() == orig_old_bytes
    assert child_path.read_bytes() == orig_child_bytes
    assert not (tmp_path / f"{new_cid}.json").exists()
    assert not (tmp_path / "SHIFT_HANDOFF.json").exists()
    assert not (tmp_path / "SHIFT_HANDOFF.md").exists()
    assert bus_directory.resolve_forwarding_alias(tmp_path, old_cid) == old_cid
