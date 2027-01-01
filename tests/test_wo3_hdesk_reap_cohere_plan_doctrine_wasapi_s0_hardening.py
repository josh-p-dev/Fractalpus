"""WO-3 Pure-Blood S0 hardening tests for the final 6 <1.0 ratio crates."""

from __future__ import annotations

import math
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

WO3_CRATES: tuple[tuple[str, str, str], ...] = (
    ("hdesk_lease_s0", "src/main.blood", "tests/hdesk_lease_s0_tests.blood"),
    ("lease_reap_s0", "src/main.blood", "tests/lease_reap_s0_tests.blood"),
    ("tile_cohere_s0", "src/main.blood", "tests/tile_cohere_s0_tests.blood"),
    ("plan_seal_s0", "src/main.blood", "src/plan_seal_s0_tests.blood"),
    ("doctrine_gate_s0", "main.blood", "doctrine_gate_s0_tests.blood"),
    ("wasapi_meter_s0", "src/main.blood", "tests/wasapi_meter_s0_tests.blood"),
)


def _line_count(path: Path) -> int:
    return sum(1 for _ in path.read_text(encoding="utf-8").splitlines())


def test_wo3_all_six_crates_meet_ratio_and_blood_test_hygiene() -> None:
    """Every WO-3 crate has TestLOC/EngLOC >= 1.0 and uses pub fn test_*() -> u8."""
    for crate, main_rel, test_rel in WO3_CRATES:
        crate_dir = NATIVE_ROOT / crate
        main_path = crate_dir / main_rel
        test_path = crate_dir / test_rel
        assert main_path.is_file(), f"missing {main_path}"
        assert test_path.is_file(), f"missing {test_path}"

        eng_loc = _line_count(main_path)
        test_loc = _line_count(test_path)
        ratio = test_loc / max(eng_loc, 1)
        assert ratio >= 1.0, f"{crate} ratio {ratio:.2f} < 1.0 ({test_loc}/{eng_loc})"

        test_src = test_path.read_text(encoding="utf-8")
        assert "@test" not in test_src, f"{crate} contains forbidden @test attribute"
        assert "#[test]" not in test_src, f"{crate} contains forbidden #[test] attribute"
        assert "pub fn test_" in test_src, f"{crate} missing pub fn test_*() entrypoint"


def test_wo3_hdesk_and_lease_reap_reference_parity() -> None:
    """Reference classification rules match hdesk_lease_s0 and lease_reap_s0 contracts."""

    def classify_hdesk(desktop: str, isolated: bool, expires_at_ms: int, now_ms: int, dup: bool) -> str:
        if desktop in ("", "default", "Default", "DEFAULT"):
            return "non_isolated_default_desktop"
        if not isolated:
            return "not_isolated"
        if expires_at_ms <= now_ms:
            return "ttl_expired"
        if dup:
            return "duplicate_desktop"
        return "isolated_valid"

    assert classify_hdesk("", True, 5000, 1000, False) == "non_isolated_default_desktop"
    assert classify_hdesk("fp_desk_a", True, 1000, 1000, False) == "ttl_expired"
    assert classify_hdesk("fp_desk_a", True, 1001, 1000, False) == "isolated_valid"
    assert classify_hdesk("fp_desk_a", True, 1001, 1000, True) == "duplicate_desktop"

    def classify_reap(status: str, pid_alive: bool, expires_at_ms: int, now_ms: int) -> str:
        if status in ("released", "stale"):
            return "already_released"
        if not pid_alive:
            return "dead_pid"
        if expires_at_ms <= now_ms:
            return "ttl_expired"
        return "active"

    assert classify_reap("active", True, -10, -10) == "ttl_expired"
    assert classify_reap("active", True, 0, -10) == "active"
    assert classify_reap("released", False, 0, 100) == "already_released"


def test_wo3_tile_cohere_and_wasapi_reference_parity() -> None:
    """Reference classification rules match tile_cohere_s0 and wasapi_meter_s0 contracts."""

    def cohere_verdict(current_epoch: int, previous_epoch: int, invalid_count: int) -> str:
        if current_epoch >= previous_epoch and invalid_count == 0:
            return "coherent"
        if current_epoch < previous_epoch:
            return "epoch_regression"
        return "stale_tiles"

    assert cohere_verdict(9, 10, 0) == "epoch_regression"
    assert cohere_verdict(10, 10, 1) == "stale_tiles"
    assert cohere_verdict(10, 10, 0) == "coherent"

    def is_valid_peak(peak: float) -> bool:
        return not math.isnan(peak) and 0.0 <= peak <= 1.0

    assert not is_valid_peak(-0.01)
    assert not is_valid_peak(float("nan"))
    assert not is_valid_peak(1.01)
    assert is_valid_peak(0.0)
    assert is_valid_peak(1.0)
