"""Parity and contract tests for pure-Blood lease_broker_s0/src/preemption_guard.blood (XR-1, #7476)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "lease_broker_s0"
PREEMPT_BLOOD = PKG_DIR / "src" / "preemption_guard.blood"
MAIN_BLOOD = PKG_DIR / "src" / "main.blood"
TESTS_BLOOD = PKG_DIR / "tests" / "lease_broker_s0_tests.blood"

_INVENTED_CAP_RE = re.compile(r"\b(HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_SEATS|MAX_TABS)\b")


def test_preemption_guard_exists_and_wired_in_main() -> None:
    assert PREEMPT_BLOOD.is_file(), f"Missing {PREEMPT_BLOOD}"
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"
    guard_src = PREEMPT_BLOOD.read_text(encoding="utf-8")
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")

    assert "namespace lease_broker_s0" in guard_src
    assert "@derive(std.Json)" in guard_src
    assert "pub fn check_preemption(" in guard_src
    assert "preemption_guard" in main_src
    assert "preempt_check" in main_src
    assert "check_preemption(" in main_src


def test_preemption_guard_no_invented_caps_or_rust_test_attrs() -> None:
    for path in (PREEMPT_BLOOD, MAIN_BLOOD, TESTS_BLOOD):
        src = path.read_text(encoding="utf-8")
        assert _INVENTED_CAP_RE.search(src) is None, f"Invented cap found in {path}"
        assert "#[test]" not in src, f"Rust #[test] attribute found in {path}"
        assert "pub mod " not in src, f"Rust pub mod found in {path}"


def test_preemption_guard_blood_unit_tests_present() -> None:
    tests_src = TESTS_BLOOD.read_text(encoding="utf-8")
    expected_tests = [
        "pub fn test_xr1_preemption_reaps_expired_and_grants_monotonic_token() -> u8",
        "pub fn test_xr1_preemption_blocks_equal_priority_and_non_preemptable() -> u8",
        "pub fn test_xr1_preemption_grants_strictly_higher_priority() -> u8",
        "pub fn test_xr1_preemption_rejects_negative_ttl() -> u8",
    ]
    for sig in expected_tests:
        assert sig in tests_src, f"Missing Blood test: {sig}"


def test_preemption_guard_handles_expiry_preemption_and_errors() -> None:
    src = PREEMPT_BLOOD.read_text(encoding="utf-8")
    for token in (
        "GRANTED_AFTER_EXPIRY_REAP",
        "GRANTED_BY_PREEMPTION",
        "GRANTED_AFTER_REAP_AND_PREEMPT",
        "BLOCKED_CONFLICT",
        "NEGATIVE_TTL_MS",
        "NEGATIVE_ACQUIRED_AT_MS",
        "NEGATIVE_NOW_MS",
        "fencing_token",
        "reaped_holders",
        "preempted_holders",
        "blocking_holders",
    ):
        assert token in src, f"Missing expected contract token: {token}"
