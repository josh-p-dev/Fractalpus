"""Tests for ZP-2 #7849: prewarm-to-rotation lossless handoff hydration verifier."""

from __future__ import annotations

import json
import pathlib
from typing import Any

import pytest

from fractalpus.bus import directory as _bus_directory  # noqa: F401
from fractalpus.bus.rotate_shift import rotate_shift
from fractalpus.consolidation.rotation_hydration_verifier import (
    RotationHydrationError,
    RotationHydrationReceipt,
    verify_rotation_hydration,
)


def _sample_full_handoff() -> dict[str, Any]:
    return {
        "active_mission": {
            "mission_id": "mission-zp-7847",
            "status": "active",
            "scope_repo": "org/example",
            "goal": "Verify lossless prewarm-to-rotation handoff hydration",
        },
        "open_lanes": [
            {"lane_id": "lane-zp-1", "slot": "l3-zp1", "status": "active"},
            {"lane_id": "lane-zp-2", "slot": "l3-zp2", "status": "in-review"},
        ],
        "pending_receipts": [
            {
                "receipt_id": "rcpt-001",
                "pr_url": "https://github.com/org/example/pull/101",
                "summary": "All verification gates passed with zero regressions across runtime modules.",
            },
            "rcpt-002: verified clean rollback on failed hydration check",
        ],
        "shift_budget_metadata": {
            "compactions_used": 2,
            "context_pct": 78.5,
            "milestone_pct": 70,
            "rotation_reason": "yellow_prewarm_watermark",
        },
    }


def _write_old_card(shifts_dir: pathlib.Path, cid: str) -> pathlib.Path:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card_path = shifts_dir / f"{cid}.json"
    card = {
        "conversation_id": cid,
        "parent_conversation_id": "parent-000",
        "role": "builder",
        "level": "L3",
        "slot": "l3-zp2",
        "status": "active",
        "goal_mode": "autonomous",
    }
    card_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")
    return card_path


def test_complete_hydration_passes_with_typed_receipt() -> None:
    source = _sample_full_handoff()
    rotated_snapshot = {
        "old_cid": "cid-old",
        "new_cid": "cid-new",
        "handoff_capsule": json.loads(json.dumps(source)),
    }

    receipt = verify_rotation_hydration(source, rotated_snapshot)

    assert isinstance(receipt, RotationHydrationReceipt)
    assert receipt.passed is True
    assert receipt.failed_categories == ()
    assert receipt.old_cid == "cid-old"
    assert receipt.new_cid == "cid-new"
    payload = receipt.to_dict()
    assert payload["passed"] is True
    assert len(payload["categories"]) == 4


def test_missing_active_mission_field_fails_closed() -> None:
    source = _sample_full_handoff()
    rotated = json.loads(json.dumps(source))
    del rotated["active_mission"]["scope_repo"]

    receipt = verify_rotation_hydration(source, {"handoff_capsule": rotated})

    assert receipt.passed is False
    assert "active_mission" in receipt.failed_categories
    mission_diff = next(c for c in receipt.categories if c.category == "active_mission")
    assert "scope_repo" in mission_diff.missing_fields


def test_dropped_open_lane_fails_closed() -> None:
    source = _sample_full_handoff()
    rotated = json.loads(json.dumps(source))
    rotated["open_lanes"] = [rotated["open_lanes"][0]]

    receipt = verify_rotation_hydration(source, {"handoff_capsule": rotated})

    assert receipt.passed is False
    assert "open_lanes" in receipt.failed_categories
    lanes_diff = next(c for c in receipt.categories if c.category == "open_lanes")
    assert "lane-zp-2" in lanes_diff.dropped_entries


def test_dropped_and_truncated_pending_receipts_fail_closed() -> None:
    source = _sample_full_handoff()
    rotated = json.loads(json.dumps(source))
    rotated["pending_receipts"][0]["summary"] = "All verification gates passed..."
    rotated["pending_receipts"].pop(1)

    receipt = verify_rotation_hydration(source, {"handoff_capsule": rotated})

    assert receipt.passed is False
    assert "pending_receipts" in receipt.failed_categories
    rcpt_diff = next(c for c in receipt.categories if c.category == "pending_receipts")
    assert "rcpt-001.summary" in rcpt_diff.truncated_entries
    assert any("rcpt-002" in entry for entry in rcpt_diff.dropped_entries)


def test_dropped_shift_budget_metadata_fails_closed() -> None:
    source = _sample_full_handoff()
    rotated = json.loads(json.dumps(source))
    del rotated["shift_budget_metadata"]["rotation_reason"]

    receipt = verify_rotation_hydration(source, {"handoff_capsule": rotated})

    assert receipt.passed is False
    assert "shift_budget_metadata" in receipt.failed_categories
    budget_diff = next(
        c for c in receipt.categories if c.category == "shift_budget_metadata"
    )
    assert "rotation_reason" in budget_diff.missing_fields


def test_rotate_shift_passes_with_complete_prewarm_handoff(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    _write_old_card(shifts_dir, "old-cid-1")
    prewarm = _sample_full_handoff()

    result = rotate_shift(
        shifts_dir,
        "old-cid-1",
        "new-cid-1",
        handoff_capsule=json.loads(json.dumps(prewarm)),
        prewarm_handoff=prewarm,
    )

    assert result["ok"] is True
    assert result["hydration_receipt"]["passed"] is True
    assert (shifts_dir / "new-cid-1.json").is_file()
    assert (shifts_dir / "SHIFT_HANDOFF.json").is_file()


def test_rotate_shift_fails_closed_and_rolls_back_on_dropped_state(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    old_card_path = _write_old_card(shifts_dir, "old-cid-2")
    prewarm = _sample_full_handoff()
    lossy_capsule = json.loads(json.dumps(prewarm))
    lossy_capsule["open_lanes"] = []

    with pytest.raises(RotationHydrationError) as exc_info:
        rotate_shift(
            shifts_dir,
            "old-cid-2",
            "new-cid-2",
            handoff_capsule=lossy_capsule,
            prewarm_handoff=prewarm,
        )

    assert "open_lanes" in exc_info.value.receipt.failed_categories
    restored_old = json.loads(old_card_path.read_text(encoding="utf-8"))
    assert restored_old["status"] == "active"
    assert "rotated_to" not in restored_old
    assert not (shifts_dir / "new-cid-2.json").exists()
    assert not (shifts_dir / "SHIFT_HANDOFF.json").exists()


def test_rotate_shift_minimal_capsule_backward_compatible(
    tmp_path: pathlib.Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    _write_old_card(shifts_dir, "old-cid-3")

    result = rotate_shift(
        shifts_dir,
        "old-cid-3",
        "new-cid-3",
        handoff_capsule={"note": "minimal legacy capsule"},
    )

    assert result["ok"] is True
    assert result["hydration_receipt"]["passed"] is True
