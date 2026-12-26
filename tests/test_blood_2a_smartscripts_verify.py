"""Blood 2A SmartScripts formal verification proofs contract and live integration tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFY_PROOFS_DIR = REPO_ROOT / "fractalpus-native" / "smartscripts" / "verify_proofs"
TOOLCHAIN_DIR = REPO_ROOT / "fractalpus-native" / "toolchain"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    for candidate in ("blood.exe", "blood"):
        tc_bin = TOOLCHAIN_DIR / candidate
        if tc_bin.is_file():
            return tc_bin
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


# ---------------------------------------------------------------------------
# 1. Static contract tests (always run even without Blood binary)
# ---------------------------------------------------------------------------


def test_package_blood_has_empty_caps_and_verify_dep() -> None:
    pkg_path = VERIFY_PROOFS_DIR / "package.blood"
    assert pkg_path.is_file(), f"Missing {pkg_path}"
    text = pkg_path.read_text(encoding="utf-8")
    assert "caps: []" in text, f"Expected 'caps: []' in {pkg_path}"
    assert 'name: "verify"' in text, f"Expected 'name: \"verify\"' dep in {pkg_path}"


def test_blood_lint_json_exists_and_valid() -> None:
    lint_path = VERIFY_PROOFS_DIR / "blood-lint.json"
    assert lint_path.is_file(), f"Missing {lint_path}"
    data = json.loads(lint_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"Expected JSON object in {lint_path}"


def test_zero_banned_hazards_in_verify_proofs_blood_sources() -> None:
    blood_files = sorted(VERIFY_PROOFS_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found in {VERIFY_PROOFS_DIR}"
    banned_tokens = ("std.Unsafe", "pkg/tls", "std.crypto", "std.Map")
    violations: list[str] = []
    for path in blood_files:
        content = path.read_text(encoding="utf-8")
        for token in banned_tokens:
            if token in content:
                violations.append(f"{path.name}: contains banned token {token!r}")
    assert not violations, "\n".join(violations)


# ---------------------------------------------------------------------------
# 2. Live Blood integration test (skip cleanly only if blood is unavailable)
# ---------------------------------------------------------------------------


def test_live_blood_check_lint_and_formal_proofs(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    tmp_db = tmp_path / "smartscripts_verify_cache.db"
    try:
        check_res = subprocess.run(
            [str(blood_bin), "check", "--db", str(tmp_db)],
            cwd=str(VERIFY_PROOFS_DIR),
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
            cwd=str(VERIFY_PROOFS_DIR),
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

        list_res = subprocess.run(
            [str(blood_bin), "test", "--list", "--db", str(tmp_db)],
            cwd=str(VERIFY_PROOFS_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        list_combined = list_res.stdout + "\n" + list_res.stderr
        assert list_res.returncode == 0, (
            f"blood test --list failed (rc={list_res.returncode}):\n{list_combined}"
        )
        assert "scar_contract" in list_combined, (
            f"Expected 'scar_contract' in blood test --list output:\n{list_combined}"
        )

        test_res = subprocess.run(
            [str(blood_bin), "test", "--show-output", "--db", str(tmp_db)],
            cwd=str(VERIFY_PROOFS_DIR),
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
        assert int(passed_match.group(1)) >= 3, (
            f"Expected passed >= 3, got {passed_match.group(1)}:\n{test_combined}"
        )
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(VERIFY_PROOFS_DIR),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
