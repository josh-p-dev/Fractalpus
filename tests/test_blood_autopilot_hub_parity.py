"""Behavioral parity and fail-closed tests for the native Blood Autopilot Hub bridge."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.autopilot.native_hub_bridge import (
    FALLBACK_BACKEND,
    NATIVE_BACKEND,
    SCHEMA_VERSION,
    collect_machine_telemetry,
    evaluate_pressure_leases,
    resolve_autopilot_hub_bin,
    run_hub_tick,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_card(path: Path, payload: dict[str, Any] | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_text(json.dumps(payload), encoding="utf-8")


def _build_three_repos(tmp_path: Path, now_epoch: int) -> list[dict[str, Any]]:
    # Repo A: healthy with active, waiting/protected, nudged, rescued, and corrupt cards.
    repo_a = tmp_path / "repo_a"
    shifts_a = repo_a / ".ops" / "shifts"
    _write_card(
        shifts_a / "s_active.json",
        {"status": "active", "last_heartbeat_epoch_sec": now_epoch - 10},
    )
    _write_card(
        shifts_a / "s_waiting.json",
        {"status": "waiting_for_children", "last_heartbeat_epoch_sec": now_epoch - 500},
    )
    _write_card(
        shifts_a / "s_nudge.json",
        {"status": "active", "last_heartbeat_epoch_sec": now_epoch - 150},
    )
    _write_card(
        shifts_a / "s_rescue.json",
        {"status": "active", "last_heartbeat_epoch_sec": now_epoch - 300},
    )
    _write_card(shifts_a / "s_corrupt.json", "{not valid json")

    # Repo B: healthy empty repo.
    repo_b = tmp_path / "repo_b"
    (repo_b / ".ops" / "shifts").mkdir(parents=True, exist_ok=True)

    # Repo C: missing/faulted repo.
    repo_c = tmp_path / "repo_c_missing"

    return [
        {
            "repo_id": "repo_a",
            "repo_path": str(repo_a),
            "shifts_dir": str(shifts_a),
            "requested_leases": 2,
            "estimated_ram_per_lease_mb": 256,
            "priority": 10,
        },
        {
            "repo_id": "repo_b",
            "repo_path": str(repo_b),
            "shifts_dir": str(repo_b / ".ops" / "shifts"),
            "requested_leases": 1,
            "estimated_ram_per_lease_mb": 256,
            "priority": 5,
        },
        {
            "repo_id": "repo_c",
            "repo_path": str(repo_c),
            "shifts_dir": str(repo_c / ".ops" / "shifts"),
            "requested_leases": 1,
            "estimated_ram_per_lease_mb": 256,
            "priority": 1,
        },
    ]


def test_collect_machine_telemetry_shape() -> None:
    tel = collect_machine_telemetry(ram_reserve_floor_mb=1024, max_cpu_load_pct=80)
    required_fields = {
        "total_ram_mb",
        "available_ram_mb",
        "cpu_load_pct",
        "ram_reserve_floor_mb",
        "max_cpu_load_pct",
    }
    assert required_fields.issubset(tel)
    assert tel["ram_reserve_floor_mb"] == 1024
    assert tel["max_cpu_load_pct"] == 80
    assert 0 <= tel["cpu_load_pct"] <= 100
    assert tel["total_ram_mb"] >= 0
    assert tel["available_ram_mb"] >= 0


def test_resolve_autopilot_hub_bin_explicit_missing_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.exe"
    assert resolve_autopilot_hub_bin(native_bin=missing) is None


def test_pressure_leases_fallback_unbounded_and_gating() -> None:
    # Ample headroom: 250 leases admitted with zero hardcoded slot caps.
    ample_tel = {
        "total_ram_mb": 131072,
        "available_ram_mb": 100000,
        "cpu_load_pct": 10,
        "ram_reserve_floor_mb": 2048,
        "max_cpu_load_pct": 85,
    }
    requests = [
        {"repo_id": "r1", "requested_leases": 100, "estimated_ram_per_lease_mb": 200, "priority": 1},
        {"repo_id": "r2", "requested_leases": 150, "estimated_ram_per_lease_mb": 200, "priority": 1},
    ]
    res = evaluate_pressure_leases(requests, telemetry=ample_tel, disable_native=True)
    assert res["ok"] is True
    assert res["schema_version"] == SCHEMA_VERSION
    assert res["backend"] == FALLBACK_BACKEND
    assert res["used_native"] is False
    assert res["total_requested_leases"] == 250
    assert res["total_admitted_leases"] == 250
    assert res["total_deferred_leases"] == 0

    # Constrained RAM: reserve floor 2048, available 3048 -> 1000 MB usable -> 3 leases of 300 MB.
    tight_tel = {
        "total_ram_mb": 8192,
        "available_ram_mb": 3048,
        "cpu_load_pct": 20,
        "ram_reserve_floor_mb": 2048,
        "max_cpu_load_pct": 85,
    }
    tight_req = [
        {"repo_id": "r1", "requested_leases": 2, "estimated_ram_per_lease_mb": 300, "priority": 1},
        {"repo_id": "r2", "requested_leases": 3, "estimated_ram_per_lease_mb": 300, "priority": 1},
    ]
    tight = evaluate_pressure_leases(tight_req, telemetry=tight_tel, disable_native=True)
    assert tight["total_admitted_leases"] == 3
    assert tight["total_deferred_leases"] == 2
    assert tight["decisions"][0]["lease_reason"] == "admitted"
    assert tight["decisions"][1]["lease_reason"] == "partial_ram_pressure"
    assert tight["remaining_usable_ram_mb"] == 100

    # High CPU: defer all leases.
    cpu_tel = {
        "total_ram_mb": 65536,
        "available_ram_mb": 60000,
        "cpu_load_pct": 85,
        "ram_reserve_floor_mb": 2048,
        "max_cpu_load_pct": 85,
    }
    cpu_res = evaluate_pressure_leases(requests, telemetry=cpu_tel, disable_native=True)
    assert cpu_res["total_admitted_leases"] == 0
    assert cpu_res["total_deferred_leases"] == 250
    assert all(d["lease_reason"] == "cpu_pressure" for d in cpu_res["decisions"])


def test_hub_tick_fail_closed_fallback_reasons(tmp_path: Path) -> None:
    now_epoch = 1_700_000_000
    repos = _build_three_repos(tmp_path, now_epoch)
    tel = {
        "total_ram_mb": 32768,
        "available_ram_mb": 16384,
        "cpu_load_pct": 15,
        "ram_reserve_floor_mb": 2048,
        "max_cpu_load_pct": 85,
    }

    disabled = run_hub_tick(repos, telemetry=tel, now_epoch_sec=now_epoch, disable_native=True)
    assert disabled["used_native"] is False
    assert disabled["backend"] == FALLBACK_BACKEND
    assert disabled["fallback_reason"] == "disable_native"
    assert disabled["total_repos"] == 3
    assert disabled["healthy_repos"] == 2
    assert disabled["faulted_repos"] == 1
    assert disabled["repos"][0]["scanned_cards"] == 5
    assert disabled["repos"][0]["active_shifts"] == 3
    assert disabled["repos"][0]["protected_shifts"] == 1
    assert disabled["repos"][0]["nudged_count"] == 1
    assert disabled["repos"][0]["rescue_count"] == 1
    assert disabled["repos"][0]["corrupt_cards"] == 1
    assert disabled["repos"][2]["status"] == "error"
    assert disabled["repos"][2]["lease_reason"] == "repo_faulted"
    assert disabled["repos"][2]["admitted_leases"] == 0
    assert disabled["repos"][2]["deferred_leases"] == 1

    missing = run_hub_tick(
        repos,
        telemetry=tel,
        now_epoch_sec=now_epoch,
        native_bin=tmp_path / "missing_hub_bin",
    )
    assert missing["used_native"] is False
    assert missing["fallback_reason"] == "binary_not_found"

    # Corrupt non-JSON binary wrapper.
    corrupt_bin = tmp_path / ("corrupt_hub.cmd" if sys.platform == "win32" else "corrupt_hub.sh")
    if sys.platform == "win32":
        corrupt_bin.write_text("@echo not-json\r\n", encoding="utf-8")
    else:
        corrupt_bin.write_text("#!/bin/sh\necho not-json\n", encoding="utf-8")
        corrupt_bin.chmod(0o755)

    corrupt = run_hub_tick(repos, telemetry=tel, now_epoch_sec=now_epoch, native_bin=corrupt_bin)
    assert corrupt["used_native"] is False
    assert corrupt["backend"] == FALLBACK_BACKEND
    assert corrupt["fallback_reason"] == "malformed_json"


def test_native_blood_hub_tick_and_lease_parity(tmp_path: Path) -> None:
    hub_bin = resolve_autopilot_hub_bin(repo_root=REPO_ROOT)
    if hub_bin is None:
        pytest.skip("native autopilot_hub release binary not yet built")

    now_epoch = 1_700_000_000
    repos = _build_three_repos(tmp_path, now_epoch)
    tel = {
        "total_ram_mb": 131072,
        "available_ram_mb": 100000,
        "cpu_load_pct": 12,
        "ram_reserve_floor_mb": 2048,
        "max_cpu_load_pct": 85,
    }

    native_res = run_hub_tick(
        repos,
        telemetry=tel,
        now_epoch_sec=now_epoch,
        native_bin=hub_bin,
    )
    py_res = run_hub_tick(
        repos,
        telemetry=tel,
        now_epoch_sec=now_epoch,
        disable_native=True,
    )

    assert native_res["used_native"] is True
    assert native_res["backend"] == NATIVE_BACKEND
    assert native_res["fallback_reason"] is None
    assert native_res["native_elapsed_ms"] < 5
    assert native_res["process_rss_mb"] is None or native_res["process_rss_mb"] > 0

    for key in (
        "total_repos",
        "healthy_repos",
        "faulted_repos",
        "total_requested_leases",
        "total_admitted_leases",
        "total_deferred_leases",
        "remaining_usable_ram_mb",
        "repos",
    ):
        assert native_res[key] == py_res[key]

    # Unbounded lease parity: 250 leases admitted with ample headroom.
    requests = [
        {"repo_id": "r1", "requested_leases": 100, "estimated_ram_per_lease_mb": 200, "priority": 1},
        {"repo_id": "r2", "requested_leases": 150, "estimated_ram_per_lease_mb": 200, "priority": 1},
    ]
    native_leases = evaluate_pressure_leases(requests, telemetry=tel, native_bin=hub_bin)
    py_leases = evaluate_pressure_leases(requests, telemetry=tel, disable_native=True)
    assert native_leases["used_native"] is True
    assert native_leases["total_admitted_leases"] == 250
    assert native_leases["decisions"] == py_leases["decisions"]
