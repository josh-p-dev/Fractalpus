"""Behavioral tests for Cross-Project Live Pressure Telemetry & Advisory Aggregation."""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from fractalpus.rsi_cockpit.cross_project_pressure_telemetry import (
    ADVISORY_MODES,
    SCHEMA_VERSION,
    CrossProjectPressureSnapshot,
    DiskFreeReading,
    RepoPressureSnapshot,
    aggregate_cross_project_pressure_telemetry,
    collect_repo_disk_hygiene_receipt,
    sample_disk_free_reading,
)
from fractalpus.runtime.headroom_broker import (
    CrossProjectHeadroomBroker,
    GpuHeadroomReading,
    MachineHeadroomSample,
    RetryAfterWindow,
)

_GIB = 1024**3


def _make_sample(
    *,
    cpu_pct: float = 22.5,
    ram_pct: float = 34.0,
    ram_available_mb: float = 21626.0,
    ram_total_mb: float = 32768.0,
    source: str = "synthetic-os",
    timestamp: float = 2000.0,
    gpu: GpuHeadroomReading | None = None,
    active_429_windows: tuple[RetryAfterWindow, ...] = (),
) -> MachineHeadroomSample:
    return MachineHeadroomSample(
        cpu_pct=cpu_pct,
        ram_pct=ram_pct,
        ram_available_mb=ram_available_mb,
        ram_total_mb=ram_total_mb,
        source=source,
        timestamp=timestamp,
        gpu=gpu,
        active_429_windows=active_429_windows,
    )


def _make_gpu(
    *,
    utilization_pct: float = 18.0,
    vram_used_mb: float = 3072.0,
    vram_total_mb: float = 24576.0,
) -> GpuHeadroomReading:
    vram_pct = round((vram_used_mb / vram_total_mb) * 100.0, 2) if vram_total_mb > 0 else 0.0
    return GpuHeadroomReading(
        utilization_pct=utilization_pct,
        vram_used_mb=vram_used_mb,
        vram_total_mb=vram_total_mb,
        vram_utilization_pct=vram_pct,
        source="nvidia-smi",
    )


def _make_disk_usage_fn(free_gb: float, total_gb: float) -> Any:
    total_bytes = int(total_gb * _GIB)
    free_bytes = int(free_gb * _GIB)
    used_bytes = max(0, total_bytes - free_bytes)

    def _usage(_path: str | Path) -> shutil._ntuple_diskusage:
        return shutil._ntuple_diskusage(total=total_bytes, used=used_bytes, free=free_bytes)

    return _usage


def _make_broker(
    tmp_path: Path,
    *,
    now_ref: list[float],
    cpu_pct: float = 22.5,
    ram_pct: float = 34.0,
    gpu: GpuHeadroomReading | None = None,
) -> CrossProjectHeadroomBroker:
    def _clock() -> float:
        return now_ref[0]

    def _sampler(windows: Sequence[RetryAfterWindow]) -> MachineHeadroomSample:
        return _make_sample(
            cpu_pct=cpu_pct,
            ram_pct=ram_pct,
            timestamp=now_ref[0],
            gpu=gpu,
            active_429_windows=tuple(windows),
        )

    return CrossProjectHeadroomBroker(
        state_file=tmp_path / "broker.json",
        clock=_clock,
        headroom_sampler=_sampler,
    )


def test_multi_repo_pressure_aggregation_fields_and_fair_share(tmp_path: Path) -> None:
    now = [2000.0]
    gpu = _make_gpu(utilization_pct=18.0, vram_used_mb=3072.0, vram_total_mb=24576.0)
    broker = _make_broker(tmp_path, now_ref=now, cpu_pct=28.0, ram_pct=41.0, gpu=gpu)

    alpha_ws = tmp_path / "repo-alpha"
    beta_ws = tmp_path / "repo-beta"
    alpha_ws.mkdir()
    beta_ws.mkdir()

    for _ in range(3):
        dec = broker.request_admission(workspace=str(alpha_ws), provider="gemini")
        assert dec.admitted is True
    dec_beta = broker.request_admission(workspace=str(beta_ws), provider="openai")
    assert dec_beta.admitted is True

    snap = aggregate_cross_project_pressure_telemetry(
        broker,
        repos=[
            {"repo": "repo-alpha", "workspace": str(alpha_ws), "provider": "gemini"},
            {"repo": "repo-beta", "workspace": str(beta_ws), "provider": "openai"},
        ],
        now=now[0],
        disk_usage_fn=_make_disk_usage_fn(free_gb=180.0, total_gb=500.0),
    )

    assert isinstance(snap, CrossProjectPressureSnapshot)
    assert snap.schema_version == SCHEMA_VERSION
    assert snap.timestamp == pytest.approx(2000.0)
    assert snap.cpu_pct == pytest.approx(28.0)
    assert snap.ram_pct == pytest.approx(41.0)
    assert snap.ram_available_mb == pytest.approx(21626.0)
    assert snap.ram_total_mb == pytest.approx(32768.0)
    assert snap.gpu_utilization_pct == pytest.approx(18.0)
    assert snap.vram_used_mb == pytest.approx(3072.0)
    assert snap.vram_total_mb == pytest.approx(24576.0)
    assert snap.vram_utilization_pct == pytest.approx(12.5)
    assert snap.total_active_leases == 4
    assert snap.sample_source == "synthetic-os"
    assert snap.overall_advisory in ADVISORY_MODES
    assert snap.overall_advisory == "admit_unbounded"
    assert snap.admission_mode == "unbounded"
    assert snap.cap is None

    by_repo = {item.repo: item for item in snap.repos}
    assert set(by_repo) == {"repo-alpha", "repo-beta"}

    alpha = by_repo["repo-alpha"]
    beta = by_repo["repo-beta"]
    assert isinstance(alpha, RepoPressureSnapshot)
    assert alpha.active_leases == 3
    assert alpha.total_active_leases == 4
    assert alpha.lease_share_ratio == pytest.approx(0.75)
    assert alpha.priority_score == pytest.approx(0.25)
    assert alpha.cap is None
    assert alpha.admitted is True

    assert beta.active_leases == 1
    assert beta.total_active_leases == 4
    assert beta.lease_share_ratio == pytest.approx(0.25)
    assert beta.priority_score == pytest.approx(0.75)
    assert beta.cap is None
    assert beta.admitted is True


def test_unbounded_green_admission_with_many_active_leases(tmp_path: Path) -> None:
    now = [3000.0]
    broker = _make_broker(tmp_path, now_ref=now, cpu_pct=19.0, ram_pct=29.0)
    ws_one = tmp_path / "ws-one"
    ws_two = tmp_path / "ws-two"
    ws_one.mkdir()
    ws_two.mkdir()

    for _ in range(18):
        assert broker.request_admission(workspace=str(ws_one)).admitted is True
    for _ in range(10):
        assert broker.request_admission(workspace=str(ws_two)).admitted is True

    snap = aggregate_cross_project_pressure_telemetry(
        broker,
        repos=[
            {"repo": "ws-one", "workspace": str(ws_one)},
            {"repo": "ws-two", "workspace": str(ws_two)},
        ],
        now=now[0],
        disk_usage_fn=_make_disk_usage_fn(free_gb=250.0, total_gb=512.0),
    )

    assert snap.total_active_leases == 28
    assert snap.overall_advisory == "admit_unbounded"
    assert snap.admission_mode == "unbounded"
    assert snap.cap is None
    assert len(snap.repos) == 2
    for repo_snap in snap.repos:
        assert repo_snap.advisory == "admit_unbounded"
        assert repo_snap.admission_mode == "unbounded"
        assert repo_snap.cap is None
        assert repo_snap.admitted is True


def test_429_retry_after_deferral_and_provider_scoping(tmp_path: Path) -> None:
    now = [4000.0]
    broker = _make_broker(tmp_path, now_ref=now, cpu_pct=15.0, ram_pct=25.0)
    ws_gemini = tmp_path / "ws-gemini"
    ws_other = tmp_path / "ws-other"
    ws_gemini.mkdir()
    ws_other.mkdir()

    broker.record_rate_limit(
        provider="gemini",
        retry_after_seconds=45.0,
        workspace=str(ws_gemini),
        reason="http_429_quota",
    )

    snap = aggregate_cross_project_pressure_telemetry(
        broker,
        repos=[
            {"repo": "ws-gemini", "workspace": str(ws_gemini), "provider": "gemini"},
            {"repo": "ws-other", "workspace": str(ws_other), "provider": "openai"},
        ],
        now=now[0],
        disk_usage_fn=_make_disk_usage_fn(free_gb=200.0, total_gb=500.0),
    )

    assert snap.overall_advisory == "defer_retry_after"
    assert snap.admission_mode == "deferred"
    assert snap.cap is None
    assert len(snap.active_429_windows) == 1
    assert snap.active_429_windows[0].provider == "gemini"

    by_repo = {item.repo: item for item in snap.repos}
    gemini_repo = by_repo["ws-gemini"]
    other_repo = by_repo["ws-other"]

    assert gemini_repo.advisory == "defer_retry_after"
    assert gemini_repo.admission_mode == "deferred"
    assert gemini_repo.admitted is False
    assert gemini_repo.retry_after_seconds > 0.0
    assert "gemini" in gemini_repo.active_429_providers
    assert gemini_repo.cap is None

    assert other_repo.advisory == "admit_unbounded"
    assert other_repo.admission_mode == "unbounded"
    assert other_repo.admitted is True
    assert other_repo.retry_after_seconds == pytest.approx(0.0)
    assert other_repo.active_429_providers == ()
    assert other_repo.cap is None


def test_disk_floor_warning_and_critical_with_hygiene_receipt(tmp_path: Path) -> None:
    warn_ws = tmp_path / "warn-ws"
    crit_ws = tmp_path / "crit-ws"
    warn_ws.mkdir()
    crit_ws.mkdir()

    warn_receipt = {
        "ok": True,
        "dry_run": True,
        "reaped": 2,
        "bytes_reclaimed": 4096,
        "errors": [],
    }
    crit_receipt = {
        "ok": True,
        "dry_run": False,
        "reaped": 1,
        "bytes_reclaimed": 8192,
        "errors": ["locked_entry"],
    }

    warn_reading = sample_disk_free_reading(
        warn_ws,
        warning_free_gb=15.0,
        critical_free_gb=5.0,
        warning_free_pct=10.0,
        critical_free_pct=5.0,
        hygiene_receipt=warn_receipt,
        disk_usage_fn=_make_disk_usage_fn(free_gb=12.0, total_gb=100.0),
    )
    assert isinstance(warn_reading, DiskFreeReading)
    assert warn_reading.warning_level == "warning"
    assert warn_reading.early_warning is not None
    assert warn_reading.early_warning.startswith("disk_floor_warning:")
    assert warn_reading.hygiene_bytes_reclaimed == 4096
    assert warn_reading.hygiene_reaped == 2
    assert warn_reading.hygiene_errors == ()

    crit_reading = sample_disk_free_reading(
        crit_ws,
        warning_free_gb=15.0,
        critical_free_gb=5.0,
        warning_free_pct=10.0,
        critical_free_pct=5.0,
        hygiene_receipt=crit_receipt,
        disk_usage_fn=_make_disk_usage_fn(free_gb=3.5, total_gb=100.0),
    )
    assert crit_reading.warning_level == "critical"
    assert crit_reading.early_warning is not None
    assert crit_reading.early_warning.startswith("disk_floor_critical:")
    assert crit_reading.hygiene_bytes_reclaimed == 8192
    assert crit_reading.hygiene_reaped == 1
    assert crit_reading.hygiene_errors == ("locked_entry",)

    snap = aggregate_cross_project_pressure_telemetry(
        repos=[
            {
                "repo": "warn-repo",
                "workspace": str(warn_ws),
                "hygiene_receipt": warn_receipt,
                "disk_reading": warn_reading,
            },
            {
                "repo": "crit-repo",
                "workspace": str(crit_ws),
                "hygiene_receipt": crit_receipt,
                "disk_reading": crit_reading,
            },
        ],
        sample=_make_sample(cpu_pct=14.0, ram_pct=22.0),
    )

    assert snap.overall_advisory == "disk_floor_warning"
    assert snap.admission_mode == "paced"
    assert snap.cap is None
    assert len(snap.drive_exhaustion_warnings) == 2
    assert any(w.startswith("disk_floor_warning:") for w in snap.drive_exhaustion_warnings)
    assert any(w.startswith("disk_floor_critical:") for w in snap.drive_exhaustion_warnings)
    for repo_snap in snap.repos:
        assert repo_snap.advisory == "disk_floor_warning"
        assert repo_snap.cap is None
        assert repo_snap.admitted is True


def test_broker_live_seam_and_disk_hygiene_cell_integration(tmp_path: Path) -> None:
    now = [5000.0]
    broker = _make_broker(tmp_path, now_ref=now, cpu_pct=20.0, ram_pct=30.0)
    repo_root = tmp_path / "repo-live"
    repo_root.mkdir(parents=True)
    scratch_root = tmp_path / "scratch-root"
    stale_dir = scratch_root / "pytest-stale-sample"
    stale_dir.mkdir(parents=True)
    stale_file = stale_dir / "payload.bin"
    stale_file.write_bytes(b"x" * 2048)

    old_ts = time.time() - (12 * 3600)
    os.utime(stale_dir, (old_ts, old_ts))
    os.utime(stale_file, (old_ts, old_ts))

    receipt = collect_repo_disk_hygiene_receipt(
        repo_root,
        dry_run=True,
        max_age_sec=3600.0,
        scan_roots=[scratch_root],
    )
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["reaped"] >= 1
    assert receipt["bytes_reclaimed"] >= 2048
    assert receipt["errors"] == []
    # Dry run must not delete the stale directory.
    assert stale_file.exists()

    snap = broker.aggregate_cross_project_pressure_telemetry(
        repos=[
            {
                "repo": "repo-live",
                "workspace": str(repo_root),
                "hygiene_receipt": receipt,
            }
        ],
        now=now[0],
        disk_usage_fn=_make_disk_usage_fn(free_gb=120.0, total_gb=500.0),
    )

    assert isinstance(snap, CrossProjectPressureSnapshot)
    assert snap.overall_advisory == "admit_unbounded"
    assert snap.admission_mode == "unbounded"
    assert snap.cap is None
    assert len(snap.repos) == 1
    disk = snap.repos[0].disk
    assert disk is not None
    assert disk.hygiene_reaped == receipt["reaped"]
    assert disk.hygiene_bytes_reclaimed == receipt["bytes_reclaimed"]
    assert disk.hygiene_errors == ()


def test_moderate_os_pressure_pacing_vs_starved_sibling_admit(tmp_path: Path) -> None:
    now = [6000.0]
    broker = _make_broker(tmp_path, now_ref=now, cpu_pct=70.0, ram_pct=40.0)
    busy_ws = tmp_path / "busy-ws"
    starved_ws = tmp_path / "starved-ws"
    busy_ws.mkdir()
    starved_ws.mkdir()

    # Seed an active lease directly on busy_ws so moderate OS pressure triggers
    # pace for busy_ws and fair-share admit for starved_ws.
    state = {
        "version": 1,
        "leases": {
            "lease-1": {
                "lease_id": "lease-1",
                "workspace": str(busy_ws),
                "provider": None,
                "acquired_at": now[0],
                "heartbeat_at": now[0],
            }
        },
        "rate_limits": [],
    }
    (tmp_path / "broker.json").write_text(json.dumps(state), encoding="utf-8")

    snap = aggregate_cross_project_pressure_telemetry(
        broker,
        repos=[
            {"repo": "busy-repo", "workspace": str(busy_ws)},
            {"repo": "starved-repo", "workspace": str(starved_ws)},
        ],
        now=now[0],
        disk_usage_fn=_make_disk_usage_fn(free_gb=200.0, total_gb=500.0),
    )

    by_repo = {item.repo: item for item in snap.repos}
    busy = by_repo["busy-repo"]
    starved = by_repo["starved-repo"]

    assert busy.advisory == "pace"
    assert busy.admission_mode == "paced"
    assert busy.admitted is False
    assert busy.retry_after_seconds > 0.0
    assert busy.cap is None

    assert starved.advisory == "admit_unbounded"
    assert starved.admission_mode == "unbounded"
    assert starved.admitted is True
    assert starved.cap is None

    assert snap.overall_advisory == "pace"
    assert snap.admission_mode == "paced"
    assert snap.cap is None


def test_snapshot_to_dict_is_json_serializable(tmp_path: Path) -> None:
    now = [7000.0]
    gpu = _make_gpu(utilization_pct=42.0, vram_used_mb=6144.0, vram_total_mb=24576.0)
    broker = _make_broker(tmp_path, now_ref=now, cpu_pct=31.0, ram_pct=44.0, gpu=gpu)
    ws = tmp_path / "json-repo"
    ws.mkdir()
    broker.record_rate_limit(provider="gemini", retry_after_seconds=20.0, workspace=str(ws))

    snap = aggregate_cross_project_pressure_telemetry(
        broker,
        repos=[
            {
                "repo": "json-repo",
                "workspace": str(ws),
                "provider": "gemini",
                "hygiene_receipt": {
                    "ok": True,
                    "dry_run": True,
                    "reaped": 1,
                    "bytes_reclaimed": 1024,
                    "errors": [],
                },
            }
        ],
        now=now[0],
        disk_usage_fn=_make_disk_usage_fn(free_gb=10.0, total_gb=100.0),
    )

    payload = snap.to_dict()
    encoded = json.dumps(payload, sort_keys=True)
    decoded = json.loads(encoded)

    assert decoded["schema_version"] == SCHEMA_VERSION
    assert decoded["cap"] is None
    assert decoded["overall_advisory"] == "defer_retry_after"
    assert decoded["admission_mode"] == "deferred"
    assert len(decoded["repos"]) == 1
    assert decoded["repos"][0]["cap"] is None
    assert len(decoded["active_429_windows"]) == 1
    assert len(decoded["disk_readings"]) == 1
    assert decoded["disk_readings"][0]["hygiene_bytes_reclaimed"] == 1024
