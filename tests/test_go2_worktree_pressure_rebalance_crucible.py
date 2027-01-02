"""Tests for GO-2 (#9174) worktree disk-floor & multi-volume pressure rebalance crucible."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from fractalpus.scale_ops import worktree_pressure_rebalance_crucible as mod
from fractalpus.scale_ops.worktree_pressure_rebalance_crucible import (
    SimulatedVolumeSpec,
    default_volume_specs,
    run_worktree_pressure_rebalance_crucible,
    verify_crucible_receipt_integrity,
    write_crucible_receipt_json,
)

_GIB = 1024 * 1024 * 1024


def test_default_multi_volume_crucible_passes(tmp_path: Path) -> None:
    receipt = run_worktree_pressure_rebalance_crucible(repo_root=tmp_path)
    assert receipt.passed is True
    assert receipt.active_deleted == 0
    assert receipt.active_protection_rate == 1.0
    assert receipt.rm_rf_calls == 0
    assert receipt.orphans_remaining == 0
    assert receipt.waves_below_floor_before > 0
    assert receipt.waves_below_floor_after == 0
    assert receipt.rebalance_count > 0
    assert len(receipt.receipt_sha384) == 96
    assert all(ch in "0123456789abcdef" for ch in receipt.receipt_sha384)
    assert verify_crucible_receipt_integrity(receipt) is True


def test_receipt_sha384_deterministic_across_completed_utc(tmp_path: Path) -> None:
    r1 = run_worktree_pressure_rebalance_crucible(
        repo_root=tmp_path,
        completed_utc="2027-01-01T00:00:00+00:00",
    )
    r2 = run_worktree_pressure_rebalance_crucible(
        repo_root=tmp_path,
        completed_utc="2027-01-02T12:34:56+00:00",
    )
    assert r1.receipt_sha384 == r2.receipt_sha384
    assert verify_crucible_receipt_integrity(r1) is True
    assert verify_crucible_receipt_integrity(r2) is True


def test_tampered_corrupt_short_non_hex_receipt_fails_integrity(tmp_path: Path) -> None:
    receipt = run_worktree_pressure_rebalance_crucible(repo_root=tmp_path)
    tampered_data = dataclasses.replace(receipt, active_deleted=1)
    assert verify_crucible_receipt_integrity(tampered_data) is False
    short_digest = dataclasses.replace(receipt, receipt_sha384="abcd")
    assert verify_crucible_receipt_integrity(short_digest) is False
    non_hex = dataclasses.replace(receipt, receipt_sha384="z" * 96)
    assert verify_crucible_receipt_integrity(non_hex) is False


def test_extreme_pressure_fails_closed_while_protecting_active_leases(tmp_path: Path) -> None:
    vols = (
        SimulatedVolumeSpec(
            volume_id="vol-starved",
            total_bytes=40 * _GIB,
            initial_free_bytes=12 * _GIB,
            disk_floor_bytes=15 * _GIB,
            pressure_curve_bytes=(10 * _GIB,),
            worktree_bytes=2 * _GIB,
            reclaimable_churn_count=1,
            active_leased_count=3,
        ),
    )
    receipt = run_worktree_pressure_rebalance_crucible(vols, repo_root=tmp_path)
    assert receipt.passed is False
    assert receipt.active_deleted == 0
    assert receipt.active_protection_rate == 1.0
    assert receipt.rm_rf_calls == 0
    assert receipt.orphans_remaining == 0
    assert receipt.waves_below_floor_after == 1


def test_rebalance_assignments_exclude_source_and_have_positive_margin(tmp_path: Path) -> None:
    receipt = run_worktree_pressure_rebalance_crucible(repo_root=tmp_path)
    assert receipt.rebalance_assignments
    for assignment in receipt.rebalance_assignments:
        assert assignment.target_volume_id != assignment.source_volume_id
        assert assignment.headroom_margin_bytes > 0


def test_write_crucible_receipt_json_roundtrip_no_bom(tmp_path: Path) -> None:
    receipt = run_worktree_pressure_rebalance_crucible(repo_root=tmp_path)
    out = tmp_path / "receipt.json"
    write_crucible_receipt_json(out, receipt)
    raw = out.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    loaded = json.loads(raw.decode("utf-8"))
    assert loaded["receipt_sha384"] == receipt.receipt_sha384
    assert loaded["active_deleted"] == 0


def test_invalid_inputs_rejected() -> None:
    base = default_volume_specs()[0]
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(())
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible((base, base))
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, volume_id="../evil"),)
        )
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, volume_id="rm " + "-rf"),)
        )
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, total_bytes=True),)  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, initial_free_bytes=base.total_bytes + 1),)
        )
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, disk_floor_bytes=base.total_bytes + 1),)
        )
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, pressure_curve_bytes=()),)
        )
    with pytest.raises(ValueError):
        run_worktree_pressure_rebalance_crucible(
            (dataclasses.replace(base, worktree_bytes=0),)
        )


def test_static_hygiene_no_utc_import_no_invented_cap_no_eta(tmp_path: Path) -> None:
    src = Path(mod.__file__).read_text(encoding="utf-8")
    assert "from datetime import UTC" not in src
    assert "timezone.utc" in src
    for banned in ("HARD_CAP_", "MAX_WORKERS", "MAX_WORKTREES", "MAX_TABS", "clamp_"):
        assert banned not in src
    receipt = run_worktree_pressure_rebalance_crucible(repo_root=tmp_path)
    receipt_json = json.dumps(dataclasses.asdict(receipt)).lower()
    for eta_key in ("eta_seconds", "estimated_remaining", '"eta"'):
        assert eta_key not in receipt_json


def test_disk_floor_gc_delegation_helper(tmp_path: Path) -> None:
    from fractalpus.scale_ops.worktree_disk_floor_gc import (
        run_worktree_pressure_rebalance_crucible as gc_run_crucible,
    )

    receipt = gc_run_crucible(repo_root=tmp_path)
    assert receipt.passed is True
    assert receipt.active_deleted == 0
    assert verify_crucible_receipt_integrity(receipt) is True
