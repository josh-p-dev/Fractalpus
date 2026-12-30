"""Behavioral and chaos tests for the native GUI dogfooding gauntlet."""

from __future__ import annotations

import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from fractalpus.ghost_hands import dogfood_chaos_probes
from fractalpus.ghost_hands.dogfood_chaos_probes import (
    FocusClipboardMonitor,
    detect_opaque_black_frame,
    probe_copilot_preemption,
    probe_uia_timeout_and_fallback,
    run_opaque_black_synthetic_probe,
)
from fractalpus.ghost_hands.dogfood_fixtures import (
    BANNED_MSIX_STUBS,
    FIXTURE_SPECS,
    assert_safe_non_msix,
    is_msix_or_reparse_stub,
)
from fractalpus.ghost_hands.dogfood_native_gui import (
    BudgetLedger,
    DiskGuardError,
    EXIT_DISK_GUARD_FAIL_CLOSED,
    EXIT_JEV_COST_CAP_EXCEEDED,
    EXIT_KILL_SWITCH_OR_POLICY_PAUSE,
    EXIT_MISSING_BINARY_OR_PREREQ,
    EXIT_OK,
    EXIT_P0_CHAOS_BREACH,
    PrivateArtifactRingBuffer,
    compute_dynamic_hdesk_lane_count,
    run_native_gui_gauntlet,
)


def _healthy_disk_usage(_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        total=500 * (1024**3),
        used=100 * (1024**3),
        free=400 * (1024**3),
    )


def _low_disk_usage(free_gb: float = 10.0) -> SimpleNamespace:
    return SimpleNamespace(
        total=100 * (1024**3),
        used=int((100.0 - free_gb) * (1024**3)),
        free=int(free_gb * (1024**3)),
    )


# ---------------------------------------------------------------------------
# 1. MSIX / reparse-point executable guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_path",
    [
        r"C:\Windows\System32\mspaint.exe",
        r"C:\Windows\System32\notepad.exe",
        r"C:\Windows\System32\calc.exe",
        r"C:\Program Files\WindowsApps\Microsoft.Paint_11.2401\PaintApp\mspaint.exe",
        r"C:\Program Files\WindowsApps\SomeVendor.App_1.0\app.exe",
    ],
)
def test_msix_guard_blocks_stub_and_windowsapps_paths(blocked_path: str) -> None:
    blocked, reason = is_msix_or_reparse_stub(blocked_path)
    assert blocked is True
    assert reason
    with pytest.raises(ValueError):
        assert_safe_non_msix(blocked_path)


def test_msix_guard_allows_ordinary_exe_and_exposes_registry(tmp_path: Path) -> None:
    assert {"mspaint.exe", "notepad.exe", "calc.exe"}.issubset(BANNED_MSIX_STUBS)
    assert "charmap" in FIXTURE_SPECS

    benign = tmp_path / "fixture_app.exe"
    benign.write_bytes(b"MZ")
    blocked, reason = is_msix_or_reparse_stub(str(benign))
    assert blocked is False
    assert reason == ""
    assert_safe_non_msix(str(benign))


# ---------------------------------------------------------------------------
# 2. Opaque-black frame detection
# ---------------------------------------------------------------------------


def test_opaque_black_rgba_frame_is_rejected() -> None:
    black_rgba = bytes([0, 0, 0, 255]) * (8 * 8)
    result = detect_opaque_black_frame(black_rgba, width=8, height=8)
    assert result["is_opaque_black"] is True
    assert result["rejected"] is True
    assert result["non_black_rgb_pixels"] == 0

    synth = run_opaque_black_synthetic_probe()
    assert synth["passed"] is True


def test_non_black_rgb_frame_passes() -> None:
    colored_rgba = bytes([40, 120, 200, 255]) * (8 * 8)
    result = detect_opaque_black_frame(colored_rgba, width=8, height=8)
    assert result["is_opaque_black"] is False
    assert result["rejected"] is False
    assert result["non_black_rgb_pixels"] == 64


# ---------------------------------------------------------------------------
# 3. UIA timeout / fallback records uia_fallback_reason
# ---------------------------------------------------------------------------


def test_uia_timeout_populates_fallback_reason() -> None:
    outcome = probe_uia_timeout_and_fallback(timeout_ms=50, simulate_timeout=True)
    assert outcome["ok"] is True
    assert outcome["fallback_used"] is True
    assert outcome["uia_fallback_reason"]
    assert "timeout" in outcome["uia_fallback_reason"].lower()

    monitor = FocusClipboardMonitor(poll_interval_s=0.01)
    assert monitor.summary()["samples"] == 0


# ---------------------------------------------------------------------------
# 4. Unarmed foreground_copilot fails closed
# ---------------------------------------------------------------------------


def test_unarmed_foreground_copilot_fails_closed() -> None:
    result = probe_copilot_preemption()
    assert result["blocked_without_arm"] is True
    assert result["policy_result"]["allowed"] is False


# ---------------------------------------------------------------------------
# 5. PrivateArtifactRingBuffer invariants
# ---------------------------------------------------------------------------


def test_ring_buffer_enforces_jpeg_q80_size_cap_and_ttl(tmp_path: Path) -> None:
    buf = PrivateArtifactRingBuffer(
        artifact_root=tmp_path,
        codec="jpeg:80",
        max_bundle_mb=1,
        native_share_mb=1,
        ttl_hours=24,
        disk_usage_fn=_healthy_disk_usage,
    )
    assert buf.codec == "jpeg:80"

    # Tighten effective_cap_bytes for fast deterministic eviction check.
    buf.effective_cap_bytes = 1024
    p1 = buf.write_frame("frame_1", b"A" * 600)
    old_ts = time.time() - 60
    os.utime(p1, (old_ts, old_ts))
    p2 = buf.write_frame("frame_2", b"B" * 600)

    assert p2.exists()
    assert not p1.exists()
    total_size = sum(f.stat().st_size for f in tmp_path.glob("*") if f.is_file())
    assert total_size <= 1024

    # Simulate an entry older than 24h and verify TTL reaping.
    expired_ts = time.time() - (24 * 3600 + 60)
    os.utime(p2, (expired_ts, expired_ts))
    reaped = buf.reap_expired()
    assert p2.name in reaped
    assert not p2.exists()


def test_ring_buffer_fails_closed_below_disk_floor(tmp_path: Path) -> None:
    assert EXIT_DISK_GUARD_FAIL_CLOSED == 4
    buf = PrivateArtifactRingBuffer(
        artifact_root=tmp_path,
        min_free_gb=15.0,
        disk_usage_fn=lambda _p: _low_disk_usage(10.0),
    )
    with pytest.raises(DiskGuardError):
        buf.write_frame("frame_low_disk", b"X" * 32)


# ---------------------------------------------------------------------------
# 6. Gauntlet exit codes (0, 2, 3, 4, 5, 6) and dynamic HDESK headroom
# ---------------------------------------------------------------------------


def test_gauntlet_exit_codes_0_2_3_4_5_6(tmp_path: Path) -> None:
    cli_exe = tmp_path / "ghost_hands_cli.exe"
    daemon_exe = tmp_path / "culd.exe"
    cli_exe.write_bytes(b"MZ")
    daemon_exe.write_bytes(b"MZ")
    missing_ks = tmp_path / "no_kill_switch"
    art_root = tmp_path / "artifacts"

    # EXIT_OK (0)
    res_ok = run_native_gui_gauntlet(
        hdesk_count=1,
        artifact_root=art_root,
        kill_switch_path=missing_ks,
        ghost_hands_cli_exe=cli_exe,
        daemon_exe=daemon_exe,
        disk_usage_fn=_healthy_disk_usage,
        fixture_names=("charmap",),
    )
    assert res_ok["exit_code"] == EXIT_OK == 0

    # EXIT_KILL_SWITCH_OR_POLICY_PAUSE (2)
    ks_file = tmp_path / "kill_switch"
    ks_file.write_text("stop", encoding="utf-8")
    res_ks = run_native_gui_gauntlet(
        artifact_root=art_root,
        kill_switch_path=ks_file,
        ghost_hands_cli_exe=cli_exe,
        daemon_exe=daemon_exe,
        disk_usage_fn=_healthy_disk_usage,
    )
    assert res_ks["exit_code"] == EXIT_KILL_SWITCH_OR_POLICY_PAUSE == 2

    # EXIT_P0_CHAOS_BREACH (3)
    with patch.object(
        dogfood_chaos_probes,
        "run_opaque_black_synthetic_probe",
        return_value={"passed": False, "breach": True},
    ):
        res_chaos = run_native_gui_gauntlet(
            hdesk_count=1,
            artifact_root=art_root,
            kill_switch_path=missing_ks,
            ghost_hands_cli_exe=cli_exe,
            daemon_exe=daemon_exe,
            disk_usage_fn=_healthy_disk_usage,
            fixture_names=("charmap",),
        )
    assert res_chaos["exit_code"] == EXIT_P0_CHAOS_BREACH == 3

    # EXIT_DISK_GUARD_FAIL_CLOSED (4)
    res_disk = run_native_gui_gauntlet(
        artifact_root=art_root,
        kill_switch_path=missing_ks,
        ghost_hands_cli_exe=cli_exe,
        daemon_exe=daemon_exe,
        disk_usage_fn=lambda _p: _low_disk_usage(10.0),
    )
    assert res_disk["exit_code"] == EXIT_DISK_GUARD_FAIL_CLOSED == 4

    # EXIT_MISSING_BINARY_OR_PREREQ (5)
    res_missing = run_native_gui_gauntlet(
        artifact_root=art_root,
        kill_switch_path=missing_ks,
        ghost_hands_cli_exe=tmp_path / "missing_cli.exe",
        daemon_exe=tmp_path / "missing_culd.exe",
        disk_usage_fn=_healthy_disk_usage,
    )
    assert res_missing["exit_code"] == EXIT_MISSING_BINARY_OR_PREREQ == 5

    # EXIT_JEV_COST_CAP_EXCEEDED (6)
    exhausted_ledger = BudgetLedger(max_cost_per_run_usd=0.0, daily_spend_usd=5.0, max_cost_per_day_usd=2.0)
    res_cap = run_native_gui_gauntlet(
        hdesk_count=1,
        artifact_root=art_root,
        kill_switch_path=missing_ks,
        ghost_hands_cli_exe=cli_exe,
        daemon_exe=daemon_exe,
        disk_usage_fn=_healthy_disk_usage,
        fixture_names=("charmap",),
        budget_ledger=exhausted_ledger,
    )
    assert res_cap["exit_code"] == EXIT_JEV_COST_CAP_EXCEEDED == 6


def test_dynamic_hdesk_honors_above_six_when_headroom_permits(tmp_path: Path) -> None:
    cli_exe = tmp_path / "ghost_hands_cli.exe"
    daemon_exe = tmp_path / "culd.exe"
    cli_exe.write_bytes(b"MZ")
    daemon_exe.write_bytes(b"MZ")
    missing_ks = tmp_path / "no_kill_switch"
    art_root = tmp_path / "artifacts_high_ram"

    requested_count = 12
    res = run_native_gui_gauntlet(
        hdesk_count=requested_count,
        artifact_root=art_root,
        kill_switch_path=missing_ks,
        ghost_hands_cli_exe=cli_exe,
        daemon_exe=daemon_exe,
        disk_usage_fn=_healthy_disk_usage,
        fixture_names=("charmap",),
        available_ram_mb=16384.0,
        desktop_heap_kb=20480.0,
    )
    assert res["exit_code"] == EXIT_OK
    assert res["requested_hdesk_count"] == requested_count
    assert res["effective_hdesk_count"] == requested_count
    assert res["available_ram_mb"] == 16384.0
    assert res["governing_constraint"] == "requested"
    assert len(res["fixtures"]) == res["effective_hdesk_count"]


def test_dynamic_hdesk_scales_down_under_low_ram_and_low_heap(tmp_path: Path) -> None:
    cli_exe = tmp_path / "ghost_hands_cli.exe"
    daemon_exe = tmp_path / "culd.exe"
    cli_exe.write_bytes(b"MZ")
    daemon_exe.write_bytes(b"MZ")
    missing_ks = tmp_path / "no_kill_switch"

    # Low RAM backpressure via injectable headroom_probe
    res_low_ram = run_native_gui_gauntlet(
        hdesk_count=10,
        artifact_root=tmp_path / "artifacts_low_ram",
        kill_switch_path=missing_ks,
        ghost_hands_cli_exe=cli_exe,
        daemon_exe=daemon_exe,
        disk_usage_fn=_healthy_disk_usage,
        fixture_names=("charmap",),
        headroom_probe=lambda: {"ram_available_bytes": int(1800 * 1024 * 1024)},
    )
    assert res_low_ram["exit_code"] == EXIT_OK
    assert res_low_ram["requested_hdesk_count"] == 10
    assert 1 <= res_low_ram["effective_hdesk_count"] < 10
    assert res_low_ram["available_ram_mb"] == 1800.0
    assert res_low_ram["governing_constraint"] == "os_available_ram"
    assert len(res_low_ram["fixtures"]) == res_low_ram["effective_hdesk_count"]

    # Low Windows desktop heap backpressure
    heap_gov = compute_dynamic_hdesk_lane_count(
        10,
        available_ram_mb=16384.0,
        desktop_heap_kb=3072.0,
    )
    assert heap_gov["requested_hdesk_count"] == 10
    assert heap_gov["effective_hdesk_count"] == 2
    assert heap_gov["governing_constraint"] == "windows_desktop_heap"
