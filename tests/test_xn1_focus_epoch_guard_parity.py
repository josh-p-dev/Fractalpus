"""Parity and wiring tests for XN-1 per-seat foreground focus-epoch guard (#7455)."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "focus_guard_s0"
EPOCH_GUARD_BLOOD = CRATE_DIR / "src" / "focus_epoch_guard.blood"
MAIN_BLOOD = CRATE_DIR / "src" / "main.blood"
TESTS_BLOOD = CRATE_DIR / "tests" / "focus_guard_s0_tests.blood"


def test_focus_epoch_guard_source_invariants() -> None:
    src = EPOCH_GUARD_BLOOD.read_text(encoding="utf-8")
    assert "namespace focus_guard_s0" in src
    assert "pub struct FocusEpochInput" in src
    assert "pub struct FocusEpochVerdict" in src
    assert "pub fn evaluate_focus_epoch" in src
    assert "pub fn fail_safe_epoch_json" in src
    # Required decision & reason codes
    for token in (
        "INVALID_TIMESTAMP",
        "INVALID_EPOCH",
        "STALE_FOCUS_EPOCH",
        "EPOCH_REGRESSION",
        "FUTURE_HUMAN_INPUT",
        "RECENT_HUMAN_INPUT",
        "LEASE_EXPIRED",
        "LEASE_OWNER_MISMATCH",
        "DESKTOP_ISOLATION_MISMATCH",
        "FOCUS_ON_HUMAN_DESKTOP",
        "yield_human",
        "block_stale_epoch",
        "block_epoch_regression",
        "block_focus_steal",
    ):
        assert token in src, f"missing token {token!r} in focus_epoch_guard.blood"
    # Canon Law 1 / S0 hygiene
    assert "std.Unsafe" not in src
    assert "HARD_CAP" not in src
    assert "MAX_WORKERS" not in src
    assert "MAX_TABS" not in src


def test_focus_epoch_guard_wired_in_main_cli() -> None:
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")
    assert "epoch-eval" in main_src
    assert '"focus_epoch_eval"' in main_src
    assert "FocusEpochInput" in main_src
    assert "evaluate_focus_epoch" in main_src
    assert "fail_safe_epoch_json" in main_src


def test_focus_epoch_guard_blood_tests_present() -> None:
    tests_src = TESTS_BLOOD.read_text(encoding="utf-8")
    assert "@test" not in tests_src
    assert "#[test]" not in tests_src
    for fn_name in (
        "pub fn test_epoch_clear_allow_advances()",
        "pub fn test_epoch_stale_and_regression_block()",
        "pub fn test_epoch_human_yield_cooldown_and_future_input()",
        "pub fn test_epoch_lease_and_desktop_isolation()",
        "pub fn test_epoch_fail_closed_invalid_inputs_and_json()",
    ):
        assert fn_name in tests_src, f"missing test {fn_name!r}"
