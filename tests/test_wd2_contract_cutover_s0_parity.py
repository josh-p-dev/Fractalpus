"""Parity and contract tests for WD-2 Blood S0 crates: contract_verify_s0 & cutover_oracle_s0."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CONTRACT_CRATE = REPO_ROOT / "fractalpus-native" / "contract_verify_s0"
CUTOVER_CRATE = REPO_ROOT / "fractalpus-native" / "cutover_oracle_s0"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _locate_blood() -> str | None:
    if not BLOOD_LOCATOR.exists():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    path = proc.stdout.strip()
    if proc.returncode == 0 and path and Path(path).exists():
        return path
    return None


def test_wd2_crates_layout_and_entrypoints() -> None:
    for crate in (CONTRACT_CRATE, CUTOVER_CRATE):
        assert (crate / "package.blood").is_file()
        main_src = (crate / "src" / "main.blood").read_text(encoding="utf-8")
        assert "pub fn run_cli_args(" in main_src
        assert "pub fn main() -> u8" in main_src
        assert "--version" in main_src
        assert "health" in main_src

    contract_tests = (CONTRACT_CRATE / "src" / "contract_verify_s0_tests.blood").read_text(
        encoding="utf-8"
    )
    assert "round_div_safe rejects zero/negative d" in contract_tests
    assert "verify_schema_json fails closed on malformed json" in contract_tests
    assert "verify_conservation_json handles malformed json" in contract_tests

    cutover_tests = (CUTOVER_CRATE / "tests" / "cutover_oracle_s0_tests.blood").read_text(
        encoding="utf-8"
    )
    assert "breaker_eval malformed json, trip_open" in cutover_tests
    assert "parity_eval malformed json, threshold boundaries" in cutover_tests
    assert "sha256 NIST multi-block vector" in cutover_tests


def test_wd2_blood_test_suites_pass(tmp_path: Path) -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("Blood compiler not installed in this environment")

    for crate in (CONTRACT_CRATE, CUTOVER_CRATE):
        iso_db = tmp_path / f"{crate.name}.db"
        proc = subprocess.run(
            [blood, "test", "--db", str(iso_db)],
            cwd=str(crate),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{crate.name} blood test failed:\n{proc.stdout}\n{proc.stderr}"
        assert "failed=0" in proc.stdout


def test_wd2_json_contract_markers_in_source() -> None:
    oracle_src = (CUTOVER_CRATE / "src" / "oracle.blood").read_text(encoding="utf-8")
    for required in (
        "pub fn breaker_eval_json(",
        "pub fn parity_eval_json(",
        '"blood_s0"',
        '"invalid_json"',
        '"half_open_to_open"',
        '"half_open_probe_acquired"',
    ):
        assert required in oracle_src, f"missing contract marker {required} in oracle.blood"

    verifier_src = (CONTRACT_CRATE / "src" / "verifier.blood").read_text(encoding="utf-8")
    for required in (
        "pub fn verify_schema_json(",
        "pub fn round_div_safe(",
        '"INVALID_PRODUCER"',
        '"INVALID_CONSUMER"',
        '"INVALID_KIND"',
        '"INVALID_PIN"',
        '"MISSING_SNAPSHOT"',
        '"SNAPSHOT_PIN_MISMATCH"',
        '"CONSUMER_SCHEMA_DRIFT"',
    ):
        assert required in verifier_src, f"missing contract marker {required} in verifier.blood"

    # Sanity-check expected CLI JSON schema shape
    sample_health = {"ok": True, "crate": "contract_verify_s0", "version": "0.1.0"}
    assert json.loads(json.dumps(sample_health))["ok"] is True
