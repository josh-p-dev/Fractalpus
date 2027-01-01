"""Behavioral tests for AJ-2 #7994 sub-10ms wave-plan conflict-cone preflight."""
from __future__ import annotations

import pathlib
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from fractalpus.bus.launch_cells.batch_preflight import (
    validate_manifest_snapshot_candidates,
)
from fractalpus.bus.wave_cone_preflight import (
    WaveConePreflightReceipt,
    globs_may_overlap,
    normalize_cone_glob,
    run_wave_cone_preflight,
)


class _DummyBusError(Exception):
    def __init__(self, msg: str, *, hint: str = "") -> None:
        super().__init__(msg)
        self.hint = hint


def _make_stub_ob() -> SimpleNamespace:
    return SimpleNamespace(
        BusUserError=_DummyBusError,
        normalize_owned_glob=normalize_cone_glob,
        validate_sniper_scope=lambda files: list(files),
        _infer_level_and_role=lambda **_: ("L3", "builder"),
        _format_level_display=lambda lvl: str(lvl).upper(),
        normalize_bus_level=lambda lvl: str(lvl).lower(),
        _validate_reservation_conflicts=lambda *args, **kwargs: None,
        evaluate_manifest_topology=lambda *args, **kwargs: [],
    )


def test_normalize_cone_glob_rejects_invalid() -> None:
    assert normalize_cone_glob(".\\fractalpus\\bus\\a.py") == "fractalpus/bus/a.py"
    with pytest.raises(ValueError, match="empty"):
        normalize_cone_glob("   ")
    with pytest.raises(ValueError, match="repo-relative"):
        normalize_cone_glob("/etc/passwd")
    with pytest.raises(ValueError, match="repo-relative"):
        normalize_cone_glob("C:" + "/Windows/System32/file.py")
    with pytest.raises(ValueError, match="parent traversal"):
        normalize_cone_glob("fractalpus/../secret.py")


def test_200_disjoint_lanes_under_10ms() -> None:
    lanes = [
        {"slot": f"lane-{i}", "owned_globs": [f"fractalpus/mod_{i}/file_{i}.py"]}
        for i in range(200)
    ]
    receipt = run_wave_cone_preflight(lanes, budget_ms=10.0)
    assert isinstance(receipt, WaveConePreflightReceipt)
    assert receipt.ok is True
    assert receipt.lane_count == 200
    assert receipt.glob_count == 200
    assert receipt.conflict_pairs == []
    assert receipt.init_py_contentions == []
    assert receipt.elapsed_ms < 10.0
    assert receipt.within_budget is True
    assert receipt.honesty_level == "unit_verified"
    assert receipt.to_dict()["honesty_level"] == "unit_verified"


def test_exact_path_overlap_fails_closed() -> None:
    lanes = [
        {"slot": "a", "owned_globs": ["fractalpus/bus/x.py"]},
        {"slot": "b", "owned_globs": ["fractalpus/bus/x.py"]},
    ]
    receipt = run_wave_cone_preflight(lanes)
    assert receipt.ok is False
    assert len(receipt.conflict_pairs) == 1
    assert receipt.conflict_pairs[0]["kind"] == "exact"


def test_directory_prefix_and_wildcard_overlaps() -> None:
    assert globs_may_overlap("a/b/**", "a/b/sub/c.py") is True
    assert globs_may_overlap("a/b/*", "a/b/c.py") is True
    assert globs_may_overlap("a/b/*.py", "a/b/foo*.py") is True
    assert globs_may_overlap("**/*.py", "a/b.py") is True
    assert globs_may_overlap("a/b/*.py", "a/b/*.md") is False

    lanes = [
        {"slot": "dir-owner", "owned_globs": ["a/b/**"]},
        {"slot": "file-owner", "owned_globs": ["a/b/sub/c.py"]},
    ]
    receipt = run_wave_cone_preflight(lanes)
    assert receipt.ok is False
    assert len(receipt.conflict_pairs) == 1

    wc_lanes = [
        {"slot": "w1", "owned_globs": ["a/b/*.py"]},
        {"slot": "w2", "owned_globs": ["a/b/foo*.py"]},
    ]
    wc_receipt = run_wave_cone_preflight(wc_lanes)
    assert wc_receipt.ok is False
    assert len(wc_receipt.conflict_pairs) == 1


def test_init_py_contention_detected() -> None:
    lanes = [
        {"slot": "l1", "owned_globs": ["fractalpus/bus/__init__.py"]},
        {"slot": "l2", "owned_globs": ["fractalpus/bus/*"]},
    ]
    receipt = run_wave_cone_preflight(lanes)
    assert receipt.ok is False
    assert len(receipt.conflict_pairs) == 1
    assert len(receipt.init_py_contentions) == 1


def test_allow_overlap_records_but_passes() -> None:
    lanes = [
        {"slot": "l1", "owned_globs": ["fractalpus/bus/__init__.py"]},
        {"slot": "l2", "owned_globs": ["fractalpus/bus/__init__.py"]},
    ]
    receipt = run_wave_cone_preflight(lanes, allow_overlap=True)
    assert receipt.ok is True
    assert len(receipt.conflict_pairs) == 1
    assert len(receipt.init_py_contentions) == 1


def test_batch_preflight_integration_disjoint_and_fail_closed() -> None:
    ob = _make_stub_ob()
    now = datetime.now(timezone.utc)

    # Disjoint passes
    ok = validate_manifest_snapshot_candidates(
        ob=ob,
        snap_manifest={"parent_issue": "7992"},
        snap_pruned=[{"slot": "c1", "owned_globs": ["fractalpus/a.py"]}],
        snap_active_existing=[{"slot": "e1", "owned_globs": ["fractalpus/b.py"]}],
        snap_target_indices=[0],
        snap_now=now,
        cli_parent_cid="parent-cid",
        allow_overlap=False,
        strict_topology=False,
    )
    assert ok is True

    # Overlapping fails closed with BusUserError
    with pytest.raises(_DummyBusError, match="conflict pair"):
        validate_manifest_snapshot_candidates(
            ob=ob,
            snap_manifest={"parent_issue": "7992"},
            snap_pruned=[{"slot": "c1", "owned_globs": ["fractalpus/a.py"]}],
            snap_active_existing=[{"slot": "e1", "owned_globs": ["fractalpus/a.py"]}],
            snap_target_indices=[0],
            snap_now=now,
            cli_parent_cid="parent-cid",
            allow_overlap=False,
            strict_topology=False,
        )

    # __init__.py contention fails closed with init_py_contention=True
    with pytest.raises(_DummyBusError, match="init_py_contention=True"):
        validate_manifest_snapshot_candidates(
            ob=ob,
            snap_manifest={"parent_issue": "7992"},
            snap_pruned=[{"slot": "c1", "owned_globs": ["fractalpus/bus/__init__.py"]}],
            snap_active_existing=[{"slot": "e1", "owned_globs": ["fractalpus/bus/**"]}],
            snap_target_indices=[0],
            snap_now=now,
            cli_parent_cid="parent-cid",
            allow_overlap=False,
            strict_topology=False,
        )


def test_path_helper_unused_import_guard() -> None:
    assert pathlib.Path("fractalpus/bus/wave_cone_preflight.py").name == "wave_cone_preflight.py"
