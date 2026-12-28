"""Paired differential parity & latency gate tests for ``fractalpus-native/intel`` (#3346)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.blood_podcast_intel_parity_bench import (  # noqa: E402
    VERDICT_BLOOD_FASTER,
    VERDICT_PARITY_FAILED,
    VERDICT_PYTHON_FASTER,
    check_intel_redact_parity,
    check_intel_route_parity,
    discover_native_binary,
    run_benchmark,
)


def _require_native_binary() -> str:
    binary = discover_native_binary()
    if not binary:
        pytest.skip("fractalpus-native binary not installed in this environment")
    return binary


def test_intel_route_deterministic_outcomes_and_micro_usd() -> None:
    binary = _require_native_binary()
    report = check_intel_route_parity(binary)
    assert report["ok"] is True, report["cases"]


def test_intel_redact_secret_and_path_scrubbing_parity() -> None:
    binary = _require_native_binary()
    report = check_intel_redact_parity(binary)
    # Zero secret or path leakage on all core cases, and Blood extends scrubbing
    # with ISO-8601 <TIMESTAMP> and jev_* tokens.
    assert report["blood_extended_scrubbing"]["ok"] is True
    for case in report["cases"]:
        leaks = [m for m in case["mismatches"] if "leaked=" in m or "native_failed" in m]
        assert not leaks, f"{case['case']}: {leaks}"
        if case["case"] != "env_multiline_secret":
            assert case["ok"] is True, case


def test_intel_redact_env_whitespace_parity_or_honest_flag() -> None:
    binary = _require_native_binary()
    report = check_intel_redact_parity(binary)
    env_case = next(c for c in report["cases"] if c["case"] == "env_multiline_secret")
    # If the installed binary predates the source fix in redact_and_cost.blood,
    # the harness must honestly fail closed with PARITY_FAILED_KEEP_OFF rather than lying.
    receipt = run_benchmark(binary=binary, iterations=5, warmup=1)
    entry = receipt["latency"]["intel.redact_small"]
    if env_case["ok"]:
        assert entry["verdict"] in {VERDICT_BLOOD_FASTER, VERDICT_PYTHON_FASTER}
    else:
        assert entry["verdict"] == VERDICT_PARITY_FAILED
        assert entry["enable_hot_routing"] is False


def test_intel_latency_honesty_contract() -> None:
    binary = _require_native_binary()
    receipt = run_benchmark(binary=binary, iterations=5, warmup=1)
    for op in ("intel.redact_small", "intel.redact_large_40kb"):
        entry = receipt["latency"][op]
        assert entry["python"]["p50_us"] > 0.0
        assert entry["blood_subprocess"]["p50_us"] > 0.0
        if entry["enable_hot_routing"]:
            assert entry["verdict"] == VERDICT_BLOOD_FASTER
            assert entry["blood_subprocess"]["p50_us"] < entry["python"]["p50_us"]
        else:
            assert entry["verdict"] in {VERDICT_PYTHON_FASTER, VERDICT_PARITY_FAILED}
