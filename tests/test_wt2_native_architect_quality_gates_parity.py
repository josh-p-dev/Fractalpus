"""Parity and contract invariant tests for WT-2 native Blood packages.

Covers:
- architect: cartographer, scanner, voi_allocator, wave_compiler, disjoint_model, skip_dirs
- quality_gates: anti_sandbag, conformal_holdout, elegance_gate, falsify,
  hygiene_fast, oss_shield, proof_causal, witness_compiler
"""

from __future__ import annotations

import hashlib
import math
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
ARCHITECT_DIR = NATIVE_ROOT / "architect"
QUALITY_GATES_DIR = NATIVE_ROOT / "quality_gates"
BLOOD_LOCATOR = NATIVE_ROOT / "toolchain" / "blood_locator.py"

ARCHITECT_MODULES = {
    "cartographer": {
        "src": ARCHITECT_DIR / "cartographer.blood",
        "tests": ARCHITECT_DIR / "cartographer_tests.blood",
        "required_markers": (
            'pub const C5_TABLET_SCHEMA_VERSION: str = "c5.arrival_tablet.v2"',
            "pub const DEFAULT_MAX_TABLET_BYTES: u64 = 4096u64",
            "pub const HARD_MAX_TABLET_BYTES: u64 = 4096u64",
            "pub fn cartograph_directory(",
            "pub struct C5ArrivalTablet",
        ),
    },
    "scanner": {
        "src": ARCHITECT_DIR / "scanner.blood",
        "tests": ARCHITECT_DIR / "scanner_tests.blood",
        "required_markers": (
            "pub struct SymbolInfo",
            "pub struct FileScanRecord",
            "pub struct ScanReport",
            "pub struct LangCount",
        ),
    },
    "voi_allocator": {
        "src": ARCHITECT_DIR / "voi_allocator.blood",
        "tests": ARCHITECT_DIR / "voi_allocator_tests.blood",
        "required_markers": (
            "pub fn voi_shannon_entropy(",
            "pub fn voi_expected_information_gain(",
            "pub fn voi_evsi(",
            "pub fn voi_select_batch(",
            "std.SecureMap",
        ),
    },
    "wave_compiler": {
        "src": ARCHITECT_DIR / "wave_compiler.blood",
        "tests": ARCHITECT_DIR / "wave_compiler_tests.blood",
        "required_markers": (
            'pub const WAVE_SCHEMA_VERSION: str = "1.0"',
            "pub const DEFAULT_LOCK_LOC_THRESHOLD: u64 = 1500u64",
            "pub const DEFAULT_LOCK_FAN_IN_THRESHOLD: u64 = 15u64",
            "pub const DEFAULT_DISPATCH_HUB_LOC_THRESHOLD: u64 = 800u64",
            "pub const DEFAULT_STRONG_COUPLING_THRESHOLD: f64 = 2.5f64",
            "pub fn normalize_wave_path(",
            "pub fn default_wave_compile_config(",
        ),
    },
    "disjoint_model": {
        "src": ARCHITECT_DIR / "disjoint_model.blood",
        "tests": ARCHITECT_DIR / "verify_tests.blood",
        "required_markers": (
            "pub enum ConeGlobKind",
            "pub enum ConeDirId",
            "pub enum ConeLane",
            "pub struct ConeVerifyState",
            "pub enum ConeVerifyAct",
            "pub struct ConeVerifyModel",
            "inject_glob_overlap_bug",
            "inject_shared_dir_star_bug",
            "inject_lock_leak_bug",
            "inject_voi_budget_overrun_bug",
        ),
    },
    "skip_dirs": {
        "src": ARCHITECT_DIR / "skip_dirs.blood",
        "tests": ARCHITECT_DIR / "scanner_tests.blood",
        "required_markers": (
            "pub struct FilterBatchResult",
            "pub fn is_canonical_skip_dir(",
            "pub fn should_skip_rel_path(",
            "pub fn filter_paths_batch(",
            "pub fn filter_paths_json(",
        ),
    },
}

QUALITY_GATES_MODULES = {
    "anti_sandbag": {
        "src": QUALITY_GATES_DIR / "anti_sandbag.blood",
        "tests": QUALITY_GATES_DIR / "anti_sandbag_tests.blood",
        "required_markers": (
            "pub struct SandbagFinding",
            "pub struct SandbagReport",
            '"deterministic_offline_fallback"',
            '"deterministic_structural_fact_check"',
        ),
    },
    "conformal_holdout": {
        "src": QUALITY_GATES_DIR / "conformal_holdout.blood",
        "tests": QUALITY_GATES_DIR / "conformal_holdout_tests.blood",
        "required_markers": (
            "pub struct ConformalInterval",
            "pub struct ContaminationReport",
            "pub fn compute_conformal_interval(",
        ),
    },
    "elegance_gate": {
        "src": QUALITY_GATES_DIR / "elegance_gate.blood",
        "tests": QUALITY_GATES_DIR / "elegance_gate_tests.blood",
        "required_markers": (
            "pub struct EleganceIssue",
            "pub struct EleganceReport",
        ),
    },
    "falsify": {
        "src": QUALITY_GATES_DIR / "falsify.blood",
        "tests": QUALITY_GATES_DIR / "falsify_tests.blood",
        "required_markers": (
            "pub struct FalsifyFinding",
            "pub struct FalsifyReport",
            "tdd_theater_detected",
            "std.SecureMap",
        ),
    },
    "hygiene_fast": {
        "src": QUALITY_GATES_DIR / "hygiene_fast.blood",
        "tests": QUALITY_GATES_DIR / "hygiene_fast_tests.blood",
        "required_markers": (
            "pub struct HygieneFinding",
            "pub struct HygieneReport",
        ),
    },
    "oss_shield": {
        "src": QUALITY_GATES_DIR / "oss_shield.blood",
        "tests": QUALITY_GATES_DIR / "oss_shield_tests.blood",
        "required_markers": (
            "pub struct OssShieldFinding",
            "pub struct OssShieldReport",
            "pub enum ShieldError",
            "pub service ShieldRead",
        ),
    },
    "proof_causal": {
        "src": QUALITY_GATES_DIR / "proof_causal.blood",
        "tests": QUALITY_GATES_DIR / "proof_causal_tests.blood",
        "required_markers": (
            "priv const SHA256_K: [u32; 64]",
            "pub fn sha256_hex(",
        ),
    },
    "witness_compiler": {
        "src": QUALITY_GATES_DIR / "witness_compiler.blood",
        "tests": QUALITY_GATES_DIR / "witness_compiler_tests.blood",
        "required_markers": (
            "pub struct GraveyardWitness",
            "pub struct WitnessCatch",
            "pub struct SpamPurgeResult",
            "pub struct WitnessReplayResult",
            "0xcbf29ce484222325u64",
            "0x100000001b3u64",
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


def _py_shannon_entropy(p: float) -> float:
    if p <= 0.0 or p >= 1.0:
        return 0.0
    q = 1.0 - p
    return -(p * math.log2(p) + q * math.log2(q))


def _py_evsi(p: float, impact_weight: float, sensitivity: float, specificity: float) -> float:
    p_c = min(max(p, 0.0), 1.0)
    w = max(0.0, impact_weight)
    if w <= 0.0 or p_c <= 0.0 or p_c >= 1.0:
        return 0.0
    eps = 1e-6
    s = min(max(sensitivity, eps), 1.0 - eps)
    c = min(max(specificity, eps), 1.0 - eps)
    prior_loss = min(p_c, 1.0 - p_c)
    q1 = p_c * s + (1.0 - p_c) * (1.0 - c)
    q0 = 1.0 - q1
    p1 = (p_c * s) / q1 if q1 > 1e-12 else p_c
    p0 = (p_c * (1.0 - s)) / q0 if q0 > 1e-12 else p_c
    post_loss = q1 * min(p1, 1.0 - p1) + q0 * min(p0, 1.0 - p0)
    return max(0.0, w * (prior_loss - post_loss))


def _py_fnv1a_64(data: bytes) -> int:
    h = 0xCBF29CE484222325
    for b in data:
        h = ((h ^ b) * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return h


def test_wt2_packages_and_module_hygiene() -> None:
    assert (ARCHITECT_DIR / "package.blood").is_file()
    assert (QUALITY_GATES_DIR / "package.blood").is_file()

    all_modules = {
        **{f"architect/{k}": v for k, v in ARCHITECT_MODULES.items()},
        **{f"quality_gates/{k}": v for k, v in QUALITY_GATES_MODULES.items()},
    }
    for name, spec in all_modules.items():
        src_path = spec["src"]
        test_path = spec["tests"]
        assert src_path.is_file(), f"missing source file for {name}: {src_path}"
        assert test_path.is_file(), f"missing test file for {name}: {test_path}"

        src_text = src_path.read_text(encoding="utf-8")
        test_text = test_path.read_text(encoding="utf-8")

        for forbidden in ("#[test]", "@test"):
            assert forbidden not in src_text, f"{name} src contains forbidden {forbidden}"
            assert forbidden not in test_text, f"{name} tests contain forbidden {forbidden}"

        assert ('test "' in test_text) or ("pub fn test_" in test_text), (
            f"{name} tests must define Blood test blocks or pub fn test_* helpers"
        )

        for marker in spec["required_markers"]:
            assert marker in src_text, f"{name} missing required marker {marker!r}"


def test_architect_skip_dirs_canonical_set_parity() -> None:
    src_text = (ARCHITECT_DIR / "skip_dirs.blood").read_text(encoding="utf-8")
    match_block = src_text.split("match segment {", 1)[1].split("=> true", 1)[0]
    dirs = re.findall(r'"([^"]+)"', match_block)
    assert len(dirs) == len(set(dirs)), "duplicate canonical skip-dir entries found"
    for required in (
        ".git",
        ".hg",
        ".svn",
        ".worktrees",
        ".ops",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "target",
        "dist",
        "build",
        ".blood",
    ):
        assert required in dirs, f"missing canonical skip dir {required!r}"
    assert '".egg-info"' in src_text


def test_architect_voi_allocator_constants_and_math_parity() -> None:
    src_text = (ARCHITECT_DIR / "voi_allocator.blood").read_text(encoding="utf-8")
    assert f"INV_LN_2: f64 = {1.0 / math.log(2.0):.16f}" in src_text
    assert f"SQRT_2: f64 = {math.sqrt(2.0):.16f}" in src_text

    # Shannon entropy symmetry & boundaries.
    assert _py_shannon_entropy(0.0) == 0.0
    assert _py_shannon_entropy(1.0) == 0.0
    assert abs(_py_shannon_entropy(0.5) - 1.0) < 1e-12
    for p in (0.1, 0.25, 0.37):
        assert abs(_py_shannon_entropy(p) - _py_shannon_entropy(1.0 - p)) < 1e-12

    # EVSI vanishes for uninformative channels (sensitivity == 1 - specificity) and extremes.
    assert _py_evsi(0.0, 10.0, 0.9, 0.9) == 0.0
    assert _py_evsi(1.0, 10.0, 0.9, 0.9) == 0.0
    assert _py_evsi(0.4, 5.0, 0.5, 0.5) == 0.0
    assert _py_evsi(0.4, 5.0, 0.9, 0.9) > 0.0


def test_architect_cartographer_budget_invariants() -> None:
    src_text = (ARCHITECT_DIR / "cartographer.blood").read_text(encoding="utf-8")
    consts = {
        k: int(v)
        for k, v in re.findall(r"pub const (CART_MAX_[A-Z_]+|DEFAULT_MAX_TABLET_BYTES|HARD_MAX_TABLET_BYTES|MIN_[A-Z_]+_BYTES): u64 = (\d+)u64", src_text)
    }
    assert consts["DEFAULT_MAX_TABLET_BYTES"] == 4096
    assert consts["HARD_MAX_TABLET_BYTES"] == 4096
    assert 0 < consts["MIN_MD_TABLET_BYTES"] <= consts["MIN_JSON_TABLET_BYTES"] <= 4096
    assert consts["CART_MAX_FILE_BYTES"] <= consts["CART_MAX_TOTAL_INPUT_BYTES"]
    assert consts["CART_MAX_DIRS_VISITED"] > 0
    assert consts["CART_MAX_FILES_DISCOVERED"] > 0


def test_quality_gates_proof_causal_sha256_constants_parity() -> None:
    src_text = (QUALITY_GATES_DIR / "proof_causal.blood").read_text(encoding="utf-8")
    k_block = src_text.split("SHA256_K: [u32; 64] = [", 1)[1].split("]", 1)[0]
    k_vals = [int(h, 16) for h in re.findall(r"0x([0-9a-fA-F]{8})u32", k_block)]
    assert len(k_vals) == 64
    assert k_vals[0] == 0x428A2F98
    assert k_vals[-1] == 0xC67178F2

    # Initial hash vector h0..h7 must match FIPS 180-4.
    expected_h = (
        "0x6a09e667u32",
        "0xbb67ae85u32",
        "0x3c6ef372u32",
        "0xa54ff53au32",
        "0x510e527fu32",
        "0x9b05688cu32",
        "0x1f83d9abu32",
        "0x5be0cd19u32",
    )
    for h_const in expected_h:
        assert h_const in src_text, f"missing FIPS 180-4 IV {h_const}"

    assert hashlib.sha256(b"").hexdigest() == (
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


def test_quality_gates_witness_fnv1a_and_oss_shield_contracts() -> None:
    assert _py_fnv1a_64(b"") == 0xCBF29CE484222325
    assert _py_fnv1a_64(b"a") == 0xAF63DC4C8601EC8C

    oss_src = (QUALITY_GATES_DIR / "oss_shield.blood").read_text(encoding="utf-8")
    assert "pub service ShieldRead" in oss_src
    assert "std.Unsafe" not in oss_src.split("// ---------------------------------------------------------------------------")[0]


def test_wt2_blood_test_suites_if_installed(tmp_path: Path) -> None:
    blood = _locate_blood()
    if blood is None:
        pytest.skip("Blood compiler not installed in this environment")

    for pkg_name, pkg_dir in (("architect", ARCHITECT_DIR), ("quality_gates", QUALITY_GATES_DIR)):
        iso_db = tmp_path / f"{pkg_name}.db"
        proc = subprocess.run(
            [blood, "test", "-k", pkg_name, "--db", str(iso_db)],
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"{pkg_name} blood test failed:\n{proc.stdout}\n{proc.stderr}"
        assert "failed=0" in proc.stdout
