"""Paired differential parity & latency gate tests for ``fractalpus-native/podcast`` (#3343)."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from benchmarks.blood_podcast_intel_parity_bench import (  # noqa: E402
    VERDICT_BLOOD_FASTER,
    VERDICT_PYTHON_FASTER,
    check_podcast_compile_cues_parity,
    check_podcast_plan_parity,
    check_podcast_verify_parity,
    discover_native_binary,
    run_benchmark,
)


def _require_native_binary() -> str:
    binary = discover_native_binary()
    if not binary:
        pytest.skip("fractalpus-native binary not installed in this environment")
    return binary


def test_podcast_plan_differential_parity() -> None:
    binary = _require_native_binary()
    report = check_podcast_plan_parity(binary)
    assert report["ok"] is True, report["cases"]


def test_podcast_compile_cues_differential_parity() -> None:
    binary = _require_native_binary()
    report = check_podcast_compile_cues_parity(binary)
    assert report["ok"] is True, report["cases"]


def test_podcast_verify_differential_parity_and_fail_closed() -> None:
    binary = _require_native_binary()
    report = check_podcast_verify_parity(binary)
    assert report["ok"] is True, report["cases"]


def test_podcast_latency_verdict_honesty() -> None:
    binary = _require_native_binary()
    receipt = run_benchmark(binary=binary, iterations=5, warmup=1)
    for op in ("podcast.plan", "podcast.compile_cues", "podcast.verify"):
        entry = receipt["latency"][op]
        assert entry["verdict"] in {VERDICT_BLOOD_FASTER, VERDICT_PYTHON_FASTER}
        assert entry["python"]["p50_us"] > 0.0
        assert entry["blood_subprocess"]["p50_us"] > 0.0
        # Honesty Law: hot-routing is enabled iff Blood strictly beats Python wall-clock p50.
        if entry["blood_subprocess"]["p50_us"] < entry["python"]["p50_us"]:
            assert entry["verdict"] == VERDICT_BLOOD_FASTER
            assert entry["enable_hot_routing"] is True
        else:
            assert entry["verdict"] == VERDICT_PYTHON_FASTER
            assert entry["enable_hot_routing"] is False
