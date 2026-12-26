"""Blood 2B-D Architect formal disjointness proof & SCAR_CONTRACT mutant gate tests."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHITECT_DIR = REPO_ROOT / "fractalpus-native" / "architect"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

MUTANT_KNOBS = (
    "inject_glob_overlap_bug",
    "inject_shared_dir_star_bug",
    "inject_lock_leak_bug",
    "inject_voi_budget_overrun_bug",
)

INVARIANT_NAMES = (
    "disjoint_cones_violated",
    "lock_isolation_violated",
    "coverage_gap_violated",
    "voi_budget_overrun",
)


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def test_architect_verify_static_contracts() -> None:
    model_path = ARCHITECT_DIR / "disjoint_model.blood"
    tests_path = ARCHITECT_DIR / "verify_tests.blood"
    pkg_path = ARCHITECT_DIR / "package.blood"

    assert pkg_path.is_file(), f"Missing {pkg_path}"
    assert model_path.is_file(), f"Missing {model_path}"
    assert tests_path.is_file(), f"Missing {tests_path}"

    pkg_text = pkg_path.read_text(encoding="utf-8")
    assert 'name: "architect"' in pkg_text
    assert 'name: "verify"' in pkg_text

    model_text = model_path.read_text(encoding="utf-8")
    tests_text = tests_path.read_text(encoding="utf-8")

    for path, content in ((model_path, model_text), (tests_path, tests_text)):
        assert "std.Unsafe" not in content, f"{path.name} must not contain std.Unsafe"

    for knob in MUTANT_KNOBS:
        assert knob in model_text, f"Missing mutant knob {knob!r} in disjoint_model.blood"
        assert knob in tests_text, f"Missing mutant knob {knob!r} in verify_tests.blood"

    for inv in INVARIANT_NAMES:
        assert f'"{inv}"' in model_text, f"Missing invariant {inv!r} in disjoint_model.blood"

    for inv in ("disjoint_cones_violated", "lock_isolation_violated", "voi_budget_overrun"):
        assert f'"{inv}"' in tests_text, f"Missing mutant assertion {inv!r} in verify_tests.blood"


def test_architect_blood_check_lint_and_formal_proofs(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    tmp_db = tmp_path / "architect_blood_cache.db"
    try:
        check_res = subprocess.run(
            [str(blood_bin), "check", "--db", str(tmp_db)],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert check_res.returncode == 0, (
            f"blood check failed (rc={check_res.returncode}):\n"
            f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
        )

        lint_res = subprocess.run(
            [str(blood_bin), "lint", "--db", str(tmp_db)],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        lint_combined = lint_res.stdout + "\n" + lint_res.stderr
        assert lint_res.returncode == 0, (
            f"blood lint failed (rc={lint_res.returncode}):\n{lint_combined}"
        )
        assert "0 lint findings" in lint_combined, (
            f"Expected '0 lint findings' in blood lint output:\n{lint_combined}"
        )

        test_res = subprocess.run(
            [str(blood_bin), "test", "--show-output", "--db", str(tmp_db)],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        test_combined = test_res.stdout + "\n" + test_res.stderr
        assert test_res.returncode == 0, (
            f"blood test failed (rc={test_res.returncode}):\n{test_combined}"
        )
        assert "failed=0" in test_combined, (
            f"Expected 'failed=0' in blood test output:\n{test_combined}"
        )
        passed_match = re.search(r"\bpassed=(\d+)\b", test_combined)
        assert passed_match is not None, (
            f"Expected 'passed=<N>' in blood test output:\n{test_combined}"
        )
        assert int(passed_match.group(1)) >= 2, (
            f"Expected passed >= 2, got {passed_match.group(1)}:\n{test_combined}"
        )
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(ARCHITECT_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
