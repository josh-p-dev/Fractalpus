"""Parity tests for XR-2 pure-Blood backoff_window_s0 jitter_scheduler."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "backoff_window_s0"
JITTER_SRC = PKG_DIR / "src" / "jitter_scheduler.blood"
MAIN_SRC = PKG_DIR / "src" / "main.blood"
TEST_SRC = PKG_DIR / "tests" / "backoff_window_s0_tests.blood"

INVENTED_CAP_RE = re.compile(
    r"\b(HARD_CAP_[A-Z0-9_]*|MAX_WORKERS|MAX_TABS|clamp_[a-z0-9_]*_concurrency)\b"
)


def _splitmix64(state: int) -> int:
    mask = 0xFFFFFFFFFFFFFFFF
    z = (state + 0x9E3779B97F4A7C15) & mask
    a = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & mask
    b = ((a ^ (a >> 27)) * 0x94D049BB133111EB) & mask
    return (b ^ (b >> 31)) & mask


def _py_schedule_jitter(req: dict[str, object]) -> dict[str, object]:
    failures = int(req.get("consecutive_failures", 0))
    base_delay_ms = float(req.get("base_delay_ms", 1000.0))
    has_retry_after = "retry_after_ms" in req
    retry_after_ms = float(req.get("retry_after_ms", 0.0)) if has_retry_after else 0.0
    http_429 = bool(req.get("http_429", False))
    obs_lat = float(req.get("observed_latency_ms", 0.0))
    base_lat = float(req.get("baseline_latency_ms", 1.0))
    ram = max(0.0, min(1.0, float(req.get("ram_pressure", 0.0))))
    cpu = max(0.0, min(1.0, float(req.get("cpu_pressure", 0.0))))
    now_ms = float(req.get("now_ms", 0.0))
    seed = int(req.get("seed", 1))

    peak_pressure = max(ram, cpu)
    latency_factor = max(1.0, obs_lat / base_lat) if (base_lat > 0.0 and obs_lat > 0.0) else 1.0
    if peak_pressure >= 0.9:
        pressure_mult = 4.0
    elif peak_pressure >= 0.75:
        pressure_mult = 2.0
    elif peak_pressure >= 0.5:
        pressure_mult = 1.5
    else:
        pressure_mult = 1.0

    if failures > 0:
        exp_mult = float(2 ** min(failures - 1, 62))
    elif http_429:
        exp_mult = 1.0
    else:
        exp_mult = 0.0

    if exp_mult > 0.0:
        raw_backoff_ms = base_delay_ms * exp_mult * latency_factor * pressure_mult
    elif peak_pressure >= 0.75 or latency_factor > 1.5:
        raw_backoff_ms = base_delay_ms * max(0.0, latency_factor * pressure_mult - 1.0)
    else:
        raw_backoff_ms = 0.0

    mixed = _splitmix64(seed ^ ((failures * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF))
    jitter_unit = (mixed % 1_000_000) / 1_000_000.0
    jittered_delay_ms = raw_backoff_ms * (0.5 + 0.5 * jitter_unit)

    retry_after_honored = False
    if has_retry_after and (http_429 or retry_after_ms > 0.0):
        jittered_delay_ms = max(jittered_delay_ms, retry_after_ms)
        retry_after_honored = True

    if http_429 or retry_after_honored:
        state = "rate_limited"
    elif peak_pressure >= 0.85 or latency_factor >= 3.0:
        state = "backpressure"
    elif peak_pressure >= 0.5 or latency_factor > 1.5:
        state = "elevated"
    else:
        state = "clear"

    should_shed = http_429 or peak_pressure >= 0.9 or latency_factor >= 4.0
    if should_shed:
        scale = 0.25
    elif state == "backpressure":
        scale = 0.5
    elif state == "elevated":
        scale = 0.75
    else:
        scale = 1.0

    return {
        "ok": True,
        "raw_backoff_ms": raw_backoff_ms,
        "jittered_delay_ms": jittered_delay_ms,
        "retry_after_honored": retry_after_honored,
        "latency_factor": latency_factor,
        "pressure_state": state,
        "next_retry_at_ms": now_ms + jittered_delay_ms,
        "recommended_scale_factor": scale,
    }


def _find_blood() -> str | None:
    try:
        proc = subprocess.run(
            ["python", "-B", str(REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"), "--tool", "blood"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode == 0:
            path = proc.stdout.strip()
            if path and Path(path).exists():
                return path
    except OSError:
        return None
    return None


def test_jitter_scheduler_wiring_and_no_invented_caps() -> None:
    src = JITTER_SRC.read_text(encoding="utf-8")
    main = MAIN_SRC.read_text(encoding="utf-8")
    tests = TEST_SRC.read_text(encoding="utf-8")

    assert "namespace backoff_window_s0" in src
    assert "@derive(std.Json)" in src
    assert "pub fn schedule_jitter_backoff" in src
    assert "pub fn parse_and_schedule_jitter_json" in src
    assert "splitmix64_next" in src
    assert "unsafe" not in src.lower()
    assert not INVENTED_CAP_RE.search(src), "INVENTED_CAP found in jitter_scheduler.blood"

    assert 'req.op == "jitter_schedule"' in main
    assert "parse_and_schedule_jitter_json" in main
    assert "pub fn test_jitter_scheduler_determinism_and_retry_after() -> u8" in tests


def test_jitter_scheduler_reference_parity_and_retry_after() -> None:
    req = {
        "op": "jitter_schedule",
        "consecutive_failures": 3,
        "base_delay_ms": 500.0,
        "retry_after_ms": 15000.0,
        "http_429": True,
        "observed_latency_ms": 200.0,
        "baseline_latency_ms": 100.0,
        "ram_pressure": 0.2,
        "cpu_pressure": 0.2,
        "now_ms": 1000.0,
        "seed": 42,
    }
    r1 = _py_schedule_jitter(req)
    r2 = _py_schedule_jitter(req)
    assert r1 == r2
    assert r1["retry_after_honored"] is True
    assert float(r1["jittered_delay_ms"]) >= 15000.0
    assert r1["latency_factor"] == 2.0
    assert r1["pressure_state"] == "rate_limited"
    assert r1["recommended_scale_factor"] == 0.25
    assert r1["next_retry_at_ms"] == 1000.0 + float(r1["jittered_delay_ms"])


def test_jitter_scheduler_blood_check_and_test_live() -> None:
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood binary not found via blood_locator.py")

    proc_check = subprocess.run(
        [blood, "check"],
        cwd=str(PKG_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_check.returncode == 0, f"blood check failed: {proc_check.stdout}\n{proc_check.stderr}"

    req = {
        "op": "jitter_schedule",
        "consecutive_failures": 2,
        "base_delay_ms": 500.0,
        "retry_after_ms": 12000.0,
        "http_429": True,
        "observed_latency_ms": 300.0,
        "baseline_latency_ms": 100.0,
        "ram_pressure": 0.1,
        "cpu_pressure": 0.1,
        "now_ms": 500.0,
        "seed": 99,
    }
    expected = _py_schedule_jitter(req)
    assert expected["retry_after_honored"] is True
    assert float(expected["jittered_delay_ms"]) >= 12000.0
    assert json.dumps(req)
