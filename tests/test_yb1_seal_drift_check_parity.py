"""Parity and contract tests for YB1 plan_seal_s0 seal_drift_check."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "plan_seal_s0"
SRC_DIR = CRATE_DIR / "src"

SEAL_DRIFT_BLOOD = SRC_DIR / "seal_drift_check.blood"
MAIN_BLOOD = SRC_DIR / "main.blood"
TESTS_BLOOD = SRC_DIR / "plan_seal_s0_tests.blood"

REQUIRED_REASON_CODES = (
    "DRIFT_NONE",
    "PLAN_UNSEALED",
    "MISSING_SEAL_FIELD",
    "HASH_DRIFT",
    "EPOCH_MISMATCH",
    "LANE_MISMATCH",
    "SCOPE_EXPANSION",
    "SCOPE_REMOVAL",
)

REQUIRED_SYMBOLS = (
    "namespace plan_seal_s0",
    "SealDriftInput",
    "SealDriftVerdict",
    "evaluate_seal_drift",
    "fail_safe_drift_verdict_json",
)


def _find_plan_seal_s0_binary() -> Path | None:
    search_roots = (
        REPO_ROOT / "fractalpus-native" / "target",
        CRATE_DIR / "target",
    )
    binary_names = ("plan_seal_s0.exe", "plan_seal_s0")
    for root in search_roots:
        if not root.is_dir():
            continue
        for name in binary_names:
            for candidate in sorted(root.rglob(name)):
                if candidate.is_file():
                    return candidate
    return None


def _run_drift_check(binary: Path, payload: str) -> tuple[int, dict[str, object]]:
    proc = subprocess.run(
        [str(binary), "seal-drift-check"],
        input=payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    data = json.loads(proc.stdout.strip())
    assert isinstance(data, dict)
    return proc.returncode, data


def test_seal_drift_source_contract() -> None:
    assert SEAL_DRIFT_BLOOD.is_file(), f"Missing {SEAL_DRIFT_BLOOD}"
    src = SEAL_DRIFT_BLOOD.read_text(encoding="utf-8")

    for symbol in REQUIRED_SYMBOLS:
        assert symbol in src, f"Missing symbol declaration: {symbol}"

    for code in REQUIRED_REASON_CODES:
        assert code in src, f"Missing reason code: {code}"

    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in .blood source"
    assert "pub mod" not in src, "Rust pub mod syntax is forbidden in .blood source"


def test_main_blood_drift_check_wiring_contract() -> None:
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"
    src = MAIN_BLOOD.read_text(encoding="utf-8")

    assert "seal-drift-check" in src
    assert "drift-check" in src
    assert '"seal_drift_check"' in src

    for error_code in ("EMPTY_INPUT", "MALFORMED_INPUT", "STDIN_READ_ERROR"):
        assert error_code in src, f"Missing CLI error handling code: {error_code}"


def test_plan_seal_s0_tests_blood_contract() -> None:
    assert TESTS_BLOOD.is_file(), f"Missing {TESTS_BLOOD}"
    src = TESTS_BLOOD.read_text(encoding="utf-8")

    matches = re.findall(r"pub\s+fn\s+test_seal_drift_[a-zA-Z0-9_]+\s*\(\s*\)\s*->\s*u8", src)
    assert matches, "Expected at least one pub fn test_seal_drift_*() -> u8 test function"
    assert "#[test]" not in src, "Rust #[test] attribute is forbidden in .blood tests"
    assert "@test" not in src, "@test attribute is forbidden in .blood tests"


def test_seal_drift_binary_parity() -> None:
    binary = _find_plan_seal_s0_binary()
    if binary is None:
        pytest.skip("Compiled plan_seal_s0 binary not found in target directories")

    clean_payload = json.dumps(
        {
            "work_id": "yb1-parity-clean",
            "plan_sealed": True,
            "sealed_hash": "sha256:aaaa1111",
            "current_hash": "sha256:aaaa1111",
            "sealed_epoch": 1,
            "current_epoch": 1,
            "sealed_lane": "l2",
            "current_lane": "l2",
            "sealed_scope": ["src/a.blood"],
            "current_scope": ["src/a.blood"],
        }
    )
    rc, verdict = _run_drift_check(binary, clean_payload)
    assert rc == 0
    assert verdict["ok"] is True
    assert verdict["drifted"] is False
    assert verdict["reason_codes"] == ["DRIFT_NONE"]

    hash_drift_payload = json.dumps(
        {
            "work_id": "yb1-parity-hash",
            "plan_sealed": True,
            "sealed_hash": "sha256:aaaa1111",
            "current_hash": "sha256:bbbb2222",
            "sealed_epoch": 1,
            "current_epoch": 1,
            "sealed_lane": "l2",
            "current_lane": "l2",
            "sealed_scope": ["src/a.blood"],
            "current_scope": ["src/a.blood"],
        }
    )
    rc, verdict = _run_drift_check(binary, hash_drift_payload)
    assert rc == 0
    assert verdict["ok"] is True
    assert verdict["drifted"] is True
    assert "HASH_DRIFT" in verdict["reason_codes"]

    scope_expansion_payload = json.dumps(
        {
            "work_id": "yb1-parity-scope",
            "plan_sealed": True,
            "sealed_hash": "sha256:aaaa1111",
            "current_hash": "sha256:aaaa1111",
            "sealed_epoch": 1,
            "current_epoch": 1,
            "sealed_lane": "l2",
            "current_lane": "l2",
            "sealed_scope": ["src/a.blood"],
            "current_scope": ["src/a.blood", "src/extra.blood"],
        }
    )
    rc, verdict = _run_drift_check(binary, scope_expansion_payload)
    assert rc == 0
    assert verdict["ok"] is True
    assert verdict["drifted"] is True
    assert "SCOPE_EXPANSION" in verdict["reason_codes"]

    rc, verdict = _run_drift_check(binary, "{not valid json")
    assert rc == 1
    assert verdict["ok"] is False
    assert verdict["reason_codes"] == ["MALFORMED_INPUT"]
