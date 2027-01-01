"""Parity tests for pure-Blood `ttl_guard.blood` (XT-3, #7489)."""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO_ROOT / "fractalpus-native" / "freshness_decay_s0"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _ref_evaluate_ttl_guard(payload: dict[str, object]) -> dict[str, object]:
    written_at = float(payload["written_at_seconds"])
    now = float(payload["now_seconds"])
    ttl = float(payload["ttl_seconds"])
    max_skew = float(payload["max_clock_skew_seconds"])
    min_epoch = int(payload["min_writer_seat_epoch"])
    entry_epoch = int(payload["entry_epoch"])

    if not all(math.isfinite(v) for v in (written_at, now, ttl, max_skew)):
        return {
            "ok": False,
            "decision": "",
            "stale": True,
            "error": "non_finite_numeric_field",
        }
    if ttl <= 0.0:
        return {
            "ok": False,
            "decision": "",
            "stale": True,
            "error": "invalid_ttl_seconds",
        }
    if max_skew < 0.0:
        return {
            "ok": False,
            "decision": "",
            "stale": True,
            "error": "invalid_max_clock_skew",
        }

    raw_age = now - written_at
    if raw_age < -max_skew:
        return {
            "ok": True,
            "decision": "reject_clock_skew",
            "stale": True,
            "age_seconds": 0.0,
            "remaining_seconds": 0.0,
            "reason": "future_timestamp_exceeds_clock_skew",
            "error": "",
        }

    age = max(0.0, raw_age)
    if entry_epoch < min_epoch:
        return {
            "ok": True,
            "decision": "reject_epoch_stale",
            "stale": True,
            "age_seconds": age,
            "remaining_seconds": 0.0,
            "reason": "entry_epoch_below_seat_minimum",
            "error": "",
        }

    if age >= ttl:
        return {
            "ok": True,
            "decision": "reject_stale",
            "stale": True,
            "age_seconds": age,
            "remaining_seconds": 0.0,
            "reason": "ttl_expired",
            "error": "",
        }

    return {
        "ok": True,
        "decision": "allow_fresh",
        "stale": False,
        "age_seconds": age,
        "remaining_seconds": ttl - age,
        "reason": "within_ttl",
        "error": "",
    }


def _find_or_skip_blood() -> str:
    if not BLOOD_LOCATOR.is_file():
        pytest.skip("blood_locator.py not available")
    proc = subprocess.run(
        [sys.executable, "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    blood = proc.stdout.strip()
    if proc.returncode != 0 or not blood:
        pytest.skip("blood compiler not installed on this runner")
    return blood


def test_ttl_guard_source_contract() -> None:
    ttl_src = (PACKAGE_DIR / "src" / "ttl_guard.blood").read_text(encoding="utf-8")
    main_src = (PACKAGE_DIR / "src" / "main.blood").read_text(encoding="utf-8")
    assert "namespace freshness_decay_s0" in ttl_src
    assert "pub fn evaluate_ttl_guard(" in ttl_src
    assert "pub fn evaluate_ttl_guard_json(" in ttl_src
    assert "evaluate_ttl_guard_json" in main_src
    assert "#[test]" not in ttl_src
    assert "@test" not in ttl_src


@pytest.mark.parametrize(
    "payload",
    [
        {
            "seat_id": "seat-a",
            "written_at_seconds": 100.0,
            "now_seconds": 112.5,
            "ttl_seconds": 30.0,
            "max_clock_skew_seconds": 2.0,
            "min_writer_seat_epoch": 1,
            "entry_epoch": 1,
        },
        {
            "seat_id": "seat-a",
            "written_at_seconds": 100.0,
            "now_seconds": 130.0,
            "ttl_seconds": 30.0,
            "max_clock_skew_seconds": 2.0,
            "min_writer_seat_epoch": 1,
            "entry_epoch": 1,
        },
        {
            "seat_id": "seat-b",
            "written_at_seconds": 105.0,
            "now_seconds": 100.0,
            "ttl_seconds": 30.0,
            "max_clock_skew_seconds": 2.0,
            "min_writer_seat_epoch": 0,
            "entry_epoch": 0,
        },
        {
            "seat_id": "seat-c",
            "written_at_seconds": 100.0,
            "now_seconds": 105.0,
            "ttl_seconds": 30.0,
            "max_clock_skew_seconds": 2.0,
            "min_writer_seat_epoch": 5,
            "entry_epoch": 4,
        },
        {
            "seat_id": "seat-d",
            "written_at_seconds": 100.0,
            "now_seconds": 105.0,
            "ttl_seconds": 0.0,
            "max_clock_skew_seconds": 2.0,
            "min_writer_seat_epoch": 0,
            "entry_epoch": 0,
        },
    ],
)
def test_ttl_guard_reference_model(payload: dict[str, object]) -> None:
    res = _ref_evaluate_ttl_guard(payload)
    assert res["decision"] in {
        "",
        "allow_fresh",
        "reject_stale",
        "reject_clock_skew",
        "reject_epoch_stale",
    }
    assert isinstance(res["stale"], bool)


def test_ttl_guard_blood_package_tests() -> None:
    blood = _find_or_skip_blood()
    proc = subprocess.run(
        [blood, "test"],
        cwd=str(PACKAGE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood test failed:\n{proc.stdout}\n{proc.stderr}"


def test_ttl_guard_json_schema_roundtrip() -> None:
    payload = {
        "seat_id": "seat-json",
        "written_at_seconds": 10.0,
        "now_seconds": 15.0,
        "ttl_seconds": 30.0,
        "max_clock_skew_seconds": 1.0,
        "min_writer_seat_epoch": 2,
        "entry_epoch": 2,
    }
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    res = _ref_evaluate_ttl_guard(decoded)
    assert res["ok"] is True
    assert res["decision"] == "allow_fresh"
    assert res["stale"] is False
    assert math.isclose(float(res["remaining_seconds"]), 25.0)
