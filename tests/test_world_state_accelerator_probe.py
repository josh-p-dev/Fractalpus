"""Behavioral tests for fail-closed world-state snapshots & hardware accelerator probe."""

from __future__ import annotations

import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from fractalpus.ghost_hands.world_state import WorldStateEntry, WorldStateFabric
from fractalpus.hardware import accelerator_probe as ap


def _make_entry(
    *,
    created_at: Any = None,
    updated_at: Any = None,
    expires_at: Any = None,
    stale: bool = False,
) -> WorldStateEntry:
    now = time.time()
    return WorldStateEntry(
        surface_key="app:test",
        intent="click_ok",
        target_bbox=(10, 20, 30, 40),
        action_spec={"type": "click"},
        agent_id="agent-1",
        source_gear="gear0",
        confidence=0.95,
        pixel_delta=0.0,
        frame_hash="abc123",
        metadata={},
        created_at=now if created_at is None else created_at,
        updated_at=now if updated_at is None else updated_at,
        expires_at=expires_at,
        stale=stale,
    )


class TestWorldStateSnapshotValidation:
    """Fail-closed validation for stale, NaN, Inf, negative, and non-numeric epochs."""

    @pytest.mark.parametrize(
        "bad_epoch",
        [float("nan"), float("inf"), float("-inf"), -1.0, -0.001, "12345", True, False, object()],
    )
    def test_is_expired_rejects_corrupted_expires_at(self, bad_epoch: Any) -> None:
        entry = _make_entry(expires_at=bad_epoch)
        assert entry.is_expired(time.time()) is True

    @pytest.mark.parametrize(
        "bad_epoch",
        [float("nan"), float("inf"), float("-inf"), -5.0, "not-a-number", True],
    )
    def test_is_expired_rejects_corrupted_created_or_updated_at(self, bad_epoch: Any) -> None:
        assert _make_entry(created_at=bad_epoch).is_expired(time.time()) is True
        assert _make_entry(updated_at=bad_epoch).is_expired(time.time()) is True

    @pytest.mark.parametrize("bad_now", [float("nan"), float("inf"), -1.0, "now", True])
    def test_is_expired_rejects_corrupted_now(self, bad_now: Any) -> None:
        entry = _make_entry(expires_at=time.time() + 300.0)
        assert entry.is_expired(bad_now) is True

    def test_fresh_valid_entry_is_not_expired(self) -> None:
        now = time.time()
        entry = _make_entry(created_at=now, updated_at=now, expires_at=now + 60.0)
        assert entry.is_expired(now) is False

    def test_stale_expired_entry_is_expired(self) -> None:
        now = time.time()
        entry = _make_entry(created_at=now - 120.0, updated_at=now - 120.0, expires_at=now - 1.0)
        assert entry.is_expired(now) is True

    @pytest.mark.parametrize(
        "bad_epoch",
        [float("nan"), float("inf"), -10.0, "bad-ts", True],
    )
    def test_lookup_rejects_and_evicts_corrupted_index_entry(
        self, tmp_path: Path, bad_epoch: Any
    ) -> None:
        fabric = WorldStateFabric(storage_dir=tmp_path / "ws")
        try:
            entry = fabric.record_discovery(
                "app:test",
                "btn_submit",
                (1, 2, 3, 4),
                {"type": "click"},
                ttl_s=300.0,
            )
            entry.updated_at = bad_epoch  # type: ignore[assignment]
            assert fabric.lookup("app:test", "btn_submit") is None
            assert fabric.telemetry_snapshot().invalidations >= 1
        finally:
            fabric.close()

    def test_lookup_rejects_invalid_max_age_s(self, tmp_path: Path) -> None:
        fabric = WorldStateFabric(storage_dir=tmp_path / "ws")
        try:
            fabric.record_discovery(
                "app:test",
                "btn_save",
                (1, 2, 3, 4),
                {"type": "click"},
                ttl_s=300.0,
            )
            assert fabric.lookup("app:test", "btn_save", max_age_s=float("nan")) is None
        finally:
            fabric.close()

    def test_lookup_accepts_valid_fresh_entry(self, tmp_path: Path) -> None:
        fabric = WorldStateFabric(storage_dir=tmp_path / "ws")
        try:
            fabric.record_discovery(
                "app:test",
                "btn_open",
                (10, 10, 50, 50),
                {"type": "click"},
                ttl_s=300.0,
            )
            hit = fabric.lookup("app:test", "btn_open", max_age_s=60.0)
            assert hit is not None
            assert hit.target_bbox == (10, 10, 50, 50)
        finally:
            fabric.close()

    def test_load_index_skips_corrupted_sqlite_rows(self, tmp_path: Path) -> None:
        storage = tmp_path / "ws"
        fabric = WorldStateFabric(storage_dir=storage)
        try:
            now = time.time()
            fabric.record_discovery(
                "app:good",
                "valid",
                (0, 0, 10, 10),
                {"type": "click"},
                ttl_s=300.0,
            )
            fabric._conn.execute(
                """
                INSERT INTO world_state_entries (
                    surface_key, intent, target_bbox, action_spec,
                    agent_id, source_gear, confidence, pixel_delta,
                    frame_hash, metadata, created_at, updated_at,
                    expires_at, hits, stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "app:bad",
                    "corrupted_neg",
                    "[0,0,1,1]",
                    "{}",
                    "agent-x",
                    "gear0",
                    0.5,
                    0.0,
                    None,
                    "{}",
                    -5.0,
                    now,
                    now + 60.0,
                    0,
                    0,
                ),
            )
            fabric._conn.execute(
                """
                INSERT INTO world_state_entries (
                    surface_key, intent, target_bbox, action_spec,
                    agent_id, source_gear, confidence, pixel_delta,
                    frame_hash, metadata, created_at, updated_at,
                    expires_at, hits, stale
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "app:bad2",
                    "corrupted_str",
                    "[0,0,1,1]",
                    "{}",
                    "agent-x",
                    "gear0",
                    0.5,
                    0.0,
                    None,
                    "{}",
                    "not-a-float",
                    now,
                    now + 60.0,
                    0,
                    0,
                ),
            )
        finally:
            fabric.close()

        reloaded = WorldStateFabric(storage_dir=storage)
        try:
            assert reloaded.lookup("app:good", "valid") is not None
            assert reloaded.lookup("app:bad", "corrupted_neg") is None
            assert reloaded.lookup("app:bad2", "corrupted_str") is None
        finally:
            reloaded.close()

    def test_telemetry_snapshot_ignores_nan_updated_at(self, tmp_path: Path) -> None:
        fabric = WorldStateFabric(storage_dir=tmp_path / "ws")
        try:
            entry = fabric.record_discovery(
                "app:test",
                "btn_t",
                (1, 2, 3, 4),
                {"type": "click"},
                ttl_s=300.0,
            )
            entry.updated_at = float("nan")
            snap = fabric.telemetry_snapshot()
            assert math.isfinite(snap.freshness_age_s)
        finally:
            fabric.close()


class TestHardwareAcceleratorProbe:
    """Deterministic Windows-safe subprocess probe behavior."""

    def test_run_cmd_applies_windows_silent_subprocess_kwargs(self) -> None:
        captured: dict[str, Any] = {}

        def _fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

        with (
            patch.object(
                ap,
                "windows_silent_subprocess_kwargs",
                return_value={"creationflags": 0x08000000},
            ),
            patch.object(ap.subprocess, "run", side_effect=_fake_run),
        ):
            proc = ap._run_cmd(["dummy-bin", "--version"], timeout_s=2.0)

        assert proc.returncode == 0
        assert captured["kwargs"]["shell"] is False
        assert captured["kwargs"]["creationflags"] == 0x08000000

    def test_probe_cuda_driver_missing_binary_is_deterministic(self) -> None:
        with patch.object(ap, "_find_nvidia_smi", return_value=None):
            cap = ap.probe_cuda_driver()
        assert cap.driver_detected is False
        assert cap.binary_path is None
        assert cap.gpus == []

    def test_probe_cuda_driver_handles_nan_inf_memory_safely(self) -> None:
        fake_proc = subprocess.CompletedProcess(
            ["nvidia-smi"],
            0,
            stdout="GPU A, nan, 550.0\nGPU B, inf, 550.0\nGPU C, 24564, 550.0\n",
            stderr="",
        )
        with (
            patch.object(ap, "_find_nvidia_smi", return_value="nvidia-smi"),
            patch.object(ap, "_run_cmd", return_value=fake_proc),
        ):
            cap = ap.probe_cuda_driver()

        assert cap.driver_detected is True
        assert cap.driver_version == "550.0"
        assert cap.gpus == [
            {"name": "GPU A", "memory_mb": None},
            {"name": "GPU B", "memory_mb": None},
            {"name": "GPU C", "memory_mb": 24564},
        ]

    def test_probe_interpreter_missing_file_returns_unhealthy(self, tmp_path: Path) -> None:
        missing = tmp_path / "no_such_python.exe"
        probe = ap.probe_interpreter(missing)
        assert probe.healthy is False
        assert probe.cuda_available is False
        assert "not found" in (probe.error or "").lower()

    def test_probe_interpreter_sanitizes_non_finite_vram_and_gpu_count(self, tmp_path: Path) -> None:
        fake_py = tmp_path / "python.exe"
        fake_py.write_text("", encoding="utf-8")
        payload = {
            "python_version": "3.12.0",
            "torch_installed": True,
            "runtime_cuda_verified": True,
            "torch_cuda_version": "12.4",
            "torch_hip_version": None,
            "gpu_vram_mb": float("inf"),
            "gpu_count": float("nan"),
            "onnx_providers": ["CPUExecutionProvider"],
        }
        fake_proc = subprocess.CompletedProcess(
            [str(fake_py)],
            0,
            stdout=json.dumps(payload),
            stderr="",
        )
        with patch.object(ap, "_run_cmd", return_value=fake_proc):
            probe = ap.probe_interpreter(fake_py)

        assert probe.healthy is True
        assert probe.gpu_vram_mb is None
        assert probe.gpu_count == 0
        assert probe.runtime_cuda_verified is True
        assert probe.runtime_onnx_verified is False

    def test_probe_interpreter_handles_invalid_json_and_failure(self, tmp_path: Path) -> None:
        fake_py = tmp_path / "python.exe"
        fake_py.write_text("", encoding="utf-8")

        bad_json_proc = subprocess.CompletedProcess([str(fake_py)], 0, stdout="{broken", stderr="")
        with patch.object(ap, "_run_cmd", return_value=bad_json_proc):
            probe_bad = ap.probe_interpreter(fake_py)
        assert probe_bad.healthy is False
        assert "invalid probe json" in (probe_bad.error or "").lower()

        fail_proc = subprocess.CompletedProcess([str(fake_py)], 2, stdout="", stderr="boom")
        with patch.object(ap, "_run_cmd", return_value=fail_proc):
            probe_fail = ap.probe_interpreter(fake_py)
        assert probe_fail.healthy is False
        assert "exited with code 2" in (probe_fail.error or "").lower()
