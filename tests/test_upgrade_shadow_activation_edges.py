"""Behavioral edge-case tests for upgrade shadow eviction and activation receipts."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.upgrade_cells import activation_receipt as ar
from fractalpus.upgrade_cells import shadow_eviction as se

# ---------------------------------------------------------------------------
# shadow_eviction.py edge tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_attempts", [0, -1, True, False, 1.5, "3"])
def test_evict_rejects_invalid_max_attempts(tmp_path: Path, bad_attempts: Any) -> None:
    with pytest.raises(ValueError, match="max_attempts"):
        se.evict_shadow_plugin_dirs_resilient(tmp_path, max_attempts=bad_attempts)


@pytest.mark.parametrize("bad_delay", [-0.1, math.nan, math.inf, -math.inf, True, False, "0.1"])
def test_evict_rejects_invalid_retry_delay_s(tmp_path: Path, bad_delay: Any) -> None:
    with pytest.raises((TypeError, ValueError), match="retry_delay_s"):
        se.evict_shadow_plugin_dirs_resilient(tmp_path, retry_delay_s=bad_delay)


def test_write_json_atomic_rejects_nan_and_inf(tmp_path: Path) -> None:
    target = tmp_path / "queue.json"
    for bad_val in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            se._write_json_atomic(target, {"metric": bad_val})
        assert not target.exists()


@pytest.mark.parametrize("bad_pid", [0, -1, -42, True, False, "123", 12.5, None])
def test_default_kill_pid_rejects_invalid_pids(bad_pid: Any) -> None:
    with pytest.raises(ValueError, match="pid must be a positive int"):
        se._default_kill_pid(bad_pid)


def test_terminate_shadow_dir_processes_ignores_invalid_and_protected_pids(
    tmp_path: Path,
) -> None:
    shadow = tmp_path / ".fractalpus.staging.123"
    shadow.mkdir()
    killed: list[int] = []

    def lister() -> list[dict[str, Any]]:
        return [
            {"pid": 0, "name": "worker.exe", "executable_path": str(shadow / "worker.exe"), "cmdline": ""},
            {"pid": -5, "name": "worker.exe", "executable_path": str(shadow / "worker.exe"), "cmdline": ""},
            {"pid": True, "name": "worker.exe", "executable_path": str(shadow / "worker.exe"), "cmdline": ""},
            {"pid": "999", "name": "worker.exe", "executable_path": str(shadow / "worker.exe"), "cmdline": ""},
            {"pid": 999991, "name": "worker.exe", "executable_path": str(shadow / "worker.exe"), "cmdline": ""},
            {"pid": 999992, "name": "code.exe", "executable_path": str(shadow / "code.exe"), "cmdline": ""},
        ]

    def killer(pid: int) -> bool:
        killed.append(pid)
        return True

    result = se.terminate_shadow_dir_processes(shadow, process_lister=lister, process_killer=killer)
    assert result == [999991]
    assert killed == [999991]


def test_terminate_shadow_dir_processes_refuses_live_fractalpus_dir(tmp_path: Path) -> None:
    live = tmp_path / "fractalpus"
    live.mkdir()
    called = False

    def lister() -> list[dict[str, Any]]:
        nonlocal called
        called = True
        return [{"pid": 999991, "name": "worker.exe", "executable_path": str(live / "a.exe"), "cmdline": ""}]

    result = se.terminate_shadow_dir_processes(live, process_lister=lister, process_killer=lambda _p: True)
    assert result == []
    assert not called


# ---------------------------------------------------------------------------
# activation_receipt.py edge tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -10.0, True, False, "abc"])
def test_normalize_stage_timings_sanitizes_non_finite_and_invalid_values(bad_value: Any) -> None:
    out = ar.normalize_stage_timings(
        {
            "download_ms": bad_value,
            "wheel_install_ms": 12.345,
            "plugin_sync_ms": 0,
            "canary_ms": 1.0,
        }
    )
    assert out["download_ms"] == 0.0
    assert out["wheel_install_ms"] == 12.35
    assert out["canary_ms"] == 1.0
    assert out["total_ms"] == 13.35
    assert all(math.isfinite(v) for v in out.values())


def test_normalize_stage_timings_sanitizes_infinite_total_ms() -> None:
    out = ar.normalize_stage_timings({"download_ms": 5.0, "total_ms": math.inf})
    assert out["total_ms"] == 0.0
    assert math.isfinite(out["total_ms"])


@pytest.mark.parametrize("bad_pid", [0, -1, True, False, "123", 1.5])
def test_build_activation_receipt_rejects_invalid_recycled_pids(bad_pid: Any) -> None:
    with pytest.raises(ValueError, match="recycled_mcp_pids"):
        ar.build_activation_receipt(
            activated_version="1.2.3",
            activated_commit_sha="deadbeef",
            python_site_packages={},
            plugin_json_version="1.2.3",
            native_binary_sha256="abcd",
            recycled_mcp_pids=[bad_pid],
        )


@pytest.mark.parametrize("bad_pid", [0, -7, True, False, "42", 3.14])
def test_build_activation_receipt_rejects_invalid_serving_pid(bad_pid: Any) -> None:
    with pytest.raises(ValueError, match="serving_pid"):
        ar.build_activation_receipt(
            activated_version="1.2.3",
            activated_commit_sha="deadbeef",
            python_site_packages={},
            plugin_json_version="1.2.3",
            native_binary_sha256="abcd",
            recycled_mcp_pids=[],
            serving_pid=bad_pid,
        )


@pytest.mark.parametrize("bad_timeout", [0, -1.0, math.nan, math.inf, -math.inf, True, False, "5"])
def test_probe_python_site_packages_version_rejects_invalid_timeout(bad_timeout: Any) -> None:
    res = ar.probe_python_site_packages_version("python", timeout=bad_timeout)
    assert res["ok"] is False
    assert res["error"]


def test_write_activation_receipts_rejects_nan_and_inf(tmp_path: Path) -> None:
    for bad_val in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            ar.write_activation_receipts(
                {"schema_version": "1.0", "bad_metric": bad_val},
                repo_root=tmp_path,
            )


def test_read_activation_receipt_rejects_non_finite_json_and_blank_schema_version(
    tmp_path: Path,
) -> None:
    receipt_path = tmp_path / ar.REPO_RECEIPT_REL_PATH
    receipt_path.parent.mkdir(parents=True, exist_ok=True)

    receipt_path.write_text('{"schema_version": "1.0", "download_ms": NaN}', encoding="utf-8")
    assert ar.read_activation_receipt(repo_root=tmp_path) is None

    receipt_path.write_text('{"schema_version": "1.0", "download_ms": Infinity}', encoding="utf-8")
    assert ar.read_activation_receipt(repo_root=tmp_path) is None

    receipt_path.write_text('{"schema_version": "   ", "activated_version": "1.0.0"}', encoding="utf-8")
    assert ar.read_activation_receipt(repo_root=tmp_path) is None

    receipt_path.write_text(
        json.dumps({"schema_version": "1.0", "activated_version": "1.0.0", "activated_utc": "2026-01-01T00:00:00Z"}),
        encoding="utf-8",
    )
    loaded = ar.read_activation_receipt(repo_root=tmp_path)
    assert loaded is not None
    assert loaded["schema_version"] == "1.0"
