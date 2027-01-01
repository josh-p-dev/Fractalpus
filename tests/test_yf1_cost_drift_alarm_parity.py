"""Parity and contract tests for YF-1 (#7565) cost_drift_alarm.blood."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "budget_ledger_s0"
ALARM_FILE = CRATE_DIR / "cost_drift_alarm.blood"
MAIN_FILE = CRATE_DIR / "main.blood"
TESTS_FILE = CRATE_DIR / "budget_ledger_s0_tests.blood"


def test_cost_drift_alarm_contract_and_wiring() -> None:
    assert ALARM_FILE.is_file(), "cost_drift_alarm.blood must exist at crate root"
    alarm_src = ALARM_FILE.read_text(encoding="utf-8")
    main_src = MAIN_FILE.read_text(encoding="utf-8")
    tests_src = TESTS_FILE.read_text(encoding="utf-8")

    # Blood namespace and derive laws
    assert "namespace budget_ledger_s0" in alarm_src
    assert "@derive(std.Json)" in alarm_src
    assert "pub mod " not in alarm_src
    assert "#[test]" not in tests_src
    assert "@test" not in tests_src

    # Required receipt & provenance fields
    for field in (
        "pub ok: bool",
        "pub engine: str",
        "pub provenance_missing: bool",
        "pub unmetered_count: u64",
        "pub provenance_status: str",
        "pub seat_verdicts: Vec<DriftVerdict>",
        "pub shift_verdicts: Vec<DriftVerdict>",
        "pub cost_overrun: bool",
        "pub cost_underrun: bool",
        "pub input_token_anomaly: bool",
        "pub output_token_anomaly: bool",
        "pub total_token_anomaly: bool",
    ):
        assert field in alarm_src, f"Missing required field: {field}"

    # Zero invented caps
    assert not re.search(r"\b(HARD_CAP_|MAX_TABS|MAX_WORKERS)\b", alarm_src)

    # Wired into main.blood CLI dispatch
    assert "evaluate_cost_drift" in main_src
    assert 'cmd == "cost-drift"' in main_src
    assert "cost_drift_alarm" in main_src

    # Blood test functions use pub fn test_*() -> u8
    assert "pub fn test_cost_drift_alarm_overrun_underrun_and_tokens() -> u8" in tests_src
    assert "pub fn test_cost_drift_alarm_flags_unmetered_and_missing_provenance() -> u8" in tests_src
    assert "pub fn test_cost_drift_alarm_clean_within_thresholds() -> u8" in tests_src


def test_blood_cli_cost_drift_parity_when_available() -> None:
    blood_bin = shutil.which("blood")
    if not blood_bin:
        pytest.skip("blood binary not installed on PATH in this environment")

    payload = {
        "entries": [
            {
                "seat_id": "seat-alpha",
                "shift_id": "shift-1",
                "expected_cost_usd": 1.0,
                "realized_cost_usd": 2.0,
                "expected_input_tokens": 1000,
                "realized_input_tokens": 1600,
                "expected_output_tokens": 500,
                "realized_output_tokens": 520,
                "metered": True,
                "provenance_present": True,
                "provenance_source": "openrouter_usage",
            },
            {
                "seat_id": "seat-beta",
                "shift_id": "shift-1",
                "expected_cost_usd": 0.5,
                "realized_cost_usd": 0.0,
                "expected_input_tokens": 200,
                "realized_input_tokens": 0,
                "expected_output_tokens": 100,
                "realized_output_tokens": 0,
                "metered": False,
                "provenance_present": False,
                "provenance_source": "",
            },
        ],
        "thresholds": {
            "cost_overrun_usd": 0.5,
            "cost_underrun_usd": 0.5,
            "cost_drift_pct": 25.0,
            "input_token_drift": 300,
            "output_token_drift": 200,
            "total_token_drift": 400,
        },
    }

    proc = subprocess.run(
        [blood_bin, "run", "--", "cost-drift"],
        cwd=CRATE_DIR,
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    receipt = json.loads(proc.stdout.strip().splitlines()[-1])
    assert receipt["ok"] is True
    assert receipt["engine"] == "blood_s0"
    assert receipt["provenance_missing"] is True
    assert receipt["unmetered_count"] == 1
    assert receipt["has_drift_anomaly"] is True
    assert len(receipt["seat_verdicts"]) == 2
    assert len(receipt["shift_verdicts"]) == 1
