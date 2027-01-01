"""Tests for GV-3 #9212 multi-host enrolled fleet canary convergence verifier."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.upgrade_cells.enrolled_fleet_canary import (
    EXPECTED_COMPACT_THRESHOLD,
    EXPECTED_WARN_THRESHOLD,
    verify_multi_host_convergence,
)
from fractalpus.upgrade_cells.multi_host_canary_convergence_verifier import (
    SUPPORTED_OS_PLATFORMS,
    HostCanarySpec,
    normalize_os_platform,
    verify_convergence_receipt,
    verify_drift_heal_convergence,
    verify_multi_host_canary_convergence,
)

_ETA_FORBIDDEN_TOKENS = ("eta", "eta_seconds", "estimated_time", "remaining_seconds", "countdown")


def _write_clean_repo(repo_dir: Path, target_version: str) -> Path:
    ops = repo_dir / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "fractalpus.json").write_text(
        json.dumps(
            {
                "warn_threshold": EXPECTED_WARN_THRESHOLD,
                "compact_threshold": EXPECTED_COMPACT_THRESHOLD,
            }
        ),
        encoding="utf-8",
    )
    (ops / "fractalpus.lock.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "fractalpus_version": target_version,
            }
        ),
        encoding="utf-8",
    )
    return repo_dir


def _assert_no_eta_keys(obj: object) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert str(key).lower() not in _ETA_FORBIDDEN_TOKENS
            _assert_no_eta_keys(value)
    elif isinstance(obj, list):
        for item in obj:
            _assert_no_eta_keys(item)


def test_clean_3os_convergence_allows_promotion(tmp_path: Path) -> None:
    target = "5.21.50"
    specs = [
        HostCanarySpec(
            host_id=f"host-{os_name}",
            os_platform=os_name,
            repos=(str(_write_clean_repo(tmp_path / os_name, target)),),
        )
        for os_name in SUPPORTED_OS_PLATFORMS
    ]

    receipt = verify_multi_host_canary_convergence(specs, target, checked_at="2027-01-01T00:00:00+00:00")

    assert receipt["ok"] is True
    assert receipt["promotion_allowed"] is True
    assert receipt["rollout_halted"] is False
    assert receipt["halted_reason"] is None
    assert receipt["drifted_hosts"] == []
    assert receipt["failing_os_platforms"] == []
    assert receipt["present_os"] == sorted(SUPPORTED_OS_PLATFORMS)
    assert verify_convergence_receipt(receipt) is True
    _assert_no_eta_keys(receipt)


@pytest.mark.parametrize("failing_os", SUPPORTED_OS_PLATFORMS)
def test_single_os_failure_halts_entire_fleet_rollout(tmp_path: Path, failing_os: str) -> None:
    target = "5.21.50"
    specs: list[HostCanarySpec] = []
    for os_name in SUPPORTED_OS_PLATFORMS:
        repo = _write_clean_repo(tmp_path / os_name, target if os_name != failing_os else "5.20.0")
        specs.append(
            HostCanarySpec(
                host_id=f"host-{os_name}",
                os_platform=os_name,
                repos=(str(repo),),
            )
        )

    receipt = verify_multi_host_canary_convergence(specs, target, checked_at="2027-01-01T00:00:00+00:00")

    assert receipt["ok"] is False
    assert receipt["promotion_allowed"] is False
    assert receipt["rollout_halted"] is True
    assert failing_os in receipt["failing_os_platforms"]
    assert f"host-{failing_os}" in receipt["drifted_hosts"]
    assert receipt["halted_reason"] is not None
    assert failing_os in receipt["halted_reason"]
    assert verify_convergence_receipt(receipt) is True
    _assert_no_eta_keys(receipt)


def test_missing_required_os_halts_rollout(tmp_path: Path) -> None:
    target = "5.21.50"
    specs = [
        HostCanarySpec(
            host_id="host-win",
            os_platform="windows",
            repos=(str(_write_clean_repo(tmp_path / "win", target)),),
        ),
        HostCanarySpec(
            host_id="host-mac",
            os_platform="macos",
            repos=(str(_write_clean_repo(tmp_path / "mac", target)),),
        ),
    ]

    receipt = verify_multi_host_canary_convergence(specs, target, checked_at="2027-01-01T00:00:00+00:00")

    assert receipt["ok"] is False
    assert receipt["promotion_allowed"] is False
    assert receipt["rollout_halted"] is True
    assert receipt["missing_required_os"] == ["linux"]
    assert "linux" in receipt["failing_os_platforms"]
    assert any(step["finding_code"] == "missing_required_os" for step in receipt["drift_heal_plan"])
    assert verify_convergence_receipt(receipt) is True


def test_drift_heal_plan_and_post_heal_verification(tmp_path: Path) -> None:
    target = "5.21.50"
    win_repo = _write_clean_repo(tmp_path / "win", "5.20.0")
    (win_repo / ".ops" / "fractalpus.json").write_text(
        json.dumps({"warn_threshold": 0.60, "compact_threshold": 0.90}),
        encoding="utf-8",
    )
    shadow_bin = win_repo / "bin" / "fractalpus.cmd"
    shadow_bin.parent.mkdir(parents=True, exist_ok=True)
    shadow_bin.write_text("@echo off\n", encoding="utf-8")

    mac_repo = _write_clean_repo(tmp_path / "mac", target)
    linux_repo = _write_clean_repo(tmp_path / "linux", target)

    specs = [
        HostCanarySpec(host_id="host-win", os_platform="win32", repos=(str(win_repo),)),
        HostCanarySpec(host_id="host-mac", os_platform="darwin", repos=(str(mac_repo),)),
        HostCanarySpec(host_id="host-linux", os_platform="linux", repos=(str(linux_repo),)),
    ]

    pre = verify_multi_host_canary_convergence(specs, target, checked_at="2027-01-01T00:00:00+00:00")
    actions = {step["action"] for step in pre["drift_heal_plan"]}
    assert "sync_lockfile_version" in actions
    assert "restore_context_thresholds" in actions
    assert "remove_shadow_binary" in actions

    # Heal the drifted host on disk
    _write_clean_repo(win_repo, target)
    shadow_bin.unlink()

    post = verify_multi_host_canary_convergence(specs, target, checked_at="2027-01-01T00:05:00+00:00")
    heal_receipt = verify_drift_heal_convergence(
        pre, post, checked_at="2027-01-01T00:05:01+00:00"
    )

    assert heal_receipt["ok"] is True
    assert heal_receipt["healed"] is True
    assert heal_receipt["healed_hosts"] == ["host-win"]
    assert heal_receipt["still_drifted_hosts"] == []
    assert heal_receipt["promotion_allowed"] is True
    assert heal_receipt["rollout_halted"] is False
    assert verify_convergence_receipt(heal_receipt) is True
    _assert_no_eta_keys(heal_receipt)


def test_receipt_tamper_detection_and_os_normalization(tmp_path: Path) -> None:
    target = "5.21.50"
    specs = [
        HostCanarySpec(
            host_id=f"host-{os_name}",
            os_platform=os_name,
            repos=(str(_write_clean_repo(tmp_path / os_name, target)),),
        )
        for os_name in SUPPORTED_OS_PLATFORMS
    ]
    receipt = verify_multi_host_canary_convergence(specs, target, checked_at="2027-01-01T00:00:00+00:00")
    tampered = dict(receipt)
    tampered["promotion_allowed"] = False
    assert verify_convergence_receipt(tampered) is False

    assert normalize_os_platform("Windows") == "win32"
    assert normalize_os_platform("macOS") == "darwin"
    assert normalize_os_platform("linux") == "linux"
    with pytest.raises(ValueError, match="Unsupported os_platform"):
        normalize_os_platform("solaris")


def test_enrolled_fleet_canary_delegates_multi_host_convergence(tmp_path: Path) -> None:
    target = "5.21.50"
    specs = [
        HostCanarySpec(
            host_id=f"host-{os_name}",
            os_platform=os_name,
            repos=(str(_write_clean_repo(tmp_path / os_name, target)),),
        )
        for os_name in SUPPORTED_OS_PLATFORMS
    ]
    receipt = verify_multi_host_convergence(specs, target, checked_at="2027-01-01T00:00:00+00:00")
    assert receipt["ok"] is True
    assert receipt["promotion_allowed"] is True
    assert receipt["rollout_halted"] is False
    assert verify_convergence_receipt(receipt) is True
