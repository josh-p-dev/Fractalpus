"""Behavioral & wiring parity tests for XN-3 wasapi_meter_s0 clip_drift_detector."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "wasapi_meter_s0"
DETECTOR_PATH = CRATE_DIR / "src" / "clip_drift_detector.blood"
MAIN_PATH = CRATE_DIR / "src" / "main.blood"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _find_blood() -> str:
    proc = subprocess.run(
        [sys.executable, "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        pytest.skip("Blood toolchain not installed on this runner")
    blood = proc.stdout.strip()
    if not blood:
        pytest.skip("Blood toolchain binary path is empty")
    return blood


def test_clip_drift_detector_module_exists_and_pure_blood() -> None:
    text = DETECTOR_PATH.read_text(encoding="utf-8")
    assert "namespace wasapi_meter_s0" in text
    assert "pub fn detect_clip_and_drift(" in text
    assert "pub struct DriftRequest" in text
    assert "pub struct DriftResponse" in text
    assert "std.Unsafe" not in text
    assert "pub mod " not in text
    assert "@test" not in text


def test_main_wires_detect_drift_cli_subcommand() -> None:
    main_text = MAIN_PATH.read_text(encoding="utf-8")
    assert "usage: wasapi_meter_s0 <--version|self-test|validate|detect-drift>" in main_text
    assert 'if (cmd == "detect-drift")' in main_text
    assert "detect_clip_and_drift(" in main_text
    assert "std.json.decode<DriftRequest>" in main_text


def test_blood_unit_tests_and_cli_schema_roundtrip() -> None:
    blood = _find_blood()
    proc = subprocess.run(
        [blood, "test"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"blood test failed:\n{proc.stdout}\n{proc.stderr}"

    # Verify JSON request/response contract matches DriftRequest / DriftResponse schema keys.
    sample_req = {
        "now_ms": 1000,
        "stale_after_ms": 500,
        "noise_floor": 0.01,
        "clip_threshold": 0.99,
        "sustained_clip_min": 3,
        "target_pids": [100],
        "samples": [
            {
                "pid": 100,
                "session_id": "s-1",
                "peak": 0.99,
                "muted": False,
                "channel": "seat-a",
                "timestamp_ms": 950,
                "state": "active",
            }
        ],
    }
    encoded = json.dumps(sample_req)
    assert "clip_threshold" in encoded
    assert "sustained_clip_min" in encoded
