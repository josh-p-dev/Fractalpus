"""Blood 2D MCP federation consent, redaction, and negative-compile contract tests."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
FEDERATION_DIR = REPO_ROOT / "fractalpus-native" / "mcp" / "federation"
NEG_MISSING_EFFECT_DIR = REPO_ROOT / "fractalpus-native" / "mcp" / "negative_compile" / "missing_effect"
NEG_FORGED_TOKEN_DIR = REPO_ROOT / "fractalpus-native" / "mcp" / "negative_compile" / "forged_token"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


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


def _run_blood(
    blood_bin: Path,
    args: list[str],
    cwd: Path,
    cache_db: Path,
    timeout: int = 180,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(blood_bin), *args, "--db", str(cache_db)],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _prune_cache(blood_bin: Path, cwd: Path, cache_db: Path) -> None:
    subprocess.run(
        [str(blood_bin), "cache", "prune", "--db", str(cache_db)],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Static security audit tests (always run even without Blood binary)
# ---------------------------------------------------------------------------


def test_package_blood_manifest_is_capability_free_with_verify() -> None:
    pkg_path = FEDERATION_DIR / "package.blood"
    assert pkg_path.is_file(), f"Missing {pkg_path}"
    text = pkg_path.read_text(encoding="utf-8")
    assert 'name: "fractalpus_mcp_federation"' in text
    assert "caps: []" in text
    assert 'name: "verify"' in text


def test_zero_unsafe_and_unaudited_crypto_in_federation_sources() -> None:
    blood_files = sorted(FEDERATION_DIR.rglob("*.blood"))
    assert blood_files, f"No .blood files found in {FEDERATION_DIR}"
    banned_tokens = ("std.Unsafe", "std.crypto", "pkg/tls")
    violations: list[str] = []
    for path in blood_files:
        content = path.read_text(encoding="utf-8")
        for token in banned_tokens:
            if token in content:
                violations.append(f"{path.relative_to(FEDERATION_DIR)}: contains banned token {token!r}")
    assert not violations, "\n".join(violations)


def test_secure_map_used_and_no_unseeded_map_in_consent_and_redaction() -> None:
    unseeded_std_map_re = re.compile(r"\bstd\.Map\b")
    unseeded_map_new_re = re.compile(r"(?<![A-Za-z0-9_])Map\.new\b")
    for filename in ("consent.blood", "redaction.blood"):
        path = FEDERATION_DIR / filename
        assert path.is_file(), f"Missing {path}"
        content = path.read_text(encoding="utf-8")
        assert "std.SecureMap" in content, f"{filename} must use std.SecureMap"
        assert not unseeded_std_map_re.search(content), f"{filename} must not use unseeded std.Map"
        assert not unseeded_map_new_re.search(content), f"{filename} must not use unseeded Map.new"


# ---------------------------------------------------------------------------
# 2. Live Blood compiler, lint, test, and negative-compile contract tests
# ---------------------------------------------------------------------------


def test_federation_blood_check_lint_and_tests(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    cache_db = tmp_path / "blood_cache.db"
    try:
        check_res = _run_blood(blood_bin, ["check"], FEDERATION_DIR, cache_db)
        assert check_res.returncode == 0, (
            f"blood check failed (rc={check_res.returncode}):\n"
            f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
        )

        lint_res = _run_blood(blood_bin, ["lint"], FEDERATION_DIR, cache_db)
        lint_combined = lint_res.stdout + "\n" + lint_res.stderr
        assert lint_res.returncode == 0, (
            f"blood lint failed (rc={lint_res.returncode}):\n{lint_combined}"
        )
        assert "0 lint findings" in lint_combined, (
            f"Expected '0 lint findings' in blood lint output:\n{lint_combined}"
        )

        test_res = _run_blood(blood_bin, ["test", "--show-output"], FEDERATION_DIR, cache_db)
        test_combined = test_res.stdout + "\n" + test_res.stderr
        assert test_res.returncode == 0, (
            f"blood test failed (rc={test_res.returncode}):\n{test_combined}"
        )
        assert "failed=0" in test_combined, (
            f"Expected 'failed=0' in blood test output:\n{test_combined}"
        )
    finally:
        _prune_cache(blood_bin, FEDERATION_DIR, cache_db)


def _stage_negative_compile_workspace(tmp_path: Path, neg_dir: Path) -> Path:
    """Stage an isolated Blood workspace combining federation + one negative-compile package."""
    ws = tmp_path / "ws"
    fed_dst = ws / "federation"
    neg_dst = ws / "negative_compile" / neg_dir.name
    shutil.copytree(FEDERATION_DIR, fed_dst)
    shutil.copytree(neg_dir, neg_dst)
    lock_src = FEDERATION_DIR / "package.lock"
    if lock_src.is_file():
        shutil.copy2(lock_src, ws / "package.lock")
    (ws / "workspace.blood").write_text(
        f'Workspace {{ members: ["federation", "negative_compile/{neg_dir.name}"] }}\n',
        encoding="utf-8",
    )
    return neg_dst


def test_negative_compile_missing_effect_rejected(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    neg_cwd = _stage_negative_compile_workspace(tmp_path, NEG_MISSING_EFFECT_DIR)
    cache_db = tmp_path / "blood_cache.db"
    try:
        res = _run_blood(blood_bin, ["check"], neg_cwd, cache_db)
        combined = res.stdout + "\n" + res.stderr
        assert res.returncode != 0, (
            f"Expected blood check to reject missing FederationConsent effect, "
            f"but exited 0:\n{combined}"
        )
        assert "rejected service_wiring" in combined, (
            f"Expected 'rejected service_wiring' diagnostic for missing_effect:\n{combined}"
        )
        assert "fractalpus_mcp_federation.FederationConsent" in combined, (
            f"Expected missing 'fractalpus_mcp_federation.FederationConsent' in diagnostic:\n{combined}"
        )
    finally:
        _prune_cache(blood_bin, neg_cwd, cache_db)


def test_negative_compile_forged_token_rejected(tmp_path: Path) -> None:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    neg_cwd = _stage_negative_compile_workspace(tmp_path, NEG_FORGED_TOKEN_DIR)
    cache_db = tmp_path / "blood_cache.db"
    try:
        res = _run_blood(blood_bin, ["check"], neg_cwd, cache_db)
        combined = res.stdout + "\n" + res.stderr
        assert res.returncode != 0, (
            f"Expected blood check to reject forged ConsentToken construction, "
            f"but exited 0:\n{combined}"
        )
        assert "rejected privacy_violation" in combined, (
            f"Expected 'rejected privacy_violation' diagnostic for forged_token:\n{combined}"
        )
        assert "priv struct literal is sealed" in combined, (
            f"Expected sealed priv struct diagnostic for forged_token:\n{combined}"
        )
    finally:
        _prune_cache(blood_bin, neg_cwd, cache_db)
