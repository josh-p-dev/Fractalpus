"""Tests for benchmarks/browser_farm_plan.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest

_MODULE_PATH = Path(__file__).resolve().parent.parent / "benchmarks" / "browser_farm_plan.py"
_SPEC = importlib.util.spec_from_file_location("browser_farm_plan", _MODULE_PATH)
assert _SPEC and _SPEC.loader
_MOD = importlib.util.module_from_spec(_SPEC)
sys.modules["browser_farm_plan"] = _MOD
_SPEC.loader.exec_module(_MOD)

build_cleanup_receipt = _MOD.build_cleanup_receipt
main = _MOD.main
plan_slots = _MOD.plan_slots
plan_to_dict = _MOD.plan_to_dict
release_slot = _MOD.release_slot


def test_determinism_identical_inputs(tmp_path: Path) -> None:
    p1 = plan_slots(
        ["t1", "t2", "t3"],
        run_id="run-alpha",
        max_slots=4,
        max_per_desktop=2,
        base_profile_dir=str(tmp_path),
        kind="research",
    )
    p2 = plan_slots(
        ["t1", "t2", "t3"],
        run_id="run-alpha",
        max_slots=4,
        max_per_desktop=2,
        base_profile_dir=str(tmp_path),
        kind="research",
    )
    assert plan_to_dict(p1) == plan_to_dict(p2)
    assert build_cleanup_receipt(p1) == build_cleanup_receipt(p2)


def test_capacity_caps_and_overflow_rejected(tmp_path: Path) -> None:
    plan = plan_slots(
        ["t1", "t2", "t3", "t4", "t5"],
        run_id="cap-test",
        max_slots=3,
        max_per_desktop=2,
        base_profile_dir=str(tmp_path),
    )
    assert [s.task_id for s in plan.allocated] == ["t1", "t2", "t3"]
    assert plan.rejected == ["t4", "t5"]
    assert [s.desktop_id for s in plan.allocated] == ["desktop-0", "desktop-0", "desktop-1"]


def test_path_traversal_sanitization(tmp_path: Path) -> None:
    plan = plan_slots(
        ["../escape/task", r"..\..\win-task"],
        run_id="../bad/run",
        max_slots=4,
        max_per_desktop=2,
        base_profile_dir=str(tmp_path),
        kind="diff",
    )
    base = tmp_path.resolve()
    for slot in plan.allocated:
        resolved = Path(slot.profile_dir).resolve()
        resolved.relative_to(base)
        assert ".." not in slot.slot_id
        assert "/" not in slot.slot_id
        assert "\\" not in slot.slot_id


def test_validation_rejects_empty_duplicate_and_bad_caps(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="empty"):
        plan_slots(["t1", "   "], base_profile_dir=str(tmp_path))
    with pytest.raises(ValueError, match="duplicate"):
        plan_slots(["t1", "t1"], base_profile_dir=str(tmp_path))
    with pytest.raises(ValueError, match="max_slots"):
        plan_slots(["t1"], max_slots=0, base_profile_dir=str(tmp_path))
    with pytest.raises(ValueError, match="max_per_desktop"):
        plan_slots(["t1"], max_per_desktop=0, base_profile_dir=str(tmp_path))
    with pytest.raises(ValueError, match="kind"):
        plan_slots(["t1"], kind="invalid", base_profile_dir=str(tmp_path))


def test_release_slot_updates_state_and_receipt(tmp_path: Path) -> None:
    plan = plan_slots(["t1", "t2"], run_id="rel", base_profile_dir=str(tmp_path))
    slot_id = plan.allocated[0].slot_id
    assert plan.cleanup_receipt.released_slot_ids == []

    updated = release_slot(plan, slot_id)
    assert updated.allocated[0].state == "released"
    assert updated.allocated[1].state == "allocated"
    assert updated.cleanup_receipt.released_slot_ids == [slot_id]
    assert updated.cleanup_receipt.verified is False

    with pytest.raises(ValueError, match="unknown slot_id"):
        release_slot(updated, "missing-slot")


def test_cli_plan_and_cleanup_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = main(
        [
            "plan",
            "--tasks",
            "alpha",
            "beta",
            "gamma",
            "--run-id",
            "cli-run",
            "--max-slots",
            "2",
            "--max-per-desktop",
            "1",
            "--base-profile-dir",
            str(tmp_path),
            "--kind",
            "diff",
            "--json",
        ]
    )
    assert rc == 0
    plan_data = json.loads(capsys.readouterr().out)
    assert plan_data["run_id"] == "cli-run"
    assert len(plan_data["allocated"]) == 2
    assert plan_data["rejected"] == ["gamma"]
    assert plan_data["cleanup_receipt"]["desktop_ids"] == ["desktop-0", "desktop-1"]

    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan_data), encoding="utf-8")

    rc2 = main(["cleanup", "--plan-file", str(plan_file), "--json"])
    assert rc2 == 0
    receipt_data = json.loads(capsys.readouterr().out)
    assert receipt_data["run_id"] == "cli-run"
    assert receipt_data["desktop_ids"] == ["desktop-0", "desktop-1"]
    assert len(receipt_data["profile_dirs"]) == 2
    assert receipt_data["verified"] is False
