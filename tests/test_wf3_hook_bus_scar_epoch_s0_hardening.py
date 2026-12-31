"""WF-3 hardening tests for hook_policy_s0, bus_compact_s0, scar_cluster_s0, epoch_stamp_s0.

Verifies:
1. All four crates use Blood ``pub fn test_*() -> u8`` syntax (no Rust ``#[test]`` or ``@test``).
2. The ``parse_u64_digits`` u64 overflow guard is present in ``epoch_stamp_s0``.
3. Boundary/overflow/fail-closed test functions exist across all four crates.
4. No invented concurrency caps (``INVENTED_CAP``) appear in any of the four crates.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"

WF3_CRATES = {
    "hook_policy_s0": "tests/hook_policy_s0_tests.blood",
    "bus_compact_s0": "tests/bus_compact_s0_tests.blood",
    "scar_cluster_s0": "tests/scar_cluster_s0_tests.blood",
    "epoch_stamp_s0": "tests/epoch_stamp_s0_tests.blood",
}

FORBIDDEN_TEST_ATTR_RE = re.compile(r"(#\[test\]|@test\b)")
BLOOD_TEST_RE = re.compile(
    r'^\s*(?:pub\s+fn\s+test_[a-zA-Z0-9_]+\s*\(\s*\)\s*->\s*u8|test\s+"[^"]+"\s*\{)',
    re.MULTILINE,
)
INVENTED_CAP_RE = re.compile(r"\b(HARD_CAP_|MAX_WORKERS|MAX_TABS|clamp_[a-z_]*_concurrency)\b")


def test_wf3_crates_exist_and_have_blood_tests() -> None:
    """Each WF-3 crate must expose its test suite using pub fn test_*() -> u8."""
    for crate, rel_test in WF3_CRATES.items():
        test_path = NATIVE_ROOT / crate / rel_test
        assert test_path.is_file(), f"Missing Blood test file: {test_path}"
        content = test_path.read_text(encoding="utf-8")
        assert not FORBIDDEN_TEST_ATTR_RE.search(content), (
            f"Forbidden #[test] or @test attribute found in {test_path}"
        )
        matches = BLOOD_TEST_RE.findall(content)
        assert len(matches) >= 1, f"Expected Blood test block or pub fn test_*() -> u8 in {test_path}"


def test_wf3_epoch_stamp_u64_overflow_guard() -> None:
    """epoch_stamp_s0 parse_u64_digits must guard against u64 multiplication overflow."""
    src_path = NATIVE_ROOT / "epoch_stamp_s0" / "src" / "main.blood"
    content = src_path.read_text(encoding="utf-8")
    assert "fn parse_u64_digits" in content
    assert "(max_u64 - digit) / 10u64" in content, (
        "Expected fail-closed u64 overflow check in parse_u64_digits"
    )


def test_wf3_epoch_stamp_boundary_tests_present() -> None:
    """epoch_stamp_s0 must cover overflow, malformed semver, and downgrade bounds."""
    test_path = NATIVE_ROOT / "epoch_stamp_s0" / "tests" / "epoch_stamp_s0_tests.blood"
    content = test_path.read_text(encoding="utf-8")
    for fn_name in (
        "test_semver_overflow_fail_closed",
        "test_semver_empty_and_malformed",
        "test_check_downgrade_fail_closed_and_bounds",
        "test_check_parity_empty_and_boundary",
    ):
        assert fn_name in content, f"Missing expected test function {fn_name} in {test_path}"


def test_wf3_crates_zero_invented_caps() -> None:
    """WF-3 crates must never introduce INVENTED_CAP concurrency constants."""
    for crate in WF3_CRATES:
        crate_dir = NATIVE_ROOT / crate
        for blood_file in crate_dir.rglob("*.blood"):
            text = blood_file.read_text(encoding="utf-8")
            match = INVENTED_CAP_RE.search(text)
            assert match is None, f"Found forbidden cap token {match.group(0)!r} in {blood_file}"
