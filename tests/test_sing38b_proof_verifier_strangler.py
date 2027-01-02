"""Behavioral tests for SING-38B strangler-fig decomposition of fractalpus.proof_verifier."""

from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from fractalpus import proof_verifier
from fractalpus.invention_synthesizer import ASTNode, build_capsule
from fractalpus.proof_verifier_cells import (
    abstract_eval_cell,
    chain_audit_cell,
    crypto_digest_cell,
    schema_parse_cell,
)
from fractalpus.rsi.policy_mutator import PolicyProgram, PolicySurface


def _make_safe_policy() -> PolicyProgram:
    src = (
        "# EVOLVE-BLOCK-START\n"
        "def score_fn(x, y):\n"
        "    return x + y\n"
        "# EVOLVE-BLOCK-END\n"
    )
    return PolicyProgram(
        program_id="pol-safe-1",
        surface=PolicySurface.SCORE_WEIGHTS if hasattr(PolicySurface, "SCORE_WEIGHTS") else next(iter(PolicySurface)),
        function_name="score_fn",
        source_code=src,
        params={},
        ast_node_count=10,
    )


def test_facade_reexports_cell_symbols() -> None:
    """Verify the slim facade re-exports the real cell implementations."""
    assert proof_verifier.Interval is schema_parse_cell.Interval
    assert proof_verifier.ProofCertificate is schema_parse_cell.ProofCertificate
    assert proof_verifier.PC2ContainmentCertificateV1 is schema_parse_cell.PC2ContainmentCertificateV1
    assert proof_verifier.ProofVerificationError is schema_parse_cell.ProofVerificationError
    assert proof_verifier.verify_ast_node_safety is abstract_eval_cell.verify_ast_node_safety
    assert proof_verifier.verify_policy_safety is abstract_eval_cell.verify_policy_safety
    assert proof_verifier.certify_capsule is crypto_digest_cell.certify_capsule
    assert proof_verifier.verify_certificate is crypto_digest_cell.verify_certificate
    assert proof_verifier.certify_compressed_primitive is crypto_digest_cell.certify_compressed_primitive
    assert proof_verifier.RegimePreconditionGate is chain_audit_cell.RegimePreconditionGate
    assert proof_verifier.NSVIFConstraintChecker is chain_audit_cell.NSVIFConstraintChecker
    assert proof_verifier.issue_pc2_containment_certificate is chain_audit_cell.issue_pc2_containment_certificate
    assert proof_verifier.verify_pc2_containment_certificate is chain_audit_cell.verify_pc2_containment_certificate
    assert proof_verifier.verify_release_pc2_containment is chain_audit_cell.verify_release_pc2_containment


def test_capsule_certification_and_tamper_rejection() -> None:
    safe_ast = ASTNode(
        "ADD",
        (
            ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))),
            ASTNode("CONST", (1,)),
        ),
    )
    capsule = build_capsule("mod3_plus_1", safe_ast, ("x",), repo_id="sing38b")
    mod_train = [(0, 1), (1, 2), (2, 3), (3, 1), (4, 2), (5, 3)]
    domains = {"x": proof_verifier.Interval(0.0, 50.0)}

    cert = proof_verifier.certify_capsule(
        capsule,
        domains,
        train_pairs=mod_train,
        regime_tag="modulus_shift",
    )
    ok, reason = proof_verifier.verify_certificate(cert, capsule, input_domains=domains)
    assert ok is True
    assert reason == "verified"

    # Tampered proof_sha256 fails closed
    tampered_dict = cert.to_dict()
    tampered_dict["proof_sha256"] = "0" * 64
    tampered = proof_verifier.ProofCertificate.from_dict(tampered_dict)
    ok_bad, bad_reason = proof_verifier.verify_certificate(tampered, capsule, input_domains=domains)
    assert ok_bad is False
    assert bad_reason == "proof_sha256_mismatch"


def test_abstract_eval_detects_modulo_by_zero_and_step_limit() -> None:
    unsafe_mod = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("d",))))
    report = proof_verifier.verify_ast_node_safety(
        unsafe_mod,
        {"x": proof_verifier.Interval(1.0, 5.0), "d": proof_verifier.Interval(-1.0, 1.0)},
    )
    assert report.proved is False
    assert any(w.kind == "modulo_by_zero" for w in report.witnesses)

    step_report = proof_verifier.verify_ast_node_safety(
        unsafe_mod,
        {"x": proof_verifier.Interval(1.0, 5.0), "d": proof_verifier.Interval(2.0, 4.0)},
        max_steps=1,
    )
    assert step_report.proved is False
    assert any(w.kind == "step_bound_exceeded" for w in step_report.witnesses)


def test_policy_certification_and_verification() -> None:
    policy = _make_safe_policy()
    domains = {"x": proof_verifier.Interval(0.0, 20.0), "y": proof_verifier.Interval(0.0, 20.0)}
    cert = proof_verifier.certify_policy(policy, input_domains=domains, bounds=(0.0, 100.0), monotonic_var="x")
    ok, reason = proof_verifier.verify_certificate(cert, policy, input_domains=domains, bounds=(0.0, 100.0), monotonic_var="x")
    assert ok is True
    assert reason == "verified"

    bad_policy = PolicyProgram(
        program_id="pol-bad-div",
        surface=next(iter(PolicySurface)),
        function_name="bad_fn",
        source_code="# EVOLVE-BLOCK-START\ndef bad_fn(x, d):\n    return x / d\n# EVOLVE-BLOCK-END\n",
        params={},
        ast_node_count=8,
    )
    with pytest.raises(proof_verifier.ProofVerificationError):
        proof_verifier.certify_policy(
            bad_policy,
            input_domains={"x": proof_verifier.Interval(1.0, 5.0), "d": proof_verifier.Interval(-1.0, 1.0)},
        )


def test_compressed_primitive_certification_and_tamper() -> None:
    body = ASTNode("ADD", (ASTNode("VAR", ("_hole_0",)), ASTNode("CONST", (2,))))
    prim = SimpleNamespace(primitive_id="add_two", arity=1, body=body)
    gvs = [{"inputs": [3], "expected": 5}, {"inputs": [10], "expected": 12}]

    cert = proof_verifier.certify_compressed_primitive(prim, golden_vectors=gvs)
    ok, reason = proof_verifier.verify_primitive_certificate(cert, prim)
    assert ok is True
    assert reason == "verified"

    wrong_prim = SimpleNamespace(
        primitive_id="add_two",
        arity=1,
        body=ASTNode("ADD", (ASTNode("VAR", ("_hole_0",)), ASTNode("CONST", (3,)))),
    )
    ok_bad, bad_reason = proof_verifier.verify_primitive_certificate(cert, wrong_prim)
    assert ok_bad is False
    assert bad_reason == "primitive_sha256_mismatch"


def test_regime_precondition_gate_and_nsvif_checker() -> None:
    safe_ast = ASTNode("ADD", (ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))), ASTNode("CONST", (1,))))
    capsule = build_capsule("mod3_gate", safe_ast, ("x",), repo_id="sing38b")
    mod_train = [(0, 1), (1, 2), (2, 3), (3, 1), (4, 2), (5, 3)]
    cert = proof_verifier.certify_capsule(
        capsule,
        {"x": proof_verifier.Interval(0.0, 100.0)},
        train_pairs=mod_train,
        regime_tag="periodic",
    )
    gate = proof_verifier.RegimePreconditionGate()
    ok_same, reason_same, _ = gate.check_transfer(capsule, cert, [(6, 1), (7, 2), (8, 3), (9, 1), (10, 2), (11, 3)])
    assert ok_same is True
    assert reason_same == "transfer_allowed"

    ok_diff, reason_diff, witness = gate.check_transfer(capsule, cert, [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2), (5, 2)])
    assert ok_diff is False
    assert reason_diff == "regime_mismatch:periodic_to_non_periodic"
    assert witness is not None and witness.kind == "regime_mismatch"

    nsvif = proof_verifier.NSVIFConstraintChecker(banned_models=("forbidden-model",))
    clean = nsvif.check({"file_ownership": {"a": ["x.py"], "b": ["y.py"]}, "paths": ["ok.py"], "models": ["ok-model"], "budget": 5.0})
    assert clean.passed is True

    dirty = nsvif.check(
        {
            "file_ownership": {"a": ["shared.py"], "b": ["shared.py"]},
            "paths": [".env.local"],
            "models": ["forbidden-model"],
            "budget": -1.0,
        }
    )
    assert dirty.passed is False
    assert {v.constraint_name for v in dirty.violations} == {
        "disjoint_file_ownership",
        "zero_forbidden_paths",
        "zero_banned_models",
        "budget_non_negative",
    }


def test_pc2_release_certificate_and_tamper_detection() -> None:
    src = "# EVOLVE-BLOCK-START\ndef helper(x):\n    return x + 1\n# EVOLVE-BLOCK-END\n"
    sub = proof_verifier.issue_pc2_containment_certificate(
        subject_kind="evolve_block",
        subject_id="helper_mod",
        source_code=src,
    )
    assert sub.verified is True
    assert sub.exit_code == 0

    release = proof_verifier.issue_pc2_containment_certificate(
        subject_kind="release",
        subject_id="rel-sing38b",
        sub_certificates=(sub,),
        nsvif_context={"file_ownership": {"w1": ["a.py"]}, "paths": ["fractalpus/proof_verifier.py"], "models": ["ok"], "budget": 1.0},
    )
    assert release.verified is True
    receipt = proof_verifier.verify_release_pc2_containment(release, sources={"helper_mod": src})
    assert receipt.verified is True
    assert receipt.exit_code == 0

    tampered = copy.deepcopy(release.to_dict())
    tampered["subject_id"] = "tampered-rel"
    bad_receipt = proof_verifier.verify_release_pc2_containment(tampered, sources={"helper_mod": src})
    assert bad_receipt.verified is False
    assert bad_receipt.exit_code == proof_verifier.PC2_EXIT_CODE_VIOLATION
    assert bad_receipt.reject_reason == "certificate_sha256_mismatch"


def test_self_test_cli_summary() -> None:
    summary = proof_verifier._run_self_test()
    assert summary["ok"] is True
    assert summary["capsule_cert_verified"] is True
    assert summary["unsafe_mod_rejected"] is True
    assert summary["regime_transfer_rejected"] is True
    assert summary["nsvif_passed"] is True
