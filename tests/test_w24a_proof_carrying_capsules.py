"""Comprehensive unit and adversarial tests for W24A proof-carrying capsules."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from fractalpus import federated_tablets, proof_verifier
from fractalpus.library_compressor import (
    ASTNode,
    CompressedPrimitive,
    LibraryCompressor,
    primitive_from_dict,
)
from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    CapsuleLedger,
    CapsuleTrustPolicy,
    CapsuleVerificationReceipt,
    ProofCarryingCapsule,
    _eval_ast_sandboxed,
    build_proof_capsule,
    sign_proof_capsule,
    verify_and_import_capsule,
)


def _make_sample_primitive(name: str = "square_plus_one") -> dict[str, Any]:
    """Create a pure, safe primitive dict."""
    return {
        "primitive_id": name,
        "name": name,
        "arity": 1,
        "params": ["x"],
        "body": {"op": "CONST", "args": [1]},
        "support": 3,
        "depth_saved": 1,
        "compression_utility": 1.5,
        "compression_gain": 1.5,
        "certificate_sha256": "0" * 64,
        "source_tasks": ["task_a", "task_b"],
    }


def _make_sample_certificate(
    prim_dict: dict[str, Any] | None = None,
    golden_vectors: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    p_dict = prim_dict if prim_dict is not None else _make_sample_primitive()
    if golden_vectors is None:
        golden_vectors = [
            {"inputs": [0.0], "expected": 1},
            {"inputs": [3.0], "expected": 1},
            {"inputs": [-2.0], "expected": 1},
        ]
    prim_obj = primitive_from_dict(p_dict)
    cert = proof_verifier.certify_compressed_primitive(prim_obj, golden_vectors=golden_vectors)
    return cert.to_dict()


def _build_signed_capsule(
    *,
    key_id: str = "pub-key-1",
    secret: str = "super-secret-hmac-key-material",
    publisher_id: str = "publisher-alpha",
    expiry_utc: str = "2099-01-01T00:00:00Z",
    prim: dict[str, Any] | None = None,
    cert: dict[str, Any] | None = None,
) -> tuple[ProofCarryingCapsule, CapsuleKeyring]:
    p = prim if prim is not None else _make_sample_primitive()
    c = cert if cert is not None else _make_sample_certificate(p)
    capsule = build_proof_capsule(
        publisher_id=publisher_id,
        primitives=[p],
        proof_certificate=c,
        expiry_utc=expiry_utc,
    )
    keyring = CapsuleKeyring(hmac_keys={key_id: secret})
    signed = sign_proof_capsule(capsule, keyring, key_id)
    return signed, keyring


class TestProofCarryingCapsulesAdversarial(unittest.TestCase):
    """Adversarial & unit test suite for proof-carrying capsules."""

    def test_tampered_bytes_and_capsule_id_mismatch_rejected(self) -> None:
        signed, keyring = _build_signed_capsule()
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))

        # 1. Tamper with publisher_id without updating capsule_id or signature
        tampered_dict = signed.to_dict()
        tampered_dict["publisher_id"] = "evil-publisher"
        receipt, prims = verify_and_import_capsule(tampered_dict, policy, keyring=keyring)
        self.assertEqual(receipt.status, "REJECTED")
        self.assertEqual(prims, [])

        # 2. Tamper with capsule_id directly
        bad_id_dict = signed.to_dict()
        bad_id_dict["capsule_id"] = "sha256:" + ("0" * 64)
        receipt2, prims2 = verify_and_import_capsule(bad_id_dict, policy, keyring=keyring)
        self.assertEqual(receipt2.status, "REJECTED")
        self.assertEqual(prims2, [])

    def test_unsigned_and_untrusted_key_rejected(self) -> None:
        capsule = build_proof_capsule(
            publisher_id="publisher-alpha",
            primitives=[_make_sample_primitive()],
            proof_certificate=_make_sample_certificate(),
            expiry_utc="2099-01-01T00:00:00Z",
        )
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",), require_signature=True)

        # Unsigned capsule rejected
        receipt_unsigned, _ = verify_and_import_capsule(capsule, policy)
        self.assertEqual(receipt_unsigned.status, "REJECTED")
        self.assertFalse(receipt_unsigned.signature_valid)

        # Signed by untrusted key rejected
        signed_untrusted, keyring_untrusted = _build_signed_capsule(key_id="untrusted-key")
        receipt_untrusted, _ = verify_and_import_capsule(
            signed_untrusted, policy, keyring=keyring_untrusted
        )
        self.assertEqual(receipt_untrusted.status, "REJECTED")
        self.assertFalse(receipt_untrusted.signature_valid)

    def test_revoked_key_and_revoked_capsule_rejected(self) -> None:
        signed, keyring = _build_signed_capsule(key_id="pub-key-1")

        # Revoked key
        policy_revoked_key = CapsuleTrustPolicy(
            trusted_key_ids=("pub-key-1",),
            revoked_key_ids=("pub-key-1",),
        )
        receipt_key, _ = verify_and_import_capsule(signed, policy_revoked_key, keyring=keyring)
        self.assertEqual(receipt_key.status, "REJECTED")

        # Revoked capsule ID
        policy_revoked_cap = CapsuleTrustPolicy(
            trusted_key_ids=("pub-key-1",),
            revoked_capsule_ids=(signed.capsule_id,),
        )
        receipt_cap, _ = verify_and_import_capsule(signed, policy_revoked_cap, keyring=keyring)
        self.assertEqual(receipt_cap.status, "REJECTED")

        # Ledger revocation blocks re-admission
        ledger = CapsuleLedger()
        ledger.revoke(signed.capsule_id)
        self.assertTrue(ledger.is_revoked(signed.capsule_id))
        clean_policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))
        ok_receipt, _ = verify_and_import_capsule(signed, clean_policy, keyring=keyring)
        self.assertEqual(ok_receipt.status, "ACCEPTED", ok_receipt.reject_reason)
        self.assertFalse(ledger.admit_verified(signed, ok_receipt))

    def test_expired_capsule_rejected(self) -> None:
        signed, keyring = _build_signed_capsule(expiry_utc="2020-01-01T00:00:00Z")
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",), allow_expired=False)
        receipt, _ = verify_and_import_capsule(
            signed, policy, keyring=keyring, now_utc="2026-01-01T00:00:00Z"
        )
        self.assertEqual(receipt.status, "REJECTED")

    def test_drive_path_and_posix_home_path_leak_rejected(self) -> None:
        leaked_paths = [
            "C:\\Users\\" + "alice\\secret_repo",
            "D:\\Fractalpus\\private_notes",
            "/Users/" + "alice/projects/secret",
            "/home/" + "bob/.ssh/id_rsa",
        ]
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))
        for path_str in leaked_paths:
            prim_dict = _make_sample_primitive()
            prim_dict["source_tasks"] = [f"leaked_from:{path_str}"]
            signed, keyring = _build_signed_capsule(
                prim=prim_dict,
                cert={"proof_type": "golden_replay_v1", "golden_vectors": []},
            )
            receipt, _ = verify_and_import_capsule(signed, policy, keyring=keyring)
            self.assertEqual(receipt.status, "REJECTED", f"Failed to reject path leak: {path_str}")
            self.assertFalse(receipt.leakage_clean)

    def test_secret_token_leak_rejected(self) -> None:
        # Construct tokens dynamically so static scanners don't flag test fixtures
        tokens = [
            "gh" + "p_" + "A1B2C3D4E5F6G7H8I9J0K1L2",
            "sk" + "-" + "proj-abcdefghijklmnopqrstuvwxyz1234",
            "AK" + "IA" + "IOSFODNN7EXAMPLE",
        ]
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))
        for tok in tokens:
            prim_dict = _make_sample_primitive()
            prim_dict["source_tasks"] = [f"token={tok}"]
            signed, keyring = _build_signed_capsule(
                prim=prim_dict,
                cert={"proof_type": "golden_replay_v1", "golden_vectors": []},
            )
            receipt, _ = verify_and_import_capsule(signed, policy, keyring=keyring)
            self.assertEqual(receipt.status, "REJECTED", "Failed to reject secret token leak")
            self.assertFalse(receipt.leakage_clean)

    def test_private_slug_leak_rejected(self) -> None:
        prim_dict = _make_sample_primitive()
        prim_dict["source_tasks"] = ["internal-acme-secret-slug"]
        signed, keyring = _build_signed_capsule(prim=prim_dict)
        policy = CapsuleTrustPolicy(
            trusted_key_ids=("pub-key-1",),
            forbidden_slugs=("acme-secret-slug",),
        )
        receipt, _ = verify_and_import_capsule(signed, policy, keyring=keyring)
        self.assertEqual(receipt.status, "REJECTED")
        self.assertFalse(receipt.leakage_clean)

    def test_unsafe_ast_rejected(self) -> None:
        unsafe_ops = ["os.system", "__import__", "eval"]
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))
        for op_name in unsafe_ops:
            prim_dict = _make_sample_primitive()
            prim_dict["body"] = {"op": op_name, "value": "rm -rf /", "children": []}
            signed, keyring = _build_signed_capsule(
                prim=prim_dict,
                cert={"proof_type": "golden_replay_v1", "golden_vectors": []},
            )
            receipt, _ = verify_and_import_capsule(signed, policy, keyring=keyring)
            self.assertEqual(receipt.status, "REJECTED", f"Failed to reject unsafe AST op: {op_name}")
            self.assertFalse(receipt.proof_valid)

    def test_mismatched_golden_vector_rejected(self) -> None:
        bad_cert = _make_sample_certificate()
        bad_cert["golden_vectors"] = [{"inputs": [3.0], "expected": 999.0}]
        signed, keyring = _build_signed_capsule(cert=bad_cert)
        policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))
        receipt, _ = verify_and_import_capsule(signed, policy, keyring=keyring)
        self.assertEqual(receipt.status, "REJECTED")
        self.assertFalse(receipt.proof_valid)

    def test_isolated_cold_cross_repo_e2e_and_benchmark_under_50ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            capsule_path = root / "export" / "capsule.json"
            ledger_path = root / "import" / "ledger.jsonl"

            signed, keyring = _build_signed_capsule()
            cfg = {"federated_tablets": {"export_enabled": True}}
            exported = federated_tablets.export_proof_capsule(
                signed, capsule_path, cfg=cfg, repo_root=root
            )
            self.assertTrue(exported.exists())

            policy = CapsuleTrustPolicy(trusted_key_ids=("pub-key-1",))

            # 1. Tamper-rejection on disk
            tampered_path = root / "export" / "tampered.json"
            raw = json.loads(exported.read_text(encoding="utf-8"))
            raw["publisher_id"] = "tampered-pub"
            tampered_path.write_text(json.dumps(raw), encoding="utf-8")
            tamper_receipt, _ = federated_tablets.import_proof_capsule(
                tampered_path, policy, keyring=keyring
            )
            self.assertEqual(tamper_receipt.status, "REJECTED")

            # 2. Leak-rejection on disk
            leaked_prim = _make_sample_primitive()
            leaked_prim["source_tasks"] = ["C:\\Users\\" + "leaked\\path"]
            leaked_cap, leaked_kr = _build_signed_capsule(prim=leaked_prim)
            leaked_path = root / "export" / "leaked.json"
            federated_tablets.export_proof_capsule(leaked_cap, leaked_path, cfg=cfg, repo_root=root)
            leak_receipt, _ = federated_tablets.import_proof_capsule(
                leaked_path, policy, keyring=leaked_kr
            )
            self.assertEqual(leak_receipt.status, "REJECTED")

            # 3. Clean import & replay E2E benchmark (<50ms)
            ledger = CapsuleLedger(ledger_path)
            target_lib: dict[str, Any] = {}
            t0 = time.perf_counter_ns()
            clean_receipt, prims = federated_tablets.import_proof_capsule(
                exported,
                policy,
                target_library=target_lib,
                keyring=keyring,
                ledger=ledger,
            )
            elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0

            self.assertEqual(clean_receipt.status, "ACCEPTED", clean_receipt.reject_reason)
            self.assertEqual(len(prims), 1)
            self.assertIn("square_plus_one", target_lib)
            self.assertIsNotNone(ledger.get(signed.capsule_id))
            self.assertLess(
                clean_receipt.latency_ms,
                50.0,
                f"verify+replay latency {clean_receipt.latency_ms:.2f}ms (>= 50ms)",
            )
            self.assertLess(elapsed_ms, 250.0, f"E2E import+replay took {elapsed_ms:.2f}ms (>= 250ms)")

    def test_federated_tablets_self_test_returns_zero(self) -> None:
        rc = federated_tablets.main(["--self-test"])
        self.assertEqual(rc, 0)

    def test_cli_e2e_non_constant_primitive_roundtrip(self) -> None:
        body = ASTNode(
            "ADD",
            (
                ASTNode("MUL", (ASTNode("CONST", (2,)), ASTNode("VAR", ("_hole_0",)))),
                ASTNode("CONST", (1,)),
            ),
        )
        prim = CompressedPrimitive(
            primitive_id="affine_2x_plus_1",
            name="affine_2x_plus_1",
            arity=1,
            body=body,
            depth_saved=2,
            compression_utility=2.5,
            source_capsule_ids=("cap_a", "cap_b"),
            certificate_sha256="0" * 64,
        )
        golden_vectors = [
            {"inputs": [0.0], "expected": 1},
            {"inputs": [3.0], "expected": 7},
            {"inputs": [-2.0], "expected": -3},
        ]
        key_id = "cli-key-1"
        secret_str = "cli-e2e-hmac-secret"
        compressor = LibraryCompressor()
        capsule = compressor.to_proof_carrying_capsule(
            prim,
            publisher_id="pub-cli",
            golden_vectors=golden_vectors,
            key_id=key_id,
            signing_secret=secret_str.encode("utf-8"),
            expiry_utc="2099-01-01T00:00:00Z",
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_path = root / "raw_capsule.json"
            exported_path = root / "exported_capsule.json"
            keyring_path = root / "keyring.json"
            ledger_path = root / "ledger.jsonl"

            raw_path.write_text(json.dumps(capsule.to_dict()), encoding="utf-8")
            keyring_path.write_text(json.dumps({key_id: secret_str}), encoding="utf-8")

            rc_export = federated_tablets.main(
                [
                    "export-capsule",
                    "--input",
                    str(raw_path),
                    "--output",
                    str(exported_path),
                    "--allow-export",
                    "--keyring-json",
                    str(keyring_path),
                    "--key-id",
                    key_id,
                ]
            )
            self.assertEqual(rc_export, 0)
            self.assertTrue(exported_path.exists())

            rc_verify = federated_tablets.main(
                [
                    "verify-capsule",
                    "--input",
                    str(exported_path),
                    "--keyring-json",
                    str(keyring_path),
                ]
            )
            self.assertEqual(rc_verify, 0)

            rc_import = federated_tablets.main(
                [
                    "import-capsule",
                    "--input",
                    str(exported_path),
                    "--ledger",
                    str(ledger_path),
                    "--key-id",
                    key_id,
                    "--secret",
                    secret_str,
                ]
            )
            self.assertEqual(rc_import, 0)
            self.assertTrue(ledger_path.exists())

            exported_dict = json.loads(exported_path.read_text(encoding="utf-8"))
            unpacked_prim, report = LibraryCompressor.from_proof_carrying_capsule(
                exported_dict,
                trust_policy=CapsuleTrustPolicy(trusted_key_ids=(key_id,)),
                keyring=CapsuleKeyring(hmac_keys={key_id: secret_str}),
            )
            self.assertIsNotNone(report)
            self.assertEqual(unpacked_prim.primitive_id, "affine_2x_plus_1")
            self.assertEqual(unpacked_prim.arity, 1)
            self.assertEqual(unpacked_prim.body, body)

    def test_admit_verified_rejects_forged_all_false_receipt(self) -> None:
        signed, _ = _build_signed_capsule()
        ledger = CapsuleLedger()
        forged = CapsuleVerificationReceipt(
            status="ACCEPTED",
            capsule_id=signed.capsule_id,
            reject_reason="",
            latency_ms=0.1,
            witness_pass_count=0,
            witness_total_count=0,
            leakage_clean=False,
            signature_valid=False,
            proof_valid=False,
            verified_utc="2026-01-01T00:00:00Z",
        )
        self.assertFalse(ledger.admit_verified(signed, forged))

        for bad_flag in ("leakage_clean", "proof_valid", "signature_valid"):
            kwargs = {
                "status": "ACCEPTED",
                "capsule_id": signed.capsule_id,
                "reject_reason": "",
                "latency_ms": 0.1,
                "witness_pass_count": 3,
                "witness_total_count": 3,
                "leakage_clean": True,
                "signature_valid": True,
                "proof_valid": True,
                "verified_utc": "2026-01-01T00:00:00Z",
            }
            kwargs[bad_flag] = False
            single_bad = CapsuleVerificationReceipt(**kwargs)
            self.assertFalse(
                ledger.admit_verified(signed, single_bad),
                f"admit_verified must reject receipt with {bad_flag}=False",
            )

    def test_unsigned_capsule_signature_valid_is_false(self) -> None:
        capsule = build_proof_capsule(
            publisher_id="publisher-alpha",
            primitives=[_make_sample_primitive()],
            proof_certificate=_make_sample_certificate(),
            expiry_utc="2099-01-01T00:00:00Z",
        )
        policy = CapsuleTrustPolicy(require_signature=False)
        receipt, _ = verify_and_import_capsule(capsule, policy)
        self.assertFalse(receipt.signature_valid)

    def test_sandbox_handles_uppercase_mod_cmp_if_ops(self) -> None:
        deadline = time.perf_counter_ns() + 1_000_000_000
        env = {"x": 7.0, "y": 3.0}

        mod_node = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("y",))))
        self.assertEqual(_eval_ast_sandboxed(mod_node, env, max_steps=64, deadline_ns=deadline), 1.0)

        mod_zero = ASTNode("MOD", (ASTNode("VAR", ("x",)), ASTNode("CONST", (0,))))
        with self.assertRaises(ZeroDivisionError):
            _eval_ast_sandboxed(mod_zero, env, max_steps=64, deadline_ns=deadline)

        gt_node = ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("y",))))
        lt_node = ASTNode("LT", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("y",))))
        eq_node = ASTNode("EQ", (ASTNode("VAR", ("x",)), ASTNode("VAR", ("x",))))
        self.assertEqual(_eval_ast_sandboxed(gt_node, env, max_steps=64, deadline_ns=deadline), 1.0)
        self.assertEqual(_eval_ast_sandboxed(lt_node, env, max_steps=64, deadline_ns=deadline), 0.0)
        self.assertEqual(_eval_ast_sandboxed(eq_node, env, max_steps=64, deadline_ns=deadline), 1.0)

        and_node = ASTNode("AND", (gt_node, eq_node))
        or_node = ASTNode("OR", (lt_node, eq_node))
        not_node = ASTNode("NOT", (lt_node,))
        self.assertEqual(_eval_ast_sandboxed(and_node, env, max_steps=64, deadline_ns=deadline), 1.0)
        self.assertEqual(_eval_ast_sandboxed(or_node, env, max_steps=64, deadline_ns=deadline), 1.0)
        self.assertEqual(_eval_ast_sandboxed(not_node, env, max_steps=64, deadline_ns=deadline), 1.0)

        if_node = ASTNode("IF", (gt_node, ASTNode("CONST", (10,)), ASTNode("CONST", (20,))))
        self.assertEqual(_eval_ast_sandboxed(if_node, env, max_steps=64, deadline_ns=deadline), 10.0)

    def test_nsvif_constraint_checker_key_aliases(self) -> None:
        from fractalpus.proof_verifier import NSVIFConstraintChecker

        checker = NSVIFConstraintChecker()
        res_path = checker.check({"touched_paths": [".env"]})
        res_model = checker.check({"models_used": ["opus"]})
        res_budget = checker.check({"budget_remaining": -1.0})

        for label, res in (
            ("touched_paths", res_path),
            ("models_used", res_model),
            ("budget_remaining", res_budget),
        ):
            self.assertFalse(res.passed if hasattr(res, "passed") else res["passed"], f"Expected violation for {label}")
            violations = res.violations if hasattr(res, "violations") else res["violations"]
            self.assertGreaterEqual(len(violations), 1, f"Expected >=1 violation for {label}")



if __name__ == "__main__":
    unittest.main()
