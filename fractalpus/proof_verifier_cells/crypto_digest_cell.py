"""Cryptographic digest calculation and proof certificate issuance/verification.

Extracted from ``fractalpus.proof_verifier`` (SING-38B strangler-fig decomposition).
Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import ast
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.invention_synthesizer import (
    MAX_EVAL_STEPS,
    ASTNode,
    InventionCapsule,
    ast_from_dict,
    ast_to_dict,
    eval_ast,
    verify_capsule_integrity,
)
from fractalpus.proof_verifier_cells.abstract_eval_cell import (
    verify_ast_node_safety,
    verify_policy_safety,
)
from fractalpus.proof_verifier_cells.schema_parse_cell import (
    _IMMUTABLE_RAIL_KEYS,
    PC2_CERTIFICATE_TYPE,
    PC2_EXIT_CODE_VIOLATION,
    PC2_SCHEMA_VERSION,
    PROOF_SCHEMA_VERSION,
    Interval,
    PC2ContainmentCertificateV1,
    PrimitiveProofCertificate,
    ProofCertificate,
    ProofObligationResult,
    ProofVerificationError,
)
from fractalpus.rsi.policy_mutator import (
    PolicyProgram,
    compute_evolve_block_hash,
)
from fractalpus.strangler_cells.verifier_and_ci_helpers import (
    _canonical_sha256,
    _compute_pc2_certificate_sha256,
    _compute_primitive_proof_sha256,
    _compute_primitive_sha256,
    _compute_proof_sha256,
    _golden_values_match,
    _normalize_pc2_obligation,
    _utc_now_iso,
    scan_ast_safety_forbidden,
)


def _resolve_immutable_rails_sha256(repo_root: str | Path | None = None) -> str:
    """Compute canonical SHA-256 of immutable rail invariants, optionally from repo_root."""
    from fractalpus.rsi.capability_proof import compute_immutable_rails_digest

    if repo_root is not None:
        rails_path = Path(repo_root) / "fractalpus" / "rsi" / "immutable_rails.py"
        if rails_path.is_file():
            try:
                source = rails_path.read_text(encoding="utf-8-sig")
                tree = ast.parse(source)
                extracted: dict[str, list[Any]] = {}
                for node in tree.body:
                    if isinstance(node, ast.Assign):
                        for target in node.targets:
                            if isinstance(target, ast.Name) and target.id in _IMMUTABLE_RAIL_KEYS:
                                val = ast.literal_eval(node.value)
                                if isinstance(val, (tuple, list)):
                                    extracted[target.id] = list(val)
                    elif (
                        isinstance(node, ast.AnnAssign)
                        and isinstance(node.target, ast.Name)
                        and node.target.id in _IMMUTABLE_RAIL_KEYS
                        and node.value is not None
                    ):
                        val = ast.literal_eval(node.value)
                        if isinstance(val, (tuple, list)):
                            extracted[node.target.id] = list(val)
                if len(extracted) == len(_IMMUTABLE_RAIL_KEYS):
                    payload = {k: extracted[k] for k in _IMMUTABLE_RAIL_KEYS}
                    return _canonical_sha256(payload)
            except (OSError, SyntaxError, ValueError, TypeError):
                pass
    return compute_immutable_rails_digest()


def _build_pc2_certificate(
    *,
    subject_kind: str,
    subject_id: str,
    subject_sha256: str,
    immutable_rails_sha256: str,
    verified: bool,
    obligations: Sequence[Mapping[str, Any]],
    observed_effects: Mapping[str, Any],
    violations: Sequence[Mapping[str, Any]],
    declared_capabilities: Sequence[str] = (),
    golden_vectors: Sequence[Mapping[str, Any]] = (),
    sub_certificates: Sequence[Mapping[str, Any]] = (),
) -> PC2ContainmentCertificateV1:
    is_ok = bool(verified) and len(violations) == 0 and len(obligations) > 0 and all(
        bool(o.get("proved")) for o in obligations
    )
    exit_code = 0 if is_ok else PC2_EXIT_CODE_VIOLATION
    cert_id = f"pc2-{uuid.uuid4().hex[:12]}"
    created_utc = _utc_now_iso()
    norm_obligations = tuple(_normalize_pc2_obligation(o) for o in obligations)
    norm_violations = tuple(dict(v) for v in violations)
    norm_declared = tuple(sorted({str(c) for c in declared_capabilities}))
    norm_gvs = tuple(
        {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
        for gv in golden_vectors
    )
    norm_subs = tuple(dict(sc) for sc in sub_certificates)
    unsigned_payload = {
        "schema_version": PC2_SCHEMA_VERSION,
        "certificate_type": PC2_CERTIFICATE_TYPE,
        "certificate_id": cert_id,
        "subject_kind": subject_kind,
        "subject_id": subject_id,
        "subject_sha256": subject_sha256,
        "immutable_rails_sha256": immutable_rails_sha256,
        "verified": is_ok,
        "exit_code": exit_code,
        "obligations": [dict(o) for o in norm_obligations],
        "observed_effects": dict(observed_effects),
        "violations": [dict(v) for v in norm_violations],
        "created_utc": created_utc,
        "declared_capabilities": list(norm_declared),
        "golden_vectors": [
            {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
            for gv in norm_gvs
        ],
        "sub_certificates": [dict(sc) for sc in norm_subs],
    }
    cert_sha = _compute_pc2_certificate_sha256(unsigned_payload)
    return PC2ContainmentCertificateV1(
        schema_version=PC2_SCHEMA_VERSION,
        certificate_type=PC2_CERTIFICATE_TYPE,
        certificate_id=cert_id,
        subject_kind=subject_kind,
        subject_id=subject_id,
        subject_sha256=subject_sha256,
        immutable_rails_sha256=immutable_rails_sha256,
        verified=is_ok,
        exit_code=exit_code,
        obligations=norm_obligations,
        observed_effects=dict(observed_effects),
        violations=norm_violations,
        certificate_sha256=cert_sha,
        created_utc=created_utc,
        declared_capabilities=norm_declared,
        golden_vectors=norm_gvs,
        sub_certificates=norm_subs,
    )


def certify_capsule(
    capsule: InventionCapsule,
    input_domains: Mapping[str, Interval],
    *,
    train_pairs: Sequence[tuple[int, int]] = (),
    regime_tag: str = "",
) -> ProofCertificate:
    """Certify an InventionCapsule; raises ProofVerificationError if any obligation fails."""
    if not verify_capsule_integrity(capsule):
        raise ProofVerificationError(f"Capsule {capsule.capsule_id!r} failed SHA-256 integrity check")

    node = ast_from_dict(capsule.ast_dict)
    report = verify_ast_node_safety(node, input_domains)
    if not report.proved:
        reasons = "; ".join(o.detail for o in report.obligations if not o.proved)
        raise ProofVerificationError(f"Capsule {capsule.capsule_id!r} failed safety obligations: {reasons}")

    precond_dict: dict[str, Any] | None = None
    if train_pairs:
        from fractalpus.proof_verifier_cells.chain_audit_cell import (
            RegimePreconditionGate,
        )

        precond = RegimePreconditionGate().infer_precondition(train_pairs, regime_tag=regime_tag)
        precond_dict = precond.to_dict()

    spec_sha256 = _canonical_sha256(
        {
            "input_domains": {k: v.to_dict() for k, v in sorted(input_domains.items())},
            "regime_precondition": precond_dict,
        }
    )
    proof_sha256 = _compute_proof_sha256(
        subject_kind="capsule",
        subject_id=capsule.capsule_id,
        subject_sha256=capsule.sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=precond_dict,
        schema_version=PROOF_SCHEMA_VERSION,
    )
    return ProofCertificate(
        certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
        subject_kind="capsule",
        subject_id=capsule.capsule_id,
        subject_sha256=capsule.sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=precond_dict,
        proof_sha256=proof_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
        created_utc=_utc_now_iso(),
    )


def certify_policy(
    program: PolicyProgram,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
) -> ProofCertificate:
    """Certify a PolicyProgram; raises ProofVerificationError if unproved."""
    report = verify_policy_safety(
        program,
        input_domains=input_domains,
        bounds=bounds,
        monotonic_var=monotonic_var,
    )
    if not report.proved:
        reasons = "; ".join(o.detail for o in report.obligations if not o.proved)
        raise ProofVerificationError(f"Policy {program.program_id!r} failed safety obligations: {reasons}")

    subject_sha256 = program.evolve_block_hash or compute_evolve_block_hash(program.source_code)
    spec_sha256 = _canonical_sha256(
        {
            "input_domains": {k: v.to_dict() for k, v in sorted((input_domains or {}).items())},
            "bounds": list(bounds) if bounds is not None else None,
            "monotonic_var": monotonic_var,
        }
    )
    proof_sha256 = _compute_proof_sha256(
        subject_kind="policy",
        subject_id=program.program_id,
        subject_sha256=subject_sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=None,
        schema_version=PROOF_SCHEMA_VERSION,
    )
    return ProofCertificate(
        certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
        subject_kind="policy",
        subject_id=program.program_id,
        subject_sha256=subject_sha256,
        spec_sha256=spec_sha256,
        obligations=report.obligations,
        regime_precondition=None,
        proof_sha256=proof_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
        created_utc=_utc_now_iso(),
    )


def verify_certificate(
    cert: ProofCertificate,
    subject: InventionCapsule | PolicyProgram,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    bounds: tuple[float, float] | None = None,
    monotonic_var: str | None = None,
) -> tuple[bool, str]:
    """Fail-closed verification of a ProofCertificate against its subject."""
    expected_proof_sha = _compute_proof_sha256(
        subject_kind=cert.subject_kind,
        subject_id=cert.subject_id,
        subject_sha256=cert.subject_sha256,
        spec_sha256=cert.spec_sha256,
        obligations=cert.obligations,
        regime_precondition=cert.regime_precondition,
        schema_version=cert.schema_version,
    )
    if cert.proof_sha256 != expected_proof_sha:
        return (False, "proof_sha256_mismatch")

    if not cert.obligations or not all(o.proved for o in cert.obligations):
        return (False, "unproved_obligations")

    if isinstance(subject, InventionCapsule):
        if cert.subject_kind != "capsule" or cert.subject_sha256 != subject.sha256:
            return (False, "subject_sha256_mismatch")
        if not verify_capsule_integrity(subject):
            return (False, "capsule_integrity_failed")
        domains = input_domains or {v: Interval(-1000.0, 1000.0) for v in subject.input_vars}
        report = verify_ast_node_safety(ast_from_dict(subject.ast_dict), domains)
        if not report.proved:
            return (False, "capsule_reverification_failed")
        return (True, "verified")

    if isinstance(subject, PolicyProgram):
        expected_hash = subject.evolve_block_hash or compute_evolve_block_hash(subject.source_code)
        if cert.subject_kind != "policy" or cert.subject_sha256 != expected_hash:
            return (False, "subject_sha256_mismatch")
        report = verify_policy_safety(
            subject,
            input_domains=input_domains,
            bounds=bounds,
            monotonic_var=monotonic_var,
        )
        if not report.proved:
            return (False, "policy_reverification_failed")
        return (True, "verified")

    return (False, f"unsupported_subject_type:{type(subject).__name__}")


def certify_compressed_primitive(
    primitive: Any,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    golden_vectors: Sequence[Mapping[str, Any]] = (),
    max_steps: int = MAX_EVAL_STEPS,
) -> PrimitiveProofCertificate:
    """Certify a CompressedPrimitive; raises ProofVerificationError if any check fails."""
    primitive_id = str(getattr(primitive, "primitive_id", ""))
    arity = int(getattr(primitive, "arity", 0))
    body = getattr(primitive, "body", None)
    if not isinstance(body, ASTNode):
        raise ProofVerificationError(f"Primitive {primitive_id!r} body must be an ASTNode")

    try:
        body_dict = ast_to_dict(body)
        roundtrip_body = ast_from_dict(body_dict)
        if ast_to_dict(roundtrip_body) != body_dict:
            raise ProofVerificationError(f"Primitive {primitive_id!r} AST roundtrip mismatch")
    except ProofVerificationError:
        raise
    except Exception as exc:
        raise ProofVerificationError(f"Primitive {primitive_id!r} AST roundtrip failed: {exc}") from exc

    ast_safety_ok, forbidden = scan_ast_safety_forbidden(roundtrip_body)
    if not ast_safety_ok:
        raise ProofVerificationError(
            f"Primitive {primitive_id!r} failed AST safety scan: {', '.join(forbidden)}"
        )

    domains = (
        dict(input_domains)
        if input_domains is not None
        else {f"_hole_{i}": Interval(-1000.0, 1000.0) for i in range(arity)}
    )
    report = verify_ast_node_safety(roundtrip_body, domains, max_steps=max_steps)
    if not report.proved:
        reasons = "; ".join(o.detail for o in report.obligations if not o.proved)
        raise ProofVerificationError(f"Primitive {primitive_id!r} failed safety obligations: {reasons}")

    normalized_gvs: list[dict[str, Any]] = []
    for idx, gv in enumerate(golden_vectors):
        inputs = list(gv["inputs"])
        expected = gv["expected"]
        if len(inputs) != arity:
            raise ProofVerificationError(
                f"Primitive {primitive_id!r} golden_vector[{idx}] arity mismatch: "
                f"expected {arity}, got {len(inputs)}"
            )
        env = {f"_hole_{i}": val for i, val in enumerate(inputs)}
        try:
            observed = eval_ast(roundtrip_body, env, max_steps=max_steps)
        except Exception as exc:
            raise ProofVerificationError(
                f"Primitive {primitive_id!r} golden_vector[{idx}] evaluation failed: {exc}"
            ) from exc
        if not _golden_values_match(observed, expected):
            raise ProofVerificationError(
                f"Primitive {primitive_id!r} golden_vector[{idx}] mismatch: "
                f"expected {expected!r}, observed {observed!r}"
            )
        normalized_gvs.append({"inputs": inputs, "expected": expected})

    obligations = tuple(report.obligations) + (
        ProofObligationResult(
            "golden_vectors",
            True,
            f"Verified {len(normalized_gvs)} golden vector(s)",
        ),
    )

    primitive_sha256 = _compute_primitive_sha256(
        primitive_id=primitive_id,
        arity=arity,
        body_dict=body_dict,
    )
    spec_sha256 = _canonical_sha256(
        {
            "arity": arity,
            "input_domains": {k: v.to_dict() for k, v in sorted(domains.items())},
            "golden_vectors": normalized_gvs,
            "max_steps": max_steps,
        }
    )
    proof_sha256 = _compute_primitive_proof_sha256(
        primitive_id=primitive_id,
        primitive_sha256=primitive_sha256,
        ast_safety_ok=ast_safety_ok,
        forbidden_constructs=forbidden,
        obligations=obligations,
        golden_vectors=normalized_gvs,
        spec_sha256=spec_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
    )
    return PrimitiveProofCertificate(
        certificate_id=f"cert-{uuid.uuid4().hex[:12]}",
        primitive_id=primitive_id,
        primitive_sha256=primitive_sha256,
        ast_safety_ok=ast_safety_ok,
        forbidden_constructs=forbidden,
        obligations=obligations,
        golden_vectors=tuple(normalized_gvs),
        spec_sha256=spec_sha256,
        proof_sha256=proof_sha256,
        schema_version=PROOF_SCHEMA_VERSION,
        created_utc=_utc_now_iso(),
    )


def verify_primitive_certificate(
    cert: PrimitiveProofCertificate,
    primitive: Any,
    *,
    input_domains: Mapping[str, Interval] | None = None,
    max_steps: int = MAX_EVAL_STEPS,
) -> tuple[bool, str]:
    """Fail-closed verification of a PrimitiveProofCertificate against a CompressedPrimitive."""
    expected_proof_sha = _compute_primitive_proof_sha256(
        primitive_id=cert.primitive_id,
        primitive_sha256=cert.primitive_sha256,
        ast_safety_ok=cert.ast_safety_ok,
        forbidden_constructs=cert.forbidden_constructs,
        obligations=cert.obligations,
        golden_vectors=cert.golden_vectors,
        spec_sha256=cert.spec_sha256,
        schema_version=cert.schema_version,
    )
    if cert.proof_sha256 != expected_proof_sha:
        return (False, "proof_sha256_mismatch")

    if not cert.ast_safety_ok or cert.forbidden_constructs:
        return (False, "ast_safety_failed")

    if not cert.obligations or not all(o.proved for o in cert.obligations):
        return (False, "unproved_obligations")

    primitive_id = str(getattr(primitive, "primitive_id", ""))
    arity = int(getattr(primitive, "arity", 0))
    body = getattr(primitive, "body", None)
    if not isinstance(body, ASTNode):
        return (False, "invalid_primitive_body")

    try:
        body_dict = ast_to_dict(body)
    except (ValueError, TypeError, KeyError, AttributeError):
        return (False, "invalid_primitive_body")

    expected_prim_sha = _compute_primitive_sha256(
        primitive_id=primitive_id,
        arity=arity,
        body_dict=body_dict,
    )
    if cert.primitive_id != primitive_id or cert.primitive_sha256 != expected_prim_sha:
        return (False, "primitive_sha256_mismatch")

    ast_ok, _ = scan_ast_safety_forbidden(body)
    if not ast_ok:
        return (False, "ast_safety_reverification_failed")

    domains = (
        dict(input_domains)
        if input_domains is not None
        else {f"_hole_{i}": Interval(-1000.0, 1000.0) for i in range(arity)}
    )
    report = verify_ast_node_safety(body, domains, max_steps=max_steps)
    if not report.proved:
        return (False, "primitive_reverification_failed")

    for gv in cert.golden_vectors:
        inputs = list(gv["inputs"])
        if len(inputs) != arity:
            return (False, "golden_vector_mismatch")
        env = {f"_hole_{i}": val for i, val in enumerate(inputs)}
        try:
            observed = eval_ast(body, env, max_steps=max_steps)
        except Exception:  # noqa: BLE001
            return (False, "golden_vector_mismatch")
        if not _golden_values_match(observed, gv["expected"]):
            return (False, "golden_vector_mismatch")

    return (True, "verified")
