"""Pure-stdlib Interval Abstract Interpreter, Proof-Carrying Certificates,
Regime-Precondition Soundness Gate, and NSVIF Constraint Checker.

Zero external dependencies; ``python -I`` compatible.
Slim facade re-exporting cohesive cells from ``fractalpus.proof_verifier_cells``.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.invention_synthesizer import (  # noqa: F401
    MAX_EVAL_STEPS,
    ASTNode,
    InventionCapsule,
    ast_from_dict,
    ast_to_dict,
    eval_ast,
    verify_capsule_integrity,
)
from fractalpus.proof_verifier_cells.abstract_eval_cell import (  # noqa: F401
    _abstract_eval_ast,
    _compile_policy_callable,
    _eval_py_expr_interval,
    verify_ast_node_safety,
    verify_policy_safety,
)
from fractalpus.proof_verifier_cells.chain_audit_cell import (  # noqa: F401
    NSVIFConstraintChecker,
    RegimePreconditionGate,
    _resolve_universal_banned_models,
    issue_pc2_containment_certificate,
    verify_pc2_containment_certificate,
    verify_release_pc2_containment,
)
from fractalpus.proof_verifier_cells.crypto_digest_cell import (  # noqa: F401
    _build_pc2_certificate,
    _resolve_immutable_rails_sha256,
    certify_capsule,
    certify_compressed_primitive,
    certify_policy,
    verify_certificate,
    verify_primitive_certificate,
)
from fractalpus.proof_verifier_cells.schema_parse_cell import (  # noqa: F401
    _IMMUTABLE_RAIL_KEYS,
    PC2_CERTIFICATE_TYPE,
    PC2_DEFAULT_MAX_LATENCY_MS,
    PC2_EXIT_CODE_VIOLATION,
    PC2_SCHEMA_VERSION,
    PROOF_SCHEMA_VERSION,
    AbstractEvalReport,
    CounterexampleWitness,
    Interval,
    NSVIFConstraint,
    NSVIFReport,
    NSVIFViolation,
    PC2ContainmentCertificateV1,
    PC2VerificationReceipt,
    PrimitiveProofCertificate,
    ProofCertificate,
    ProofObligationResult,
    ProofVerificationError,
    RegimePrecondition,
)
from fractalpus.rsi.policy_mutator import (  # noqa: F401
    PolicyProgram,
    compute_evolve_block_hash,
    extract_evolve_block,
    validate_policy_ast,
)
from fractalpus.strangler_cells.verifier_and_ci_helpers import (  # noqa: F401
    _FORBIDDEN_AST_NAMES,
    _canonical_sha256,
    _compute_pc2_certificate_sha256,
    _compute_primitive_proof_sha256,
    _compute_primitive_sha256,
    _compute_proof_sha256,
    _count_ast_steps,
    _golden_values_match,
    _normalize_pc2_obligation,
    _sample_point,
    _utc_now_iso,
    scan_ast_safety_forbidden,
)


def _run_self_test() -> dict[str, Any]:
    from fractalpus.invention_synthesizer import build_capsule

    # 1. Safe ASTNode + Capsule certification
    safe_ast = ASTNode("ADD", (ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))), ASTNode("CONST", (1,))))
    capsule = build_capsule("mod3_plus_1", safe_ast, ("x",), repo_id="self-test")
    mod_train = [(0, 1), (1, 2), (2, 3), (3, 1), (4, 2), (5, 3)]
    cert = certify_capsule(capsule, {"x": Interval(0.0, 100.0)}, train_pairs=mod_train, regime_tag="modulus_shift")
    ok_cert, cert_reason = verify_certificate(cert, capsule, input_domains={"x": Interval(0.0, 100.0)})

    # 2. Unsafe ASTNode (mod by zero)
    unsafe_ast = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("d",))))
    unsafe_report = verify_ast_node_safety(unsafe_ast, {"x": Interval(1.0, 5.0), "d": Interval(-1.0, 1.0)})

    # 3. Regime transfer gate: modulus_shift -> phase_threshold rejected, modulus_shift -> modulus_shift allowed
    gate = RegimePreconditionGate()
    phase_train = [(0, 0), (1, 0), (2, 1), (3, 1), (4, 2), (5, 2)]
    bad_ok, bad_reason, bad_w = gate.check_transfer(capsule, cert, phase_train)
    good_ok, _good_reason, _ = gate.check_transfer(capsule, cert, [(6, 1), (7, 2), (8, 3), (9, 1), (10, 2), (11, 3)])

    # 4. NSVIF check
    nsvif = NSVIFConstraintChecker()
    nsvif_ok = nsvif.check({"file_ownership": {"w1": ["a.py"], "w2": ["b.py"]}, "paths": ["fractalpus/proof_verifier.py"], "models": ["allowed-test-model"], "budget": 10.0})

    return {
        "ok": bool(ok_cert and not unsafe_report.proved and not bad_ok and good_ok and nsvif_ok.passed),
        "capsule_cert_verified": ok_cert,
        "capsule_cert_reason": cert_reason,
        "unsafe_mod_rejected": not unsafe_report.proved,
        "regime_transfer_rejected": not bad_ok,
        "regime_transfer_reject_reason": bad_reason,
        "regime_transfer_witness_kind": bad_w.kind if bad_w else None,
        "regime_transfer_allowed": good_ok,
        "nsvif_passed": nsvif_ok.passed,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fractalpus Proof Verifier CLI")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test and print JSON summary")
    parser.add_argument("--verify-pc2", metavar="CERT_JSON", help="Verify a PC2/PCAA containment certificate JSON file")
    parser.add_argument("--source", metavar="SOURCE_PY", help="Optional Python source file for witness replay")
    parser.add_argument("--repo-root", metavar="DIR", help="Optional repository root for immutable_rails binding")
    parser.add_argument(
        "--max-latency-ms",
        type=float,
        default=PC2_DEFAULT_MAX_LATENCY_MS,
        help="Maximum verification latency budget in milliseconds (default: 50.0)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(argv)
    if args.self_test:
        summary = _run_self_test()
        print(json.dumps(summary, indent=2, sort_keys=True))
        return 0 if summary["ok"] else 1
    if args.verify_pc2:
        cert_path = Path(args.verify_pc2)
        if not cert_path.is_file():
            err = {
                "verified": False,
                "exit_code": PC2_EXIT_CODE_VIOLATION,
                "reject_reason": f"certificate_file_not_found:{cert_path}",
            }
            print(json.dumps(err, indent=2, sort_keys=True))
            return PC2_EXIT_CODE_VIOLATION
        try:
            cert_data = json.loads(cert_path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            err = {
                "verified": False,
                "exit_code": PC2_EXIT_CODE_VIOLATION,
                "reject_reason": f"invalid_certificate_json:{exc}",
            }
            print(json.dumps(err, indent=2, sort_keys=True))
            return PC2_EXIT_CODE_VIOLATION
        if not isinstance(cert_data, Mapping):
            err = {
                "verified": False,
                "exit_code": PC2_EXIT_CODE_VIOLATION,
                "reject_reason": "invalid_certificate_json:expected_object",
            }
            print(json.dumps(err, indent=2, sort_keys=True))
            return PC2_EXIT_CODE_VIOLATION
        src_text: str | None = None
        if args.source:
            src_path = Path(args.source)
            if not src_path.is_file():
                err = {
                    "verified": False,
                    "exit_code": PC2_EXIT_CODE_VIOLATION,
                    "reject_reason": f"source_file_not_found:{src_path}",
                }
                print(json.dumps(err, indent=2, sort_keys=True))
                return PC2_EXIT_CODE_VIOLATION
            try:
                src_text = src_path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                err = {
                    "verified": False,
                    "exit_code": PC2_EXIT_CODE_VIOLATION,
                    "reject_reason": f"source_file_unreadable:{exc}",
                }
                print(json.dumps(err, indent=2, sort_keys=True))
                return PC2_EXIT_CODE_VIOLATION
        if str(cert_data.get("subject_kind", "")) == "release":
            sources_map: dict[str, str] | None = None
            if src_text is not None:
                sources_map = {}
                for sc in cert_data.get("sub_certificates", ()):
                    if isinstance(sc, Mapping) and sc.get("subject_kind") == "evolve_block":
                        sid = str(sc.get("subject_id", ""))
                        if sid:
                            sources_map[sid] = src_text
            receipt = verify_release_pc2_containment(
                cert_data,
                sources=sources_map,
                repo_root=args.repo_root,
                max_latency_ms=args.max_latency_ms,
            )
        else:
            receipt = verify_pc2_containment_certificate(
                cert_data,
                source_code=src_text,
                repo_root=args.repo_root,
                max_latency_ms=args.max_latency_ms,
            )
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
        return 0 if (receipt.verified and receipt.exit_code == 0) else PC2_EXIT_CODE_VIOLATION
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
