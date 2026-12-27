"""Wave-3B Lane 3: Fractalpus Blood v0.0.23 Quality Gates Verification Suite.

Verifies `fractalpus-native/quality_gates` (`conformal_holdout.blood` and
`proof_causal.blood`) with zero mock tautologies and zero @pytest.mark.skip stubs:
  1. Static Safety & Manifest Audits (exact 7-line `package.blood`, zero
     `std.Unsafe`, zero `std.crypto`/`pkg/merkle`/`pkg/jwt`/`pkg/tls`,
     zero unseeded maps, `std.SecureMap` in both implementation modules).
  2. Behavioral & Mathematical Parity with Python:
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
import re
from pathlib import Path
from typing import Sequence

import pytest

from test_blood_3b_quality_gates_toolchain import release_binary as release_binary, run_gate

from fractalpus.conformal_gate import ConformalGate
from fractalpus.holdout_gate import check_holdout_contamination as py_check_holdout_contamination

REPO_ROOT = Path(__file__).resolve().parent.parent
QUALITY_GATES_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
EXPECTED_MANIFEST_LINES: list[str] = [
    "Package {",
    '    name: "fractalpus_quality_gates"',
    '    version: "0.1.0"',
    '    entry: "fractalpus_quality_gates.main"',
    "    caps: [.Clock, .Env, .Fs, .Random, .Stdio]",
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
    "DIVERGED_ACTOR",
    "DIVERGED_SEQ",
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
# Pillar 2: Behavioral & Mathematical Parity with Python
# ---------------------------------------------------------------------------


def test_sha256_nist_and_boundary_vectors_parity(release_binary: Path) -> None:
    vectors = list(NIST_SHA256_VECTORS)
    for length in SHA256_BOUNDARY_LENGTHS:
        payload = "a" * length
        vectors.append((payload, _py_sha256_hex(payload)))
    for payload, expected in vectors:
        report = run_gate(release_binary, "proof-causal", {
            "payload": payload, "expected_sha256": expected,
        })
        assert report["ok"] is True
        assert report["capsule"]["computed_sha256"] == expected


def test_merkle_root_and_capsule_tamper_parity(release_binary: Path) -> None:
    original = '{"capsule":"v1","score":100}'
    tampered = '{"capsule":"v1","score":101}'
    for leaves in [[original], [original, "b"], [original, "b", "c"]]:
        expected = _py_merkle_root_hex(leaves)
        evidence = {
            "payload": original, "expected_sha256": _py_sha256_hex(original),
            "leaves": leaves, "expected_merkle_root": expected,
        }
        result = run_gate(release_binary, "proof-causal", evidence)
        assert result["ok"] is True
        assert result["merkle"]["computed_root"] == expected
        evidence["payload"] = tampered
        leaves[0] = tampered
        result = run_gate(release_binary, "proof-causal", evidence)
        assert result["ok"] is False
        assert result["merkle"]["valid"] is False
        assert result["capsule"]["valid"] is False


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
    release_binary: Path,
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

    for scores in (residuals, [-r for r in residuals]):
        report = run_gate(release_binary, "conformal-holdout", {"residuals": scores, "alpha": alpha})
        assert report["conformal"]["quantile"] == pytest.approx(actual_threshold)


def test_holdout_contamination_parity_with_holdout_gate(release_binary: Path) -> None:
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

    for rows in (["clean-train-1", "clean-train-2"], ["train-ok", "task-holdout-001"],
                 ["leaked HOLDOUT_SECRET_CANARY_42 here"]):
        leaks = py_check_holdout_contamination(rows, holdout_tasks)
        report = run_gate(release_binary, "conformal-holdout", {
            "residuals": [0.1], "holdout_ids": [t["id"] for t in holdout_tasks], "train_ids": rows,
        })
        assert report["contamination"]["clean"] is (not leaks)


@pytest.mark.parametrize(
    ("change", "kind"),
    [
        ({}, "MATCH"),
        ({"actor": "other"}, "DIVERGED_ACTOR"),
        ({"seq": 3}, "DIVERGED_SEQ"),
        ({"op": "delete"}, "DIVERGED_OP"),
        ({"payload_hash": "h9"}, "DIVERGED_HASH"),
        ({"outcome": "err"}, "DIVERGED_OUTCOME"),
        (None, "MISSING_RIGHT"),
        ("extra", "EXTRA_RIGHT"),
    ],
)
def test_cli_causal_diff(release_binary: Path, change: dict | str | None, kind: str) -> None:
    first = dict(seq=1, actor="agent", op="read", payload_hash="h1", outcome="ok")
    second = dict(seq=2, actor="agent", op="write", payload_hash="h2", outcome="ok")
    right = [first]
    if change == "extra":
        right.extend([second, dict(second, seq=3)])
    elif change is not None:
        right.append({**second, **change})
    report = run_gate(release_binary, "proof-causal", {
        "left_events": [first, second], "right_events": right,
    })
    diff = report["causal_diff"]
    assert diff["diffs"][0]["kind"] == "MATCH"
    assert diff["diffs"][-1]["kind"] == kind
    assert report["ok"] is diff["identical"] is (kind == "MATCH")
    assert (diff["left_root"] == diff["right_root"]) is (kind == "MATCH")
    if kind != "MATCH":
        assert diff["first_divergence_seq"] == (3 if kind == "EXTRA_RIGHT" else 2)


@pytest.mark.parametrize("evidence", [
    {}, {"capsule_id": "only"}, {"payload": "no digest"}, {"expected_sha256": _py_sha256_hex("")},
    {"leaves": ["a"]}, {"expected_merkle_root": _py_sha256_hex("a")},
    {"leaves": [], "expected_merkle_root": _py_sha256_hex("")},
    {"left_events": []}, {"right_events": []}, {"left_events": [], "right_events": []},
    {"left_events": [{}], "right_events": [{}]},
    {"payload": "ok", "expected_sha256": _py_sha256_hex("ok"), "leaves": ["partial"]},
])
def test_cli_missing_or_incomplete_proof(release_binary: Path, evidence: dict) -> None:
    assert run_gate(release_binary, "proof-causal", evidence)["ok"] is False


@pytest.mark.parametrize("row", [
    r".ops\eval_holdout\case.json", r"benchmarks\frontier_holdout_pack.json",
    "c2VjcmV0", "prefix c2VjcmV0 suffix", "se%63ret",
])
def test_cli_encoded_holdout(release_binary: Path, row: str) -> None:
    report = run_gate(release_binary, "conformal-holdout", {
        "residuals": [0.1], "holdout_ids": ["secret"], "train_ids": [row],
    })
    assert report["contamination"]["clean"] is False
    assert report["contamination"]["contamination_rate"] == 1.0


@pytest.mark.parametrize(("rows", "count"), [
    (["h1 h2 h1 witness_solution"], 1),
    (["h1 h2 h1 witness_solution", "safe"], 1),
    (["h1 h2", "h1 h2"], 2),
])
def test_cli_contamination_per_row(release_binary: Path, rows: list[str], count: int) -> None:
    report = run_gate(release_binary, "conformal-holdout", {
        "residuals": [0.1], "holdout_ids": ["h1", "h2", "h2"], "train_ids": rows,
    })
    result = report["contamination"]
    assert result["leaked_count"] == count
    assert result["contamination_rate"] == pytest.approx(count / len(rows))
    assert 0.0 <= result["contamination_rate"] <= 1.0
    assert {"h1", "h2"} <= set(result["leaked_ids"])


@pytest.mark.parametrize("calibration", [{}, {"residuals": []}])
def test_cli_empty_calibration(release_binary: Path, calibration: dict) -> None:
    assert run_gate(release_binary, "conformal-holdout", calibration)["ok"] is False
