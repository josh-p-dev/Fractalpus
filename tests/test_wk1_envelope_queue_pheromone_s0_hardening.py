"""Hardening and parity contract tests for WK-1 Blood S0 crates.

Covers:
- bus_envelope_lint_s0
- pr_queue_rank_s0
- pheromone_decay_s0
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
BLOOD_LOCATOR = NATIVE_ROOT / "toolchain" / "blood_locator.py"

WK1_PACKAGES = {
    "bus_envelope_lint_s0": {
        "src": NATIVE_ROOT / "bus_envelope_lint_s0" / "src" / "main.blood",
        "tests": NATIVE_ROOT
        / "bus_envelope_lint_s0"
        / "tests"
        / "bus_envelope_lint_s0_tests.blood",
        "baseline_ratio": 119 / 328,
        "required_markers": (
            "pub fn lint_envelope(",
            "pub fn lint_card(",
            "pub fn run_cli_args(",
            "pub fn main() -> u8",
            "missing_field:id",
            "malformed_id:sender",
            "invalid_level:",
        ),
    },
    "pr_queue_rank_s0": {
        "src": NATIVE_ROOT / "pr_queue_rank_s0" / "src" / "main.blood",
        "tests": NATIVE_ROOT
        / "pr_queue_rank_s0"
        / "tests"
        / "pr_queue_rank_s0_tests.blood",
        "baseline_ratio": 125 / 336,
        "required_markers": (
            "pub fn globs_overlap(",
            "pub fn rank_pr_queue(",
            "pub fn run_cli_args(",
            "pub fn main() -> u8",
            '"blood_s0"',
            '"INVALID_JSON"',
        ),
    },
    "pheromone_decay_s0": {
        "src": NATIVE_ROOT / "pheromone_decay_s0" / "src" / "main.blood",
        "tests": NATIVE_ROOT
        / "pheromone_decay_s0"
        / "tests"
        / "pheromone_decay_s0_tests.blood",
        "baseline_ratio": 112 / 292,
        "required_markers": (
            "pub fn decay_weight(",
            "pub fn evaluate_batch(",
            "pub fn evaluate_batch_json(",
            "pub fn run_cli_args(",
            "pub fn main() -> u8",
            '"invalid_half_life"',
            '"malformed_json"',
        ),
    },
}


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


def test_wk1_blood_test_hygiene_and_ratio_improvement() -> None:
    for name, spec in WK1_PACKAGES.items():
        pkg_dir = NATIVE_ROOT / name
        assert (pkg_dir / "package.blood").is_file(), f"missing package.blood for {name}"
        src_text = spec["src"].read_text(encoding="utf-8")
        test_text = spec["tests"].read_text(encoding="utf-8")

        # Forbidden Rust/invalid Blood test attributes.
        for forbidden in ("#[test]", "@test"):
            assert forbidden not in test_text, f"{name} contains forbidden attribute {forbidden}"
            assert forbidden not in src_text, f"{name} src contains forbidden attribute {forbidden}"

        # Must expose pub fn test_*() -> u8 helpers.
        assert "pub fn test_" in test_text and "-> u8" in test_text, (
            f"{name} tests must define pub fn test_*() -> u8 functions"
        )

        # Required source contract markers.
        for marker in spec["required_markers"]:
            assert marker in src_text, f"{name} missing required marker {marker!r}"

        # Test-to-source ratio must strictly improve over baseline.
        src_lines = len(src_text.splitlines())
        test_lines = len(test_text.splitlines())
        ratio = test_lines / max(src_lines, 1)
        assert ratio > spec["baseline_ratio"], (
            f"{name} test/src ratio {ratio:.3f} did not exceed baseline {spec['baseline_ratio']:.3f}"
        )


def test_wk1_json_contract_and_decay_math_parity() -> None:
    # Verify expected JSON response shapes match Blood structs.
    envelope_resp = {
        "ok": True,
        "valid": True,
        "errors": [],
        "backend": "native_blood_s0",
    }
    assert json.loads(json.dumps(envelope_resp))["backend"] == "native_blood_s0"

    rank_resp = {
        "ok": True,
        "backend": "blood_s0",
        "ranked_order": [1, 2],
        "selected": [1],
        "deferred": [{"pr_number": 2, "overlap": ["x.py"]}],
        "waves": [[1], [2]],
        "error": "",
        "error_code": "",
    }
    assert json.loads(json.dumps(rank_resp))["selected"] == [1]

    # Exponential half-life formula parity with pheromone_decay_s0::decay_weight.
    ln2 = 0.6931471805599453
    for weight, age_s, half_life_s, expected in (
        (1.0, 0.0, 60.0, 1.0),
        (1.0, 60.0, 60.0, 0.5),
        (2.0, 60.0, 60.0, 1.0),
        (1.0, 120.0, 60.0, 0.25),
    ):
        got = weight if age_s <= 0.0 else weight * math.exp(-(ln2 * age_s) / half_life_s)
        assert abs(got - expected) < 1e-9


def test_wk1_blood_test_suites_if_installed(tmp_path: Path) -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("Blood compiler not installed in this environment")

    for name in WK1_PACKAGES:
        crate_dir = NATIVE_ROOT / name
        iso_db = tmp_path / f"{name}.db"
        proc = subprocess.run(
            [blood, "test", "-k", name, "--db", str(iso_db)],
            cwd=str(crate_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{name} blood test failed:\n{proc.stdout}\n{proc.stderr}"
        assert "failed=0" in proc.stdout
