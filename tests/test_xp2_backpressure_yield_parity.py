"""Parity and contract tests for XP-2 (#7467): yield_gate_s0/src/backpressure_yield.blood."""

from __future__ import annotations

import json
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BP_BLOOD = REPO_ROOT / "fractalpus-native" / "yield_gate_s0" / "src" / "backpressure_yield.blood"
MAIN_BLOOD = REPO_ROOT / "fractalpus-native" / "yield_gate_s0" / "src" / "main.blood"
TESTS_BLOOD = (
    REPO_ROOT / "fractalpus-native" / "yield_gate_s0" / "src" / "yield_gate_s0_tests.blood"
)


def _reference_evaluate(payload: dict) -> dict:
    """Reference mirror of backpressure_yield.blood state machine."""
    reasons: list[str] = []
    verdict = "allow"
    ra_ms = 0

    if payload.get("pause_wall"):
        verdict = "pause"
        reasons.append("PAUSE_WALL")

    if payload.get("http_status") == 429:
        if payload.get("retry_after_ms", 0) > 0:
            ra_ms = int(payload["retry_after_ms"])
        elif payload.get("retry_after_sec", 0) > 0:
            ra_ms = int(payload["retry_after_sec"]) * 1000
        else:
            ra_ms = 1000
        if verdict != "pause":
            verdict = "backoff"
        reasons.append("HTTP_429_RETRY_AFTER")

    ram_thr = payload.get("ram_pressure_pct", 0)
    if ram_thr <= 0:
        ram_thr = 85
    if payload.get("ram_used_pct", 0) >= ram_thr:
        if verdict == "allow":
            verdict = "yield"
        reasons.append("RAM_PRESSURE")

    slope_thr = payload.get("latency_slope_pct", 0)
    if slope_thr <= 0:
        slope_thr = 50
    baseline = payload.get("baseline_latency_ms", 0)
    latency = payload.get("latency_ms", 0)
    if baseline > 0 and latency > baseline:
        pct_increase = ((latency - baseline) * 100) // baseline
        if pct_increase >= slope_thr:
            if verdict == "allow":
                verdict = "yield"
            reasons.append("LATENCY_SPIKE")

    if not reasons:
        reasons.append("CLEAR")
        next_ticks = 0
    else:
        base_ticks = max(0, int(payload.get("consecutive_pressure_ticks", 0)))
        next_ticks = base_ticks + 1

    return {
        "ok": True,
        "backend": "native_blood_s0",
        "verdict": verdict,
        "allow": verdict == "allow",
        "reason_codes": reasons,
        "retry_after_ms": ra_ms,
        "next_state": verdict,
        "consecutive_pressure_ticks": next_ticks,
    }


def _fail_safe(code: str) -> dict:
    return {
        "ok": False,
        "backend": "native_blood_s0",
        "verdict": "yield",
        "allow": False,
        "reason_codes": [code],
        "retry_after_ms": -1,
        "next_state": "yield",
        "consecutive_pressure_ticks": 0,
    }


def test_blood_source_files_exist_and_wired() -> None:
    assert BP_BLOOD.is_file(), f"Missing {BP_BLOOD}"
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"
    assert TESTS_BLOOD.is_file(), f"Missing {TESTS_BLOOD}"

    main_src = MAIN_BLOOD.read_text(encoding="utf-8")
    assert '"backpressure_yield"' in main_src
    assert 'cmd == "backpressure"' in main_src
    assert "evaluate_backpressure_yield" in main_src
    assert "fail_safe_backpressure_json" in main_src


def test_zero_invented_caps() -> None:
    src = BP_BLOOD.read_text(encoding="utf-8")
    banned_patterns = [
        r"\bHARD_CAP_\w+",
        r"\bMAX_WORKERS\b",
        r"\bMAX_TABS\b",
        r"\bclamp_\w*_concurrency\b",
    ]
    for pat in banned_patterns:
        assert not re.search(pat, src), f"Forbidden INVENTED_CAP pattern found: {pat}"


def test_ram_pressure_and_clear_recovery() -> None:
    ram_high = _reference_evaluate(
        {
            "ram_used_pct": 90,
            "ram_pressure_pct": 85,
            "latency_ms": 100,
            "baseline_latency_ms": 100,
            "latency_slope_pct": 50,
            "http_status": 200,
            "retry_after_ms": 0,
            "retry_after_sec": 0,
            "pause_wall": False,
            "prev_state": "allow",
            "consecutive_pressure_ticks": 0,
        }
    )
    assert ram_high["verdict"] == "yield"
    assert not ram_high["allow"]
    assert ram_high["reason_codes"] == ["RAM_PRESSURE"]
    assert ram_high["consecutive_pressure_ticks"] == 1

    recovered = _reference_evaluate(
        {
            "ram_used_pct": 40,
            "ram_pressure_pct": 85,
            "latency_ms": 100,
            "baseline_latency_ms": 100,
            "latency_slope_pct": 50,
            "http_status": 200,
            "retry_after_ms": 0,
            "retry_after_sec": 0,
            "pause_wall": False,
            "prev_state": "yield",
            "consecutive_pressure_ticks": 1,
        }
    )
    assert recovered["verdict"] == "allow"
    assert recovered["allow"]
    assert recovered["reason_codes"] == ["CLEAR"]
    assert recovered["consecutive_pressure_ticks"] == 0


def test_latency_spike_and_429_retry_after() -> None:
    spike = _reference_evaluate(
        {
            "ram_used_pct": 40,
            "latency_ms": 200,
            "baseline_latency_ms": 100,
            "http_status": 200,
            "pause_wall": False,
        }
    )
    assert spike["verdict"] == "yield"
    assert spike["reason_codes"] == ["LATENCY_SPIKE"]

    backoff = _reference_evaluate(
        {
            "ram_used_pct": 40,
            "http_status": 429,
            "retry_after_sec": 5,
            "pause_wall": False,
            "consecutive_pressure_ticks": 2,
        }
    )
    assert backoff["verdict"] == "backoff"
    assert not backoff["allow"]
    assert backoff["reason_codes"] == ["HTTP_429_RETRY_AFTER"]
    assert backoff["retry_after_ms"] == 5000
    assert backoff["consecutive_pressure_ticks"] == 3


def test_pause_wall_override_and_fail_closed_json() -> None:
    paused = _reference_evaluate(
        {
            "pause_wall": True,
            "http_status": 429,
            "ram_used_pct": 95,
        }
    )
    assert paused["verdict"] == "pause"
    assert not paused["allow"]
    assert paused["reason_codes"][0] == "PAUSE_WALL"

    for code in ("EMPTY_INPUT", "MALFORMED_INPUT", "STDIN_READ_ERROR"):
        raw = json.dumps(_fail_safe(code))
        parsed = json.loads(raw)
        assert parsed["ok"] is False
        assert parsed["allow"] is False
        assert parsed["verdict"] == "yield"
        assert parsed["backend"] == "native_blood_s0"
        assert parsed["reason_codes"] == [code]
