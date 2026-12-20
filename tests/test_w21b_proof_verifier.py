"""Tests for W21-B (#578) Proof Verifier & Formal Verification Layer."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import subprocess
import sys

import pytest

from fractalpus.invention_synthesizer import (
    ASTNode,
    InventionCapsule,
    _canonical_capsule_payload,
)
from fractalpus.proof_verifier import (
    AbstractEvalReport,
    CounterexampleWitness,
    Interval,
    NSVIFConstraint,
    NSVIFConstraintChecker,
    NSVIFReport,
    ProofCertificate,
    ProofObligationResult,
    ProofVerificationError,
    RegimePrecondition,
    RegimePreconditionGate,
    certify_capsule,
    certify_policy,
    verify_ast_node_safety,
    verify_certificate,
    verify_policy_safety,
)
from fractalpus.rsi.policy_mutator import PolicyProgram, compute_evolve_block_hash


def _make_capsule(
    node: ASTNode,
    *,
    capsule_id: str = "cap-test-01",
    name: str = "test_capsule",
    input_vars: tuple[str, ...] = ("x",),
) -> InventionCapsule:
    ast_dict = dataclasses.asdict(node)
    verification_summary = {"source": "unit-test"}
    payload = _canonical_capsule_payload(
        capsule_id=capsule_id,
        name=name,
        repo_id="test-repo",
        schema_version="1.0.0",
        input_vars=input_vars,
        ast_dict=ast_dict,
        domain_tags=("arithmetic",),
        parent_capsule_ids=(),
        created_utc="2026-12-20T00:00:00Z",
        verification_summary=verification_summary,
    )
    sha = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return InventionCapsule(
        capsule_id=capsule_id,
        name=name,
        repo_id="test-repo",
        schema_version="1.0.0",
        input_vars=input_vars,
        ast_dict=ast_dict,
        domain_tags=("arithmetic",),
        parent_capsule_ids=(),
        sha256=sha,
        created_utc="2026-12-20T00:00:00Z",
        verification_summary=verification_summary,
    )


def _make_policy(
    source_code: str,
    *,
    program_id: str = "pol-test-01",
    surface: str = "watch_backoff_seconds",
    function_name: str = "watch_backoff_seconds",
) -> PolicyProgram:
    return PolicyProgram(
        program_id=program_id,
        surface=surface,
        function_name=function_name,
        source_code=source_code,
        params={},
        ast_node_count=10,
        parent_id=None,
        mutation_op="seed",
        generation=0,
        secondary_parent_id=None,
        evolve_block_hash=compute_evolve_block_hash(source_code),
    )


# ---------------------------------------------------------------------------
# 1. Interval Abstract Interpreter & Safety Obligations
# ---------------------------------------------------------------------------


def test_interval_arithmetic_and_predicates() -> None:
    a = Interval(2.0, 5.0)
    b = Interval(-1.0, 3.0)
    assert a.contains(2.0)
    assert a.contains(5.0)
    assert not a.contains(1.9)
    assert not a.is_bottom()
    assert not a.overlaps_zero()
    assert b.overlaps_zero()

    assert Interval(5.0, 2.0).is_bottom()
    assert a.add(b) == Interval(1.0, 8.0)
    assert a.sub(b) == Interval(-1.0, 6.0)
    assert a.mul(b) == Interval(-5.0, 15.0)
    assert a.join(b) == Interval(-1.0, 5.0)
    assert a.meet(b) == Interval(2.0, 3.0)

    mod_res = Interval(10.0, 20.0).mod(Interval(3.0, 3.0))
    assert mod_res.lo >= 0.0
    assert mod_res.hi <= 3.0


def test_verify_ast_node_safety_proves_safe_ast() -> None:
    # (x * 2) + 1
    node = ASTNode(
        op="ADD",
        args=(
            ASTNode(op="MUL", args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(2,)))),
            ASTNode(op="CONST", args=(1,)),
        ),
    )
    report = verify_ast_node_safety(node, {"x": Interval(0.0, 10.0)})
    assert isinstance(report, AbstractEvalReport)
    assert report.proved is True
    assert report.worst_case_steps > 0
    assert report.output_interval is not None
    assert report.output_interval.lo <= 1.0 and report.output_interval.hi >= 21.0
    assert report.witnesses == ()


def test_verify_ast_node_safety_detects_div_zero_and_step_bound() -> None:
    # x % y where y overlaps 0
    mod_node = ASTNode(
        op="MOD",
        args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="VAR", args=("y",))),
    )
    report = verify_ast_node_safety(
        mod_node,
        {"x": Interval(1.0, 10.0), "y": Interval(-2.0, 2.0)},
    )
    assert report.proved is False
    assert len(report.witnesses) >= 1
    assert isinstance(report.witnesses[0], CounterexampleWitness)
    assert report.witnesses[0].to_dict()["kind"]

    # Step-bound violation
    deep_node = ASTNode(
        op="ADD",
        args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(1,))),
    )
    step_report = verify_ast_node_safety(deep_node, {"x": Interval(0.0, 5.0)}, max_steps=1)
    assert step_report.proved is False
    assert len(step_report.witnesses) >= 1


def test_verify_policy_safety_proves_safe_and_catches_violations() -> None:
    safe_src = '''
def watch_backoff_seconds(retry_count: int, base: float = 2.0, max_s: float = 60.0) -> float:
    # EVOLVE-BLOCK-START
    val = base + retry_count * 2.0
    if val > max_s:
        return max_s
    return val
    # EVOLVE-BLOCK-END
'''
    safe_prog = _make_policy(safe_src)
    safe_report = verify_policy_safety(
        safe_prog,
        input_domains={
            "retry_count": Interval(0.0, 10.0),
            "base": Interval(2.0, 2.0),
            "max_s": Interval(60.0, 60.0),
        },
        bounds=(2.0, 60.0),
        monotonic_var="retry_count",
    )
    assert safe_report.proved is True
    assert safe_report.witnesses == ()

    # Non-monotonic + out-of-bounds policy
    bad_src = '''
def watch_backoff_seconds(retry_count: int, base: float = 2.0, max_s: float = 60.0) -> float:
    # EVOLVE-BLOCK-START
    return 100.0 - retry_count * 5.0
    # EVOLVE-BLOCK-END
'''
    bad_prog = _make_policy(bad_src, program_id="pol-bad-01")
    bad_report = verify_policy_safety(
        bad_prog,
        input_domains={
            "retry_count": Interval(0.0, 10.0),
            "base": Interval(2.0, 2.0),
            "max_s": Interval(60.0, 60.0),
        },
        bounds=(2.0, 60.0),
        monotonic_var="retry_count",
    )
    assert bad_report.proved is False
    assert len(bad_report.witnesses) >= 1


# ---------------------------------------------------------------------------
# 2. Proof-Carrying Certificates (PCC)
# ---------------------------------------------------------------------------


def test_certify_and_verify_capsule_and_tamper_detection() -> None:
    node = ASTNode(
        op="ADD",
        args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(3,))),
    )
    capsule = _make_capsule(node)
    domains = {"x": Interval(0.0, 20.0)}
    cert = certify_capsule(
        capsule,
        domains,
        train_pairs=[(0, 3), (1, 4), (2, 5)],
        regime_tag="linear_shift",
    )
    assert isinstance(cert, ProofCertificate)
    ok, reason = verify_certificate(cert, capsule, input_domains=domains)
    assert ok is True, reason

    # Round-trip serialization
    roundtrip = ProofCertificate.from_dict(cert.to_dict())
    assert roundtrip.proof_sha256 == cert.proof_sha256

    # Tampered proof_sha256 -> fail-closed
    tampered_proof = dataclasses.replace(cert, proof_sha256="0" * 64)
    ok_t1, _ = verify_certificate(tampered_proof, capsule, input_domains=domains)
    assert ok_t1 is False

    # Tampered subject_sha256 -> fail-closed
    tampered_subj = dataclasses.replace(cert, subject_sha256="f" * 64)
    ok_t2, _ = verify_certificate(tampered_subj, capsule, input_domains=domains)
    assert ok_t2 is False

    # Unsafe capsule -> ProofVerificationError
    unsafe_node = ASTNode(
        op="MOD",
        args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(0,))),
    )
    unsafe_cap = _make_capsule(unsafe_node, capsule_id="cap-unsafe-01")
    with pytest.raises(ProofVerificationError):
        certify_capsule(unsafe_cap, domains)


def test_certify_and_verify_policy() -> None:
    safe_src = '''
def pace_budget_reserve(retry_count: int, floor: float = 0.1, ceiling: float = 0.9) -> float:
    # EVOLVE-BLOCK-START
    val = floor + retry_count * 0.05
    if val > ceiling:
        return ceiling
    return val
    # EVOLVE-BLOCK-END
'''
    prog = _make_policy(
        safe_src,
        program_id="pol-pace-01",
        surface="pace_budget_reserve",
        function_name="pace_budget_reserve",
    )
    domains = {
        "retry_count": Interval(0.0, 10.0),
        "floor": Interval(0.1, 0.1),
        "ceiling": Interval(0.9, 0.9),
    }
    cert = certify_policy(
        prog,
        input_domains=domains,
        bounds=(0.1, 0.9),
        monotonic_var="retry_count",
    )
    ok, reason = verify_certificate(
        cert,
        prog,
        input_domains=domains,
        bounds=(0.1, 0.9),
        monotonic_var="retry_count",
    )
    assert ok is True, reason


# ---------------------------------------------------------------------------
# 3. Regime-Precondition Soundness Gate
# ---------------------------------------------------------------------------


def test_regime_precondition_gate_allows_valid_and_rejects_mismatched_transfer() -> None:
    gate = RegimePreconditionGate()
    mod_train = [(i, (i + 1) % 3) for i in range(12)]
    pre = gate.infer_precondition(mod_train, regime_tag="modulus_shift")
    assert isinstance(pre, RegimePrecondition)
    assert pre.has_periodic_residue is True

    # Capsule: (x + 1) % 3
    mod_node = ASTNode(
        op="MOD",
        args=(
            ASTNode(op="ADD", args=(ASTNode(op="VAR", args=("x",)), ASTNode(op="CONST", args=(1,)))),
            ASTNode(op="CONST", args=(3,)),
        ),
    )
    cap = _make_capsule(mod_node, capsule_id="cap-mod-01", name="mod_shift")
    domains = {"x": Interval(0.0, 20.0)}
    cert = certify_capsule(cap, domains, train_pairs=mod_train, regime_tag="modulus_shift")

    # Valid transfer: modulus_shift -> modulus_shift
    ok_valid, reason_valid, witness_valid = gate.check_transfer(cap, cert, mod_train)
    assert ok_valid is True, reason_valid
    assert witness_valid is None

    # Invalid transfer: modulus_shift -> phase_threshold (piecewise monotonic)
    phase_train = [(i, 0 if i < 6 else 1) for i in range(12)]
    ok_bad, reason_bad, witness_bad = gate.check_transfer(cap, cert, phase_train)
    assert ok_bad is False
    assert witness_bad is not None
    assert isinstance(witness_bad, CounterexampleWitness)


# ---------------------------------------------------------------------------
# 4. NSVIF Constraint Checker
# ---------------------------------------------------------------------------


def test_nsvif_constraint_checker_pass_and_fail() -> None:
    checker = NSVIFConstraintChecker()
    passing_ctx = {
        "file_ownership": {
            "worker-a": ["fractalpus/proof_verifier.py"],
            "worker-b": ["tests/test_w21b_proof_verifier.py"],
        },
        "touched_paths": ["fractalpus/proof_verifier.py", "tests/test_w21b_proof_verifier.py"],
        "models_used": ["gemini-helium-low"],
        "budget_remaining": 10.0,
    }
    pass_report = checker.check(passing_ctx)
    assert isinstance(pass_report, NSVIFReport)
    assert pass_report.passed is True
    assert pass_report.checked_count >= 4
    assert pass_report.violations == ()

    failing_ctx = {
        "file_ownership": {
            "worker-a": ["fractalpus/proof_verifier.py"],
            "worker-b": ["fractalpus/proof_verifier.py"],
        },
        "touched_paths": [".env", "secrets/token.json"],
        "models_used": ["opus"],
        "budget_remaining": -5.0,
    }
    fail_report = checker.check(failing_ctx)
    assert fail_report.passed is False
    assert len(fail_report.violations) >= 1


# ---------------------------------------------------------------------------
# 5. CLI Self-Test
# ---------------------------------------------------------------------------


def test_cli_self_test_isolated_mode() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.proof_verifier", "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert isinstance(payload, dict)
