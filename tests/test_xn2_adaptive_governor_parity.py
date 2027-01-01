"""Parity and hygiene tests for headroom_s0 adaptive_governor (XN-2, #7456)."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GOV_PATH = REPO_ROOT / "fractalpus-native" / "headroom_s0" / "src" / "adaptive_governor.blood"
MAIN_PATH = REPO_ROOT / "fractalpus-native" / "headroom_s0" / "src" / "main.blood"
TESTS_PATH = REPO_ROOT / "fractalpus-native" / "headroom_s0" / "tests" / "headroom_s0_tests.blood"

FORBIDDEN_CAP_RE = re.compile(
    r"\b(HARD_CAP_\w*|MAX_WORKERS|MAX_TABS|clamp_\w*_concurrency)\b"
)


def test_adaptive_governor_exists_and_pure_s0() -> None:
    src = GOV_PATH.read_text(encoding="utf-8")
    assert "namespace headroom_s0" in src
    assert "pub struct GovernorSignalInput" in src
    assert "pub struct GovernorDecisionReceipt" in src
    assert "pub fn evaluate_governor(" in src
    assert "pub fn evaluate_governor_json(" in src
    assert "std.Unsafe" not in src
    assert not FORBIDDEN_CAP_RE.search(src), "Invented concurrency cap detected"


def test_adaptive_governor_wired_into_cli_main() -> None:
    main_src = MAIN_PATH.read_text(encoding="utf-8")
    assert 'cmd == "govern" || cmd == "govern-eval"' in main_src
    assert "evaluate_governor_json(" in main_src


def test_hysteresis_thresholds_separate_enter_and_exit() -> None:
    src = GOV_PATH.read_text(encoding="utf-8")
    assert "ram_used_pct >= 92.0" in src
    assert "ram_used_pct < 86.0" in src
    assert "cpu_used_pct >= 95.0" in src
    assert "cpu_used_pct < 88.0" in src
    assert "ram_used_pct >= 80.0" in src
    assert "ram_used_pct < 72.0" in src
    assert "latency_ms >= 2000.0" in src
    assert "latency_ms < 1200.0" in src


def test_blood_tests_use_pub_fn_no_at_test() -> None:
    tests_src = TESTS_PATH.read_text(encoding="utf-8")
    assert "@test" not in tests_src
    assert "#[test]" not in tests_src
    assert "pub fn test_governor_hysteresis_hold_and_recovery() -> u8" in tests_src
    assert "pub fn test_governor_rate_limit_backoff_and_fail_closed() -> u8" in tests_src
