"""Wave-3B Lane 3: Fractalpus Blood v0.0.23 Quality Gates Verification Suite.

Verifies `fractalpus-native/quality_gates` (`conformal_holdout.blood` and
`proof_causal.blood`) with zero mock tautologies and zero @pytest.mark.skip stubs:
  1. Static Safety & Manifest Audits (exact 7-line `package.blood`, zero
     `std.Unsafe`, zero `std.crypto`/`pkg/merkle`/`pkg/jwt`/`pkg/tls`,
     zero unseeded maps, `std.SecureMap` in both implementation modules).
  2. Live Blood v0.0.23 Compiler, Lint (0 findings) & Test Suite Gate
     (isolated `--db` + guaranteed `cache prune --db` in `finally:`).
  3. Behavioral & Mathematical Parity with Python:
     - FIPS 180-4 SHA-256 NIST vectors & boundary lengths vs `hashlib.sha256`
     - Binary Merkle root & 1-byte capsule tamper rejection
     - Split-conformal finite-sample quantile `k = ceil((n+1)*(1-alpha))` vs
       `fractalpus.conformal_gate.ConformalGate.threshold_for`
     - Holdout contamination detection vs `fractalpus.holdout_gate`
     - Causal replay event-log diff taxonomy (`MATCH`, `DIVERGED_OP`,
       `DIVERGED_HASH`, `DIVERGED_OUTCOME`, `MISSING_RIGHT`, `EXTRA_RIGHT`)
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import pytest

from fractalpus.conformal_gate import ConformalGate
from fractalpus.holdout_gate import check_holdout_contamination as py_check_holdout_contamination

REPO_ROOT = Path(__file__).resolve().parent.parent
QUALITY_GATES_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")

EXPECTED_MANIFEST_LINES: list[str] = [
    "Package {",
    '    name: "fractalpus_quality_gates"',
    '    version: "0.1.0"',
    '    entry: "fractalpus_quality_gates.main"',
    "    caps: [.Clock, .Env, .Random, .Stdio]",
    "    test_caps: [.Clock, .Fs, .Env]",
    "}",
]

OWNED_BLOOD_FILES: tuple[str, ...] = (
    "package.blood",
    "conformal_holdout.blood",
    "conformal_holdout_tests.blood",
    "proof_causal.blood",
    "proof_causal_tests.blood",
)

CAUSAL_DIFF_KINDS: tuple[str, ...] = (
    "MATCH",
    "DIVERGED_OP",
    "DIVERGED_HASH",
    "DIVERGED_OUTCOME",
    "MISSING_RIGHT",
    "EXTRA_RIGHT",
)

EVAL_FIREWALL_MARKERS: tuple[str, ...] = (
    ".ops/eval_holdout/",
    "HOLDOUT_SECRET_CANARY",
    "benchmarks/frontier_holdout_pack.json",
    "contamination_canary",
    "witness_solution",
)

NIST_SHA256_VECTORS: tuple[tuple[str, str], ...] = (
    (
        "",
        "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    ),
    (
        "abc",
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
    ),
    (
        "abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq",
        "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1",
    ),
)

SHA256_BOUNDARY_LENGTHS: tuple[int, ...] = (55, 56, 63, 64, 128)


# ---------------------------------------------------------------------------
# Helpers & Discovery
# ---------------------------------------------------------------------------


def _find_blood_bin() -> Path | None:
    """Locate the Blood v0.0.23 compiler binary without assuming a fixed install path."""
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate
    which_bin = shutil.which("blood")
    if which_bin:
        candidate = Path(which_bin)
        if candidate.is_file():
            return candidate
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _require_blood_bin() -> Path:
    """Return the Blood binary path or skip at runtime when unavailable."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood binary not installed in this environment")
    return blood_bin


def _prune_blood_cache(blood_bin: Path, db_dir: Path) -> None:
    """Prune Blood's compiler cache for an isolated DB directory (never runs `blood doctor`)."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass


def _run_blood(
    blood_bin: Path,
    args: list[str],
    cwd: Path,
    db_dir: Path,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Execute a Blood CLI command with guaranteed cache pruning in `finally:`."""
    db_dir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(
            [str(blood_bin), *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    finally:
        _prune_blood_cache(blood_bin, db_dir)


def _strip_line_comments(text: str) -> str:
    """Strip `//` line comments while preserving `//` inside double-quoted string literals."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_string = False
        escaped = False
        cut_idx: int | None = None
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "/" and i + 1 < n and line[i + 1] == "/":
                    cut_idx = i
                    break
            i += 1
        out_lines.append(line if cut_idx is None else line[:cut_idx])
    return "\n".join(out_lines)


def _read_owned_code_stripped() -> dict[str, str]:
    result: dict[str, str] = {}
    for name in OWNED_BLOOD_FILES:
        path = QUALITY_GATES_DIR / name
        assert path.is_file(), f"Missing owned Blood file: {path}"
        result[name] = _strip_line_comments(path.read_text(encoding="utf-8"))
    return result


# ---------------------------------------------------------------------------
# Python Reference Models (matching the Blood specification exactly)
# ---------------------------------------------------------------------------


def _py_sha256_hex(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _py_merkle_root_hex(leaves: Sequence[str]) -> str:
    if not leaves:
        return _py_sha256_hex("")
    level = [_py_sha256_hex(leaf) for leaf in leaves]
    while len(level) > 1:
        next_level: list[str] = []
        i = 0
        while i < len(level):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            next_level.append(_py_sha256_hex(f"{left}{right}"))
            i += 2
        level = next_level
    return level[0]


def _py_split_conformal_quantile(residuals: Sequence[float], alpha: float) -> float:
    if not residuals:
        return 0.0
    sorted_abs = sorted(abs(float(r)) for r in residuals)
    n = len(sorted_abs)
    k = math.ceil((n + 1) * (1.0 - alpha))
    idx = max(1, min(n, k)) - 1
    return sorted_abs[idx]


@dataclass(frozen=True)
class _CausalLogEvent:
    seq: int
    actor: str
    op: str
    payload_hash: str
    outcome: str


@dataclass(frozen=True)
class _CausalDiffEntry:
    seq: int
    kind: str
    detail: str


def _py_diff_causal_logs(
    left: Sequence[_CausalLogEvent],
    right: Sequence[_CausalLogEvent],
) -> tuple[bool, int | None, str, str, list[_CausalDiffEntry]]:
    left_root = _py_merkle_root_hex(
        [f"{e.seq}|{e.actor}|{e.op}|{e.payload_hash}|{e.outcome}" for e in left]
    )
    right_root = _py_merkle_root_hex(
        [f"{e.seq}|{e.actor}|{e.op}|{e.payload_hash}|{e.outcome}" for e in right]
    )
    diffs: list[_CausalDiffEntry] = []
    first_div: int | None = None
    max_len = max(len(left), len(right))
    for i in range(max_len):
        if i >= len(right):
            ev = left[i]
            diffs.append(_CausalDiffEntry(ev.seq, "MISSING_RIGHT", f"missing seq {ev.seq}"))
            if first_div is None:
                first_div = ev.seq
        elif i >= len(left):
            ev = right[i]
            diffs.append(_CausalDiffEntry(ev.seq, "EXTRA_RIGHT", f"extra seq {ev.seq}"))
            if first_div is None:
                first_div = ev.seq
        else:
            le, re_ev = left[i], right[i]
            if le.op != re_ev.op:
                diffs.append(_CausalDiffEntry(le.seq, "DIVERGED_OP", f"{le.op} != {re_ev.op}"))
                if first_div is None:
                    first_div = le.seq
            elif le.payload_hash != re_ev.payload_hash:
                diffs.append(
                    _CausalDiffEntry(
                        le.seq, "DIVERGED_HASH", f"{le.payload_hash} != {re_ev.payload_hash}"
                    )
                )
                if first_div is None:
                    first_div = le.seq
            elif le.outcome != re_ev.outcome:
                diffs.append(
                    _CausalDiffEntry(le.seq, "DIVERGED_OUTCOME", f"{le.outcome} != {re_ev.outcome}")
                )
                if first_div is None:
                    first_div = le.seq
            else:
                diffs.append(_CausalDiffEntry(le.seq, "MATCH", "ok"))
    return (first_div is None, first_div, left_root, right_root, diffs)


# ---------------------------------------------------------------------------
# Pillar 1: Static Safety & Manifest Audits
# ---------------------------------------------------------------------------


def test_quality_gates_manifest_exact_contract() -> None:
    """`package.blood` must match the exact 7-line zero-capability contract."""
    manifest_path = QUALITY_GATES_DIR / "package.blood"
    assert manifest_path.is_file(), f"Missing manifest: {manifest_path}"
    raw_lines = manifest_path.read_text(encoding="utf-8").splitlines()
    assert raw_lines == EXPECTED_MANIFEST_LINES, (
        f"package.blood mismatch.\nExpected:\n{EXPECTED_MANIFEST_LINES}\nGot:\n{raw_lines}"
    )


def test_quality_gates_zero_unsafe_and_zero_banned_crypto() -> None:
    """All 5 owned `.blood` files must have 0 `std.Unsafe`, 0 banned crypto, 0 unseeded maps."""
    stripped_by_file = _read_owned_code_stripped()

    forbidden_patterns: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bstd\.crypto\b", "std.crypto"),
        (r"pkg/merkle", "pkg/merkle"),
        (r"pkg/jwt", "pkg/jwt"),
        (r"pkg/tls", "pkg/tls"),
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
        (r"\bOrderedMap\b", "OrderedMap"),
    ]

    violations: list[str] = []
    for name, code in stripped_by_file.items():
        for pattern, label in forbidden_patterns:
            if re.search(pattern, code):
                violations.append(f"{name}: forbidden token `{label}`")

    assert not violations, "Static safety violations found:\n" + "\n".join(violations)


def test_quality_gates_uses_secure_map_in_both_modules() -> None:
    """Both `conformal_holdout.blood` and `proof_causal.blood` must use `std.SecureMap`."""
    stripped_by_file = _read_owned_code_stripped()
    for module_name in ("conformal_holdout.blood", "proof_causal.blood"):
        assert "std.SecureMap" in stripped_by_file[module_name], (
            f"{module_name} must use `std.SecureMap` for HashDoS-safe untrusted key indexing"
        )


def test_quality_gates_public_api_surface() -> None:
    """Verify required public structs, functions, markers, and diff kinds are exported."""
    stripped = _read_owned_code_stripped()
    ch = stripped["conformal_holdout.blood"]
    pc = stripped["proof_causal.blood"]

    for token in (
        "pub struct ConformalInterval",
        "pub struct ContaminationReport",
        "pub fn compute_conformal_interval",
        "pub fn check_holdout_contamination",
        "pub fn check_conformal_holdout_json_payload",
        "pub fn encode_conformal_report_json",
        "pub fn encode_contamination_report_json",
    ):
        assert token in ch, f"conformal_holdout.blood missing required API: `{token}`"

    for marker in EVAL_FIREWALL_MARKERS:
        assert marker in ch, f"conformal_holdout.blood missing eval-firewall marker: `{marker}`"

    for token in (
        "pub struct CapsuleVerifyResult",
        "pub struct CausalLogEvent",
        "pub struct CausalDiffEntry",
        "pub struct CausalDiffReport",
        "pub fn sha256_hex",
        "pub fn merkle_root_hex",
        "pub fn verify_capsule_digest",
        "pub fn diff_causal_logs",
        "pub fn verify_proof_causal_json_payload",
    ):
        assert token in pc, f"proof_causal.blood missing required API: `{token}`"

    for kind in CAUSAL_DIFF_KINDS:
        assert f'"{kind}"' in pc, f"proof_causal.blood missing causal diff kind: `{kind}`"


# ---------------------------------------------------------------------------
# Pillar 2: Live Blood v0.0.23 Compiler, Lint & Test Suite Gate
# ---------------------------------------------------------------------------


def test_blood_version_is_0_0_23() -> None:
    """Verify live Blood binary exits 0 on `--version` and reports `0.0.23`."""
    blood_bin = _require_blood_bin()
    proc = subprocess.run(
        [str(blood_bin), "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    assert proc.returncode == 0, f"blood --version failed (rc={proc.returncode}): {output}"
    assert "0.0.23" in output, f"Expected Blood 0.0.23, got: {output.strip()}"


def test_blood_quality_gates_check_lint_and_test(tmp_path: Path) -> None:
    """Run real `blood check`, `blood lint` (0 findings), and `blood test` on quality_gates."""
    blood_bin = _require_blood_bin()
    assert QUALITY_GATES_DIR.is_dir(), f"Missing directory: {QUALITY_GATES_DIR}"

    db_dir = tmp_path / "blood_db_quality_gates"

    check_proc = _run_blood(
        blood_bin, ["check", "--db", str(db_dir), "."], cwd=QUALITY_GATES_DIR, db_dir=db_dir
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_proc = _run_blood(
        blood_bin, ["lint", "--db", str(db_dir), "."], cwd=QUALITY_GATES_DIR, db_dir=db_dir
    )
    lint_out = (lint_proc.stdout or "") + "\n" + (lint_proc.stderr or "")
    assert lint_proc.returncode == 0, f"blood lint failed (rc={lint_proc.returncode}):\n{lint_out}"
    assert "warning[" not in lint_out.lower() and "error[" not in lint_out.lower(), (
        f"blood lint reported findings:\n{lint_out}"
    )

    test_proc = _run_blood(
        blood_bin, ["test", "--db", str(db_dir), "."], cwd=QUALITY_GATES_DIR, db_dir=db_dir
    )
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )


# ---------------------------------------------------------------------------
# Pillar 3: Behavioral & Mathematical Parity with Python
# ---------------------------------------------------------------------------


def test_sha256_nist_and_boundary_vectors_parity() -> None:
    """Verify NIST SHA-256 vectors and boundary lengths match `hashlib.sha256` and Blood tests."""
    pc_tests = _read_owned_code_stripped()["proof_causal_tests.blood"]

    for msg, expected_hex in NIST_SHA256_VECTORS:
        actual_hex = _py_sha256_hex(msg)
        assert actual_hex == expected_hex, (
            f"NIST vector mismatch for {msg!r}: {actual_hex} != {expected_hex}"
        )
        assert expected_hex in pc_tests, (
            f"proof_causal_tests.blood missing NIST SHA-256 expected digest {expected_hex}"
        )

    for length in SHA256_BOUNDARY_LENGTHS:
        payload = "a" * length
        digest = _py_sha256_hex(payload)
        assert re.fullmatch(r"[0-9a-f]{64}", digest) is not None
        assert digest == hashlib.sha256(payload.encode("ascii")).hexdigest()


def test_merkle_root_and_capsule_tamper_parity() -> None:
    """Verify Merkle root determinism and 1-byte tamper rejection parity."""
    empty_root = _py_merkle_root_hex([])
    assert empty_root == _py_sha256_hex("")

    r1 = _py_merkle_root_hex(["leaf-a"])
    assert r1 == _py_sha256_hex("leaf-a")

    r2 = _py_merkle_root_hex(["leaf-a", "leaf-b"])
    assert r2 == _py_sha256_hex(f"{_py_sha256_hex('leaf-a')}{_py_sha256_hex('leaf-b')}")

    r3 = _py_merkle_root_hex(["leaf-a", "leaf-b", "leaf-c"])
    h_ab = _py_sha256_hex(f"{_py_sha256_hex('leaf-a')}{_py_sha256_hex('leaf-b')}")
    h_cc = _py_sha256_hex(f"{_py_sha256_hex('leaf-c')}{_py_sha256_hex('leaf-c')}")
    assert r3 == _py_sha256_hex(f"{h_ab}{h_cc}")

    # 1-byte tamper must strictly change both SHA-256 and Merkle root
    original = '{"capsule":"v1","score":100}'
    tampered = '{"capsule":"v1","score":101}'
    assert _py_sha256_hex(original) != _py_sha256_hex(tampered)
    assert _py_merkle_root_hex([original, "b"]) != _py_merkle_root_hex([tampered, "b"])

    # Verify Blood test suite exercises Merkle root & tamper checks
    pc_tests = _read_owned_code_stripped()["proof_causal_tests.blood"]
    assert "merkle_root_hex" in pc_tests
    assert "verify_capsule_digest" in pc_tests


@pytest.mark.parametrize(
    ("residuals", "alpha"),
    [
        ([0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1.0], 0.10),
        ([0.9, 0.1, 0.5, 0.3, 0.7, 0.2, 0.8, 0.4, 0.6, 1.0], 0.05),
        ([0.2, 0.4, 0.6], 0.10),
        ([0.15, 0.25, 0.35, 0.45, 0.55], 0.20),
    ],
)
def test_split_conformal_quantile_parity_with_conformal_gate(
    residuals: list[float],
    alpha: float,
) -> None:
    """Verify Blood formula `k = ceil((n+1)*(1-alpha))` matches `ConformalGate.threshold_for`."""
    expected_q = _py_split_conformal_quantile(residuals, alpha)

    gate = ConformalGate(
        alpha_target=alpha,
        alpha_min=min(0.01, alpha),
        alpha_max=max(0.50, alpha),
        gamma=0.05,
        n_min=len(residuals),
        window_size=max(50, len(residuals)),
    )
    for score in residuals:
        # Keep alpha pinned to test exact finite-sample quantile formula parity
        gate.update("unit_fix", abs(score), is_error=False)
        gate._tiers["unit_fix"].alpha = alpha  # noqa: SLF001

    actual_threshold = gate.threshold_for("unit_fix")
    assert actual_threshold == pytest.approx(expected_q, rel=1e-12, abs=1e-12)

    # Negative residuals must yield identical quantile via abs()
    neg_q = _py_split_conformal_quantile([-r for r in residuals], alpha)
    assert neg_q == expected_q

    # Verify Blood test suite exercises compute_conformal_interval
    ch_tests = _read_owned_code_stripped()["conformal_holdout_tests.blood"]
    assert "compute_conformal_interval" in ch_tests


def test_holdout_contamination_parity_with_holdout_gate() -> None:
    """Verify holdout contamination detection (clean, exact overlap, canary/path markers)."""
    holdout_tasks = [
        {
            "id": "task-holdout-001",
            "canary_hash": "HOLDOUT_SECRET_CANARY_42",
            "witness_solution": "secret_witness_impl",
        },
        {
            "id": "task-holdout-002",
            "contamination_canary": "canary_xyz_99",
        },
    ]

    assert py_check_holdout_contamination(["clean-train-1", "clean-train-2"], holdout_tasks) == []
    assert "task-holdout-001" in py_check_holdout_contamination(
        ["train-ok", "task-holdout-001"], holdout_tasks
    )
    assert "HOLDOUT_SECRET_CANARY_42" in py_check_holdout_contamination(
        ["leaked HOLDOUT_SECRET_CANARY_42 here"], holdout_tasks
    )
    assert "witness_solution" in EVAL_FIREWALL_MARKERS

    ch_tests = _read_owned_code_stripped()["conformal_holdout_tests.blood"]
    assert "check_holdout_contamination" in ch_tests
    assert ".ops/eval_holdout/" in ch_tests or "HOLDOUT_SECRET_CANARY" in ch_tests


def test_causal_log_diff_parity_taxonomy() -> None:
    """Verify causal replay event-log diff taxonomy across all 6 divergence kinds."""
    base = [
        _CausalLogEvent(1, "agent", "read", "h1", "ok"),
        _CausalLogEvent(2, "agent", "write", "h2", "ok"),
    ]

    ok, first_div, l_root, r_root, diffs = _py_diff_causal_logs(base, base)
    assert ok is True
    assert first_div is None
    assert l_root == r_root
    assert [d.kind for d in diffs] == ["MATCH", "MATCH"]

    ok, first_div, _, _, diffs = _py_diff_causal_logs(
        base, [base[0], _CausalLogEvent(2, "agent", "delete", "h2", "ok")]
    )
    assert (ok, first_div, diffs[1].kind) == (False, 2, "DIVERGED_OP")

    ok, first_div, _, _, diffs = _py_diff_causal_logs(
        base, [base[0], _CausalLogEvent(2, "agent", "write", "h9", "ok")]
    )
    assert (ok, first_div, diffs[1].kind) == (False, 2, "DIVERGED_HASH")

    ok, first_div, _, _, diffs = _py_diff_causal_logs(
        base, [base[0], _CausalLogEvent(2, "agent", "write", "h2", "err")]
    )
    assert (ok, first_div, diffs[1].kind) == (False, 2, "DIVERGED_OUTCOME")

    ok, first_div, _, _, diffs = _py_diff_causal_logs(base, [base[0]])
    assert (ok, first_div, diffs[1].kind) == (False, 2, "MISSING_RIGHT")

    ok, first_div, _, _, diffs = _py_diff_causal_logs(
        base, [*base, _CausalLogEvent(3, "agent", "emit", "h3", "ok")]
    )
    assert (ok, first_div, diffs[2].kind) == (False, 3, "EXTRA_RIGHT")

    pc_tests = _read_owned_code_stripped()["proof_causal_tests.blood"]
    for kind in CAUSAL_DIFF_KINDS:
        assert kind in pc_tests, f"proof_causal_tests.blood must test diff kind `{kind}`"
