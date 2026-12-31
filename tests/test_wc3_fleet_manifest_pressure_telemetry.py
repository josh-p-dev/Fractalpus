"""Behavioral tests for WC-3 (#7185) fleet manifest hygiene and pressure telemetry rollups."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.fleet import fleet_coordinator
from fractalpus.fleet.fleet_manifest import (
    FleetManifest,
    FleetRepo,
    prune_stale_manifest_repos,
    validate_manifest_hygiene,
)
from fractalpus.rsi_cockpit.cross_project_pressure_telemetry import (
    CrossProjectPressureSnapshot,
    DiskFreeReading,
    RepoPressureSnapshot,
    aggregate_pressure_rollup,
    build_pressure_telemetry_receipt,
)
from fractalpus.runtime.headroom_broker import (
    MachineHeadroomSample,
    RetryAfterWindow,
)


def _make_sample(
    *,
    timestamp: float = 1700000000.0,
    cpu_pct: float = 20.0,
    ram_pct: float = 35.0,
    active_429_windows: tuple[RetryAfterWindow, ...] = (),
) -> MachineHeadroomSample:
    return MachineHeadroomSample(
        timestamp=timestamp,
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
        ram_available_mb=10240.0,
        ram_total_mb=16384.0,
        gpu=None,
        active_429_windows=active_429_windows,
        source="synthetic",
    )


def _make_snapshot(
    *,
    timestamp: float = 1700000000.0,
    repos: tuple[RepoPressureSnapshot, ...] = (),
    active_429_windows: tuple[RetryAfterWindow, ...] = (),
    drive_exhaustion_warnings: tuple[str, ...] = (),
    overall_advisory: str = "admit_unbounded",
    admission_mode: str = "unbounded",
    total_active_leases: int = 0,
) -> CrossProjectPressureSnapshot:
    return CrossProjectPressureSnapshot(
        schema_version="1.0",
        timestamp=timestamp,
        admission_mode=admission_mode,
        cap=None,
        overall_advisory=overall_advisory,
        cpu_pct=20.0,
        ram_pct=35.0,
        ram_available_mb=10240.0,
        ram_total_mb=16384.0,
        gpu_utilization_pct=None,
        vram_utilization_pct=None,
        vram_used_mb=None,
        vram_total_mb=None,
        total_active_leases=total_active_leases,
        active_429_windows=active_429_windows,
        disk_readings=(),
        drive_exhaustion_warnings=drive_exhaustion_warnings,
        repos=repos,
        sample_source="synthetic",
    )


def test_validate_manifest_hygiene_all_cases(tmp_path: Path) -> None:
    valid_dir = tmp_path / "repo-valid"
    valid_dir.mkdir()
    dup_dir = tmp_path / "repo-dup"
    dup_dir.mkdir()
    not_a_dir = tmp_path / "plain-file.txt"
    not_a_dir.write_text("not a repo dir", encoding="utf-8")
    stale_dir = tmp_path / "repo-missing"

    manifest = FleetManifest(
        name="wc3-hygiene",
        repos=(
            FleetRepo(name="valid", visibility="public", path=str(valid_dir)),
            FleetRepo(name="empty", visibility="public", path=""),
            FleetRepo(name="stale", visibility="public", path=str(stale_dir)),
            FleetRepo(name="file_repo", visibility="public", path=str(not_a_dir)),
            FleetRepo(name="dup_a", visibility="public", path=str(dup_dir)),
            FleetRepo(name="dup_b", visibility="public", path=f"{dup_dir}/"),
        ),
    )

    report = validate_manifest_hygiene(manifest, check_paths=True)

    assert report["ok"] is False
    assert report["repo_count"] == 6
    assert report["skipped_repos"] == ["file_repo", "stale"]
    assert report["skipped_count"] == 2
    assert report["active_repos"] == ["dup_a", "dup_b", "empty", "valid"]
    assert report["active_count"] == 4

    kinds_by_repo: dict[str, set[str]] = {}
    for warning in report["warnings"]:
        kinds_by_repo.setdefault(warning["repo"], set()).add(warning["kind"])

    assert "missing_path" in kinds_by_repo.get("empty", set())
    assert "stale_path" in kinds_by_repo.get("stale", set())
    assert "invalid_path" in kinds_by_repo.get("file_repo", set())
    assert "duplicate_path" in kinds_by_repo.get("dup_a", set()) or (
        "duplicate_path" in kinds_by_repo.get("dup_b", set())
    )


def test_validate_manifest_hygiene_all_valid(tmp_path: Path) -> None:
    repo_a = tmp_path / "a"
    repo_b = tmp_path / "b"
    repo_a.mkdir()
    repo_b.mkdir()
    manifest = FleetManifest(
        name="clean",
        repos=(
            FleetRepo(name="a", visibility="public", path=str(repo_a)),
            FleetRepo(name="b", visibility="public", path=str(repo_b)),
        ),
    )
    report = validate_manifest_hygiene(manifest, check_paths=True)
    assert report["ok"] is True
    assert report["skipped_count"] == 0
    assert report["active_count"] == 2
    assert report["warnings"] == []


def test_prune_stale_manifest_repos_cleans_dangling_deps(tmp_path: Path) -> None:
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    stale_dir = tmp_path / "stale"

    manifest = FleetManifest(
        name="prune-test",
        repos=(
            FleetRepo(name="stale", visibility="public", path=str(stale_dir)),
            FleetRepo(
                name="downstream",
                visibility="public",
                path=str(valid_dir),
                depends_on=("stale",),
            ),
        ),
    )

    pruned, report = prune_stale_manifest_repos(manifest, check_paths=True)

    assert report["skipped_repos"] == ["stale"]
    assert [r.name for r in pruned.repos] == ["downstream"]
    assert pruned.repos[0].depends_on == ()
    assert any(w["kind"] == "dangling_dependency" for w in report["warnings"])


def test_plan_and_verify_attach_hygiene_when_check_paths_true(tmp_path: Path) -> None:
    valid_dir = tmp_path / "ok-repo"
    valid_dir.mkdir()
    stale_dir = tmp_path / "missing-repo"

    manifest = FleetManifest(
        name="coord-hygiene",
        repos=(
            FleetRepo(name="ok", visibility="public", path=str(valid_dir)),
            FleetRepo(name="gone", visibility="public", path=str(stale_dir)),
        ),
    )

    plan_result = fleet_coordinator.plan(manifest, check_paths=True)
    verify_result = fleet_coordinator.verify(manifest, check_paths=True)

    assert "hygiene" in plan_result
    assert plan_result["hygiene"]["skipped_repos"] == ["gone"]
    assert "hygiene" in verify_result
    assert verify_result["hygiene"]["skipped_repos"] == ["gone"]


def test_run_wave_skip_stale_paths_runs_valid_sibling(tmp_path: Path) -> None:
    valid_dir = tmp_path / "valid"
    valid_dir.mkdir()
    stale_dir = tmp_path / "stale"
    executed: list[str] = []

    manifest = FleetManifest(
        name="wave-skip",
        repos=(
            FleetRepo(name="valid", visibility="public", path=str(valid_dir)),
            FleetRepo(name="stale", visibility="public", path=str(stale_dir)),
        ),
    )

    def _runner(repo: FleetRepo, _tokens: dict[str, int]) -> dict[str, Any]:
        executed.append(repo.name)
        return {"ok": True}

    receipt = fleet_coordinator.run_wave(
        manifest,
        lease_dir=tmp_path / "leases",
        runner=_runner,
        fail_fast=False,
        skip_stale_paths=True,
    )

    assert executed == ["valid"]
    assert "stale" in receipt["skipped_repos"]
    assert receipt["repos"]["stale"]["status"] == "skipped"
    assert receipt["repos"]["stale"]["outcome"] == "stale_path"
    assert receipt["repos"]["stale"]["executed"] is False
    assert receipt["repos"]["valid"]["ok"] is True


def test_build_pressure_telemetry_receipt_deterministic_digest() -> None:
    disk_warn = DiskFreeReading(
        path="repo-disk",
        free_gb=8.0,
        total_gb=100.0,
        free_pct=8.0,
        warning_level="warning",
        early_warning="disk_floor_warning:repo-disk:free=8.00GB(8.00%)",
    )
    repos = (
        RepoPressureSnapshot(
            repo="alpha",
            workspace="ws-alpha",
            advisory="admit_unbounded",
            admission_mode="unbounded",
            cap=None,
            admitted=True,
            retry_after_seconds=0.0,
            reason="ok",
            active_leases=1,
            total_active_leases=4,
            lease_share_ratio=0.25,
            priority_score=1.0,
            active_429_providers=(),
        ),
        RepoPressureSnapshot(
            repo="beta",
            workspace="ws-beta",
            advisory="defer_retry_after",
            admission_mode="deferred",
            cap=None,
            admitted=False,
            retry_after_seconds=12.0,
            reason="429",
            active_leases=2,
            total_active_leases=4,
            lease_share_ratio=0.5,
            priority_score=0.5,
            active_429_providers=("openai",),
        ),
        RepoPressureSnapshot(
            repo="gamma",
            workspace="ws-gamma",
            advisory="pace",
            admission_mode="paced",
            cap=None,
            admitted=False,
            retry_after_seconds=0.0,
            reason="cpu_high",
            active_leases=1,
            total_active_leases=4,
            lease_share_ratio=0.25,
            priority_score=0.8,
            active_429_providers=(),
        ),
        RepoPressureSnapshot(
            repo="delta",
            workspace="ws-delta",
            advisory="disk_floor_warning",
            admission_mode="paced",
            cap=None,
            admitted=True,
            retry_after_seconds=0.0,
            reason="disk_low",
            active_leases=0,
            total_active_leases=4,
            lease_share_ratio=0.0,
            priority_score=0.9,
            active_429_providers=(),
            disk=disk_warn,
            warnings=(disk_warn.early_warning or "",),
        ),
    )
    window = RetryAfterWindow(
        provider="openai",
        retry_after_until=1700000060.0,
        reason="rate_limit",
        recorded_at=1700000000.0,
        workspace="ws-beta",
    )
    snap = _make_snapshot(
        repos=repos,
        active_429_windows=(window,),
        drive_exhaustion_warnings=(disk_warn.early_warning or "",),
        overall_advisory="defer_retry_after",
        admission_mode="deferred",
        total_active_leases=4,
    )

    receipt_a = build_pressure_telemetry_receipt(snap)
    receipt_b = build_pressure_telemetry_receipt(snap)

    assert receipt_a == receipt_b
    assert receipt_a["cap"] is None
    assert receipt_a["repo_count"] == 4
    assert receipt_a["admitted_count"] == 2
    assert receipt_a["deferred_count"] == 1
    assert receipt_a["paced_count"] == 1
    assert receipt_a["disk_warning_count"] == 1
    assert receipt_a["warning_count"] == 2
    assert receipt_a["active_429_count"] == 1
    assert receipt_a["total_active_leases"] == 4
    assert receipt_a["max_lease_share_ratio"] == 0.5
    expected_advisories = {
        "admit_unbounded",
        "defer_retry_after",
        "disk_floor_warning",
        "pace",
    }
    assert expected_advisories.issubset(receipt_a["advisory_counts"])
    assert list(receipt_a["advisory_counts"]) == sorted(receipt_a["advisory_counts"])

    without_digest = {k: v for k, v in receipt_a.items() if k != "receipt_digest"}
    expected_digest = hashlib.sha256(
        json.dumps(without_digest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert receipt_a["receipt_digest"] == expected_digest

    changed_snap = _make_snapshot(
        repos=repos,
        active_429_windows=(),
        drive_exhaustion_warnings=(),
        overall_advisory="pace",
        admission_mode="paced",
        total_active_leases=4,
    )
    changed_receipt = build_pressure_telemetry_receipt(changed_snap)
    assert changed_receipt["receipt_digest"] != receipt_a["receipt_digest"]


def test_aggregate_pressure_rollup_wrapper() -> None:
    sample = _make_sample()
    rollup = aggregate_pressure_rollup(
        sample=sample,
        repos=("repo-one",),
        disk_usage_fn=lambda _path: (100 * 1024**3, 40 * 1024**3, 60 * 1024**3),
    )
    assert rollup["cap"] is None
    assert rollup["repo_count"] == 1
    assert rollup["admitted_count"] == 1
    assert len(rollup["receipt_digest"]) == 64
