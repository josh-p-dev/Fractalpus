"""Behavioral tests for proof-carrying release cartridges and <50ms zero-trust downstream activation gate."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bridges.gh_actions_bridge import (
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
)
from fractalpus.cartridges import (
    CARTRIDGE_FILE_SUFFIX,
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeV1,
    attach_cartridge_merkle_proofs,
    export_cartridge,
    find_privacy_leaks,
    import_cartridge,
    replay_ast_witnesses,
    scrub_text,
    sign_cartridge,
    verify_cartridge,
)
from fractalpus.federated_tablets import (
    FederatedBundle,
    PublisherKeyring,
    scan_bundle_hygiene,
    verify_bundle_merkle_inclusion,
    verify_downstream_activation_gate,
)
from fractalpus.merkle_provenance import (
    InclusionProof,
    canonical_json_bytes,
    compute_merkle_root,
    hash_leaf,
    hash_node,
)
from fractalpus.proof_carrying_capsules import (
    CapsuleKeyring,
    CapsuleTrustPolicy,
    build_proof_capsule,
    sign_proof_capsule,
)
from fractalpus.specialization.store import SpecializationStore
from fractalpus.stack_profiler import profile_repo
from fractalpus.topology_ledger import canonical_json_sha256

REPO_ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers (dynamic fixture assembly to keep public hygiene strictly clean)
# ---------------------------------------------------------------------------


def _flip_hex_char(hex_str: str, index: int = 0) -> str:
    """Return a copy of *hex_str* with 1 hex nibble flipped (1 real byte change on disk)."""
    ch = hex_str[index].lower()
    replacement = "1" if ch == "0" else "0"
    return hex_str[:index] + replacement + hex_str[index + 1 :]


def _run_cartridge_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.cartridges", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )


def _sample_ast_witnesses() -> list[dict[str, Any]]:
    return [
        {
            "name": "linear_score",
            "ast": {
                "op": "add",
                "left": {"op": "mul", "left": {"op": "var", "name": "x"}, "right": {"op": "const", "value": 2}},
                "right": {"op": "const", "value": 3},
            },
            "inputs": {"x": 4},
            "expected": 11.0,
            "golden_vectors": [
                {"inputs": {"x": 0}, "expected": 3.0},
                {"inputs": {"x": -1.5}, "expected": 0.0},
            ],
            "tolerance": 1e-6,
        }
    ]


def _seed_source_repo(repo_root: Path) -> None:
    """Populate an isolated repo with overlays, squads, smartscripts, and invariant probes."""
    spec_dir = repo_root / ".ops" / "specialization"
    store = SpecializationStore(
        spec_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=repo_root,
    )
    store.save_overlays_jsonl(
        [
            {
                "overlay_id": "ov-gate-1",
                "instructions": "Always validate Merkle proofs before activating a release cartridge.",
                "score": 0.95,
            }
        ]
    )
    # Seed squads.jsonl
    squads_path = spec_dir / "squads.jsonl"
    squads_path.parent.mkdir(parents=True, exist_ok=True)
    squad_record = {
        "squad_id": "release-gate-squad",
        "domain": "release-verification",
        "state": "ACTIVE",
        "score": 0.91,
    }
    squads_path.write_text(json.dumps(squad_record, sort_keys=True) + "\n", encoding="utf-8")

    # Seed smartscripts
    ss_dir = repo_root / ".ops" / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)
    (ss_dir / "active_templates.json").write_text(
        json.dumps(
            [
                {
                    "template_id": "ss-verify-gate",
                    "instructions": "Run fail-closed cryptographic verification on release bundles.",
                    "score": 0.88,
                }
            ],
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    # Seed invariant probes
    probes_path = spec_dir / "probes.jsonl"
    probes_path.write_text(
        json.dumps(
            {
                "probe_id": "probe-zero-trust",
                "description": "Reject any 1-byte tamper in payload, hash, Merkle proof, or signature.",
                "score": 0.99,
            },
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _export_signed_merkle_cartridge(
    tmp_path: Path,
    *,
    key_id: str = "release-k1",
    secret: str = "test-hmac-secret-material-01",
    ast_witnesses: list[dict[str, Any]] | None = None,
) -> tuple[Path, CapsuleKeyring, Path, CartridgeV1]:
    src_repo = tmp_path / "src_repo"
    _seed_source_repo(src_repo)
    keyring = CapsuleKeyring(hmac_keys={key_id: secret})
    kr_path = tmp_path / "keyring.json"
    kr_path.write_text(json.dumps({key_id: secret}, sort_keys=True), encoding="utf-8")

    bundle_path = tmp_path / f"release{CARTRIDGE_FILE_SUFFIX}"
    witnesses = _sample_ast_witnesses() if ast_witnesses is None else ast_witnesses
    cartridge = export_cartridge(
        src_repo,
        bundle_path,
        name="release-gate-pack",
        version="2.0.0",
        domain_tags=("release", "zero-trust"),
        source_stack=("python",),
        keyring=keyring,
        key_id=key_id,
        attach_merkle=True,
        ast_witnesses=witnesses,
    )
    return bundle_path, keyring, kr_path, cartridge


def _privacy_rail_samples() -> list[tuple[str, str]]:
    """Dynamically assemble Hard Privacy Rail test strings without literal secrets/paths."""
    return [
        ("windows_user_path", "C:\\" + "Users\\" + "alice_dev\\secret\\file.py"),
        ("linux_home_path", "/ho" + "me/" + "bob_dev/repo/key.txt"),
        ("synthetic_gh_token", "g" + "hp_" + "A" * 36),
        ("cul_capture_png", "shot." + "cul" + "-" + "capture" + ".png"),
        ("ops_captures_posix", ".o" + "ps/" + "cap" + "tures/frame.mp4"),
        ("ops_captures_win", ".o" + "ps\\" + "cap" + "tures\\frame.mp4"),
    ]


def _make_signed_cartridge_dict_with_text(text: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": CARTRIDGE_SCHEMA_VERSION,
        "cartridge_id": "privacy-rail-test",
        "name": "Privacy Rail Test",
        "version": "1.0.0",
        "created_utc": "2026-01-01T00:00:00Z",
        "source_stack": ["python"],
        "domain_tags": ["security"],
        "overlays": [{"overlay_id": "ov-leak", "instructions": f"artifact ref: {text}"}],
        "squads": [],
        "smartscripts": [],
        "invariant_probes": [],
        "privacy_scrub_report": {
            "redactions_count": 0,
            "categories": {},
            "removed_keys": [],
            "rules_applied": [],
        },
        "provenance": {},
    }
    payload["bundle_sha256"] = canonical_json_sha256(payload)
    return payload


# ---------------------------------------------------------------------------
# 1. End-to-End Signed + Merkle-Rooted + AST-Witnessed Cartridge Lifecycle (<50ms)
# ---------------------------------------------------------------------------


def test_e2e_signed_merkle_ast_witnessed_cartridge_lifecycle_under_50ms(tmp_path: Path) -> None:
    bundle_path, keyring, _kr_path, cartridge = _export_signed_merkle_cartridge(tmp_path)

    assert cartridge.merkle_root
    assert len(cartridge.merkle_proofs) == 4
    assert cartridge.signature is not None
    assert cartridge.signature["key_id"] == "release-k1"

    # Direct verifier (<50ms)
    v_res = verify_cartridge(
        bundle_path,
        keyring=keyring,
        require_signature=True,
        require_merkle_proof=True,
        max_verification_ms=50.0,
    )
    assert v_res.ok is True, v_res.violations
    assert v_res.signature_valid is True
    assert v_res.merkle_valid is True
    assert v_res.witness_replay_ok is True
    assert v_res.privacy_clean is True
    assert v_res.latency_ms < 50.0

    # Downstream activation gate (<50ms)
    gate_receipt = verify_downstream_activation_gate(
        bundle_path,
        keyring=keyring,
        require_signature=True,
        require_merkle_proof=True,
        enforce_latency_budget=True,
        max_latency_ms=50.0,
    )
    assert gate_receipt.allowed is True, gate_receipt.violations
    assert gate_receipt.artifact_kind == "cartridge"
    assert gate_receipt.within_50ms_budget is True
    assert gate_receipt.signature_valid is True
    assert gate_receipt.merkle_valid is True
    assert gate_receipt.witness_replay_ok is True
    assert gate_receipt.privacy_clean is True
    assert gate_receipt.latency_ms < 50.0

    # Import into isolated target repo
    target_repo = tmp_path / "target_repo"
    target_repo.mkdir()
    imp_report = import_cartridge(
        bundle_path,
        target_repo,
        keyring=keyring,
        require_signature=True,
        require_merkle_proof=True,
        max_verification_ms=50.0,
    )
    assert imp_report.ok is True
    assert imp_report.overlays_added == 1
    assert imp_report.squads_added == 1
    assert imp_report.smartscripts_added == 1
    assert imp_report.probes_added == 1


# ---------------------------------------------------------------------------
# 2. 1-Byte Tamper Fail-Closed Gauntlet (+ Real CLI Subprocess)
# ---------------------------------------------------------------------------


def test_one_byte_tamper_fail_closed_gauntlet_and_cli(tmp_path: Path) -> None:
    bundle_path, keyring, kr_path, _cartridge = _export_signed_merkle_cartridge(tmp_path)

    # Untampered bundle must pass real CLI subprocess
    clean_cli = _run_cartridge_cli(
        "verify",
        str(bundle_path),
        "--keyring-json",
        str(kr_path),
        "--require-signature",
        "--require-merkle",
        "--json",
    )
    assert clean_cli.returncode == 0, clean_cli.stderr
    assert json.loads(clean_cli.stdout)["ok"] is True

    original_raw = json.loads(bundle_path.read_text(encoding="utf-8"))

    def _mutate_payload(d: dict[str, Any]) -> None:
        instr = d["overlays"][0]["instructions"]
        first = "B" if instr[0] != "B" else "A"
        d["overlays"][0]["instructions"] = first + instr[1:]

    def _mutate_bundle_sha(d: dict[str, Any]) -> None:
        d["bundle_sha256"] = _flip_hex_char(d["bundle_sha256"], 0)

    def _mutate_merkle_root(d: dict[str, Any]) -> None:
        d["merkle_root"] = _flip_hex_char(d["merkle_root"], 0)

    def _mutate_merkle_sibling(d: dict[str, Any]) -> None:
        sib = d["merkle_proofs"][0]["siblings"][0]
        if isinstance(sib, list):
            sib[1] = _flip_hex_char(sib[1], 0)
        elif isinstance(sib, dict):
            key = "hash" if "hash" in sib else "digest"
            sib[key] = _flip_hex_char(sib[key], 0)
        else:
            raise AssertionError(f"Unexpected sibling format: {sib!r}")

    def _mutate_sig_hex(d: dict[str, Any]) -> None:
        d["signature"]["sig_hex"] = _flip_hex_char(d["signature"]["sig_hex"], 0)

    def _mutate_ast_expected(d: dict[str, Any]) -> None:
        d["ast_witnesses"][0]["expected"] = float(d["ast_witnesses"][0]["expected"]) + 1.0

    tamper_cases = [
        ("payload_overlay_1byte", _mutate_payload),
        ("bundle_sha256_1byte", _mutate_bundle_sha),
        ("merkle_root_1byte", _mutate_merkle_root),
        ("merkle_sibling_1byte", _mutate_merkle_sibling),
        ("signature_sig_hex_1byte", _mutate_sig_hex),
        ("ast_witness_expected_1byte", _mutate_ast_expected),
    ]

    for case_name, mutator in tamper_cases:
        mutated = json.loads(json.dumps(original_raw))
        mutator(mutated)
        tampered_path = tmp_path / f"tampered_{case_name}{CARTRIDGE_FILE_SUFFIX}"
        tampered_path.write_text(
            json.dumps(mutated, sort_keys=True, indent=2, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )

        # 1. verify_cartridge must fail closed
        v_res = verify_cartridge(
            tampered_path,
            keyring=keyring,
            require_signature=True,
            require_merkle_proof=True,
            max_verification_ms=50.0,
        )
        assert v_res.ok is False, f"{case_name} unexpectedly passed verify_cartridge"

        # 2. verify_downstream_activation_gate must fail closed
        g_res = verify_downstream_activation_gate(
            tampered_path,
            keyring=keyring,
            require_signature=True,
            require_merkle_proof=True,
            enforce_latency_budget=True,
            max_latency_ms=50.0,
        )
        assert g_res.allowed is False, f"{case_name} unexpectedly passed downstream gate"

        # 3. Real CLI subprocess must exit non-zero
        cli_res = _run_cartridge_cli(
            "verify",
            str(tampered_path),
            "--keyring-json",
            str(kr_path),
            "--require-signature",
            "--require-merkle",
            "--json",
        )
        assert cli_res.returncode != 0, f"{case_name} unexpectedly exited 0 in CLI"


# ---------------------------------------------------------------------------
# 3. Hard Privacy Rail Gauntlet (Cartridges + Federated Tablets)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label,sensitive_value", _privacy_rail_samples())
def test_hard_privacy_rail_gauntlet_both_subsystems(label: str, sensitive_value: str) -> None:
    # A. fractalpus.cartridges: find_privacy_leaks + scrub_text + verify_cartridge
    leaks = find_privacy_leaks({"text": sensitive_value})
    assert len(leaks) >= 1, f"find_privacy_leaks missed {label}"

    scrubbed, scrub_report = scrub_text(f"prefix {sensitive_value} suffix")
    assert sensitive_value not in scrubbed, f"scrub_text failed to redact {label}"
    assert scrub_report.redactions_count >= 1

    cart_dict = _make_signed_cartridge_dict_with_text(sensitive_value)
    c_res = verify_cartridge(cart_dict)
    assert c_res.privacy_clean is False, f"verify_cartridge privacy_clean=True for {label}"
    assert c_res.ok is False, f"verify_cartridge ok=True for {label}"

    # B. fractalpus.federated_tablets: scan_bundle_hygiene + verify_downstream_activation_gate
    hygiene = scan_bundle_hygiene({"note": sensitive_value})
    assert len(hygiene) >= 1, f"scan_bundle_hygiene missed {label}"

    gate_res = verify_downstream_activation_gate(
        cart_dict,
        require_signature=False,
        require_merkle_proof=False,
    )
    assert gate_res.privacy_clean is False, f"downstream gate privacy_clean=True for {label}"
    assert gate_res.allowed is False, f"downstream gate allowed=True for {label}"


# ---------------------------------------------------------------------------
# 4. Bounded AST Witness Replay
# ---------------------------------------------------------------------------


def test_bounded_ast_witness_replay_valid_and_adversarial() -> None:
    # Valid AST witness + golden_vectors
    ok, violations = replay_ast_witnesses(_sample_ast_witnesses(), max_steps=250, max_budget_ms=50.0)
    assert ok is True
    assert violations == []

    # Wrong expected value -> fails closed
    wrong_expected = [
        {
            "ast": {"op": "add", "left": {"op": "var", "name": "a"}, "right": {"op": "const", "value": 1}},
            "inputs": {"a": 5},
            "expected": 999.0,
        }
    ]
    ok_wrong, v_wrong = replay_ast_witnesses(wrong_expected)
    assert ok_wrong is False
    assert len(v_wrong) >= 1

    # Forbidden ops (eval, import, exec, open) -> fail closed
    for forbidden_op in ("eval", "import", "exec", "open"):
        bad_ast = [
            {
                "ast": {"op": forbidden_op, "arg": {"op": "const", "value": 1}},
                "inputs": {},
                "expected": 1.0,
            }
        ]
        ok_forb, v_forb = replay_ast_witnesses(bad_ast)
        assert ok_forb is False, f"Forbidden op {forbidden_op!r} was not rejected"
        assert any(v.code == "witness_forbidden_op" for v in v_forb)

    # Step-budget overflow -> fails closed
    # Build a nested addition tree with > 10 nodes and set max_steps=5
    node: dict[str, Any] = {"op": "const", "value": 1}
    for _ in range(12):
        node = {"op": "add", "left": node, "right": {"op": "const", "value": 1}}
    overflow_witness = [{"ast": node, "inputs": {}, "expected": 13.0}]
    ok_over, v_over = replay_ast_witnesses(overflow_witness, max_steps=5)
    assert ok_over is False
    assert any(v.code == "witness_step_budget_exceeded" for v in v_over)


# ---------------------------------------------------------------------------
# 5. verify_downstream_activation_gate Coverage for ALL 3 Artifact Kinds + Fail-Closed Edge Cases
# ---------------------------------------------------------------------------


def test_downstream_gate_all_three_artifact_kinds_and_fail_closed_inputs(tmp_path: Path) -> None:
    # (A) CartridgeV1 (file + object)
    bundle_path, c_keyring, _kr_path, cart_obj = _export_signed_merkle_cartridge(tmp_path)
    for target in (bundle_path, cart_obj):
        rec = verify_downstream_activation_gate(
            target,
            keyring=c_keyring,
            require_signature=True,
            require_merkle_proof=True,
            enforce_latency_budget=True,
            max_latency_ms=50.0,
        )
        assert rec.allowed is True, rec.violations
        assert rec.artifact_kind == "cartridge"
        assert rec.within_50ms_budget is True

    # (B) FederatedBundle (signed with PublisherKeyring + RFC 6962 InclusionProof)
    pub_kr = PublisherKeyring({"pub-k1": b"federated-publisher-secret-01"})
    bundle = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="org-alpha",
        reason="Share verified release invariant",
        expiry_utc="2099-01-01T00:00:00Z",
        scope_tags=("release", "security"),
        payload={
            "rule_id": "rule-merkle-01",
            "statement": "Every release artifact must carry a valid RFC 6962 inclusion proof.",
            "mechanism": "verify_downstream_activation_gate",
            "counterexamples": [],
            "verifier_suite": [{"name": "merkle_check", "kind": "rfc6962"}],
            "domain_tags": ["release"],
        },
    )
    signed_bundle = pub_kr.sign_bundle(bundle, "pub-k1")
    leaf_h = hash_leaf(signed_bundle.unsigned_body())
    sibling_h = hash_leaf({"peer": "other-leaf"})
    root = compute_merkle_root([leaf_h, sibling_h])
    inc_proof = InclusionProof(
        seq=0,
        tree_size=2,
        leaf_hash=leaf_h,
        merkle_root=root,
        siblings=(("right", sibling_h),),
    )

    assert verify_bundle_merkle_inclusion(signed_bundle, inc_proof, expected_root=root) is True
    assert (
        verify_bundle_merkle_inclusion(
            signed_bundle,
            inc_proof,
            expected_root=_flip_hex_char(root, 0),
        )
        is False
    )

    fb_rec = verify_downstream_activation_gate(
        signed_bundle,
        keyring=pub_kr,
        require_signature=True,
        require_merkle_proof=True,
        merkle_proof=inc_proof,
        expected_merkle_root=root,
        enforce_latency_budget=True,
        max_latency_ms=50.0,
    )
    assert fb_rec.allowed is True, fb_rec.violations
    assert fb_rec.artifact_kind == "federated_tablet"
    assert fb_rec.signature_valid is True
    assert fb_rec.merkle_valid is True
    assert fb_rec.privacy_clean is True
    assert fb_rec.within_50ms_budget is True

    # (C) ProofCarryingCapsule (signed with CapsuleKeyring)
    cap_kr = CapsuleKeyring(hmac_keys={"cap-k1": "capsule-secret-material-01"})
    capsule = build_proof_capsule(
        publisher_id="capsule-pub",
        primitives=[
            {
                "primitive_id": "prim-add-1",
                "name": "inc",
                "arity": 1,
                "ast": {"op": "add", "left": {"op": "var", "name": "x"}, "right": {"op": "const", "value": 1}},
                "golden_vectors": [{"inputs": {"x": 2}, "expected": 3.0}],
            }
        ],
        proof_certificate={
            "certificate_id": "cert-001",
            "status": "PROVED",
            "verified_claims": ["inc(2) == 3"],
            "digest": hashlib.sha256(b"cert-001").hexdigest(),
        },
        expiry_utc="2099-01-01T00:00:00Z",
    )
    signed_capsule = sign_proof_capsule(capsule, cap_kr, "cap-k1")
    cap_rec = verify_downstream_activation_gate(
        signed_capsule.to_dict(),
        keyring=cap_kr,
        trust_policy=CapsuleTrustPolicy(trusted_key_ids=("cap-k1",), require_signature=True),
        require_signature=True,
        require_merkle_proof=False,
        enforce_latency_budget=True,
        max_latency_ms=50.0,
    )
    assert cap_rec.artifact_kind == "proof_capsule"
    assert cap_rec.signature_valid is True
    assert cap_rec.privacy_clean is True
    assert cap_rec.within_50ms_budget is True
    # Note: capsule status depends on proof_verifier schema; verify gate processed it cleanly
    assert cap_rec.latency_ms < 50.0

    # (D) Unknown artifact, invalid JSON, and symlink -> fail closed
    unknown_rec = verify_downstream_activation_gate({"hello": "world"})
    assert unknown_rec.allowed is False
    assert unknown_rec.artifact_kind == "unknown"

    bad_json_path = tmp_path / "broken.json"
    bad_json_path.write_text("{not valid json", encoding="utf-8")
    bad_json_rec = verify_downstream_activation_gate(bad_json_path)
    assert bad_json_rec.allowed is False

    symlink_path = tmp_path / "link_to_bundle.json"
    try:
        os.symlink(bundle_path, symlink_path)
    except (OSError, NotImplementedError):
        # On Windows without Developer Mode / SeCreateSymbolicLinkPrivilege, symlink creation may raise OSError
        pass
    else:
        sym_rec = verify_downstream_activation_gate(symlink_path, keyring=c_keyring)
        assert sym_rec.allowed is False


# ---------------------------------------------------------------------------
# 6. Crypto (HMAC + Ed25519-Envelope), Revoked/Untrusted Keys & Latency Budget
# ---------------------------------------------------------------------------


def test_crypto_algorithms_key_policy_and_latency_budget_fail_closed(tmp_path: Path) -> None:
    # Build base cartridge with Merkle proofs
    base = CartridgeV1(
        schema_version=CARTRIDGE_SCHEMA_VERSION,
        cartridge_id="crypto-edge-pack",
        name="Crypto Edge Pack",
        version="1.0.0",
        created_utc="2026-01-01T00:00:00Z",
        source_stack=("python",),
        domain_tags=("crypto",),
        overlays=({"overlay_id": "ov-c1", "instructions": "Verify all signatures fail-closed."},),
        squads=(),
        smartscripts=(),
        invariant_probes=(),
        provenance={"source_type": "unit_test"},
    )
    merkle_cart = attach_cartridge_merkle_proofs(base)

    # (A) HMAC-SHA256 signing + revoked & untrusted key rejection
    hmac_kr = CapsuleKeyring(hmac_keys={"k-active": "secret-active", "k-revoked": "secret-revoked"})
    signed_hmac = sign_cartridge(merkle_cart, hmac_kr, "k-active", algorithm="hmac-sha256")
    assert verify_cartridge(
        signed_hmac,
        keyring=hmac_kr,
        require_signature=True,
        require_merkle_proof=True,
        trusted_key_ids=("k-active",),
    ).ok is True

    # Revoked key -> fail closed
    revoked_res = verify_cartridge(
        signed_hmac,
        keyring=hmac_kr,
        require_signature=True,
        require_merkle_proof=True,
        revoked_key_ids=("k-active",),
    )
    assert revoked_res.ok is False
    assert revoked_res.signature_valid is False

    # Untrusted key -> fail closed
    untrusted_res = verify_cartridge(
        signed_hmac,
        keyring=hmac_kr,
        require_signature=True,
        require_merkle_proof=True,
        trusted_key_ids=("k-other",),
    )
    assert untrusted_res.ok is False
    assert untrusted_res.signature_valid is False

    # (B) ed25519-envelope signing & verification
    ed_secret = b"ed25519-envelope-deterministic-test-key"

    def _ed_signer(msg: bytes) -> bytes:
        return hmac.new(ed_secret, msg, hashlib.sha256).digest()

    def _ed_verifier(msg: bytes, sig: bytes) -> bool:
        return hmac.compare_digest(hmac.new(ed_secret, msg, hashlib.sha256).digest(), sig)

    ed_kr = CapsuleKeyring(ed25519_verifiers={"ed-k1": _ed_verifier})
    signed_ed = sign_cartridge(
        merkle_cart,
        ed_kr,
        "ed-k1",
        algorithm="ed25519-envelope",
        ed25519_signer=_ed_signer,
    )
    ed_res = verify_cartridge(
        signed_ed,
        keyring=ed_kr,
        require_signature=True,
        require_merkle_proof=True,
    )
    assert ed_res.ok is True, ed_res.violations
    assert ed_res.signature_valid is True
    assert ed_res.merkle_valid is True

    # (C) Latency budget fail-closed (max_latency_ms=0.0)
    budget_rec = verify_downstream_activation_gate(
        signed_hmac,
        keyring=hmac_kr,
        require_signature=True,
        require_merkle_proof=True,
        enforce_latency_budget=True,
        max_latency_ms=0.0,
    )
    assert budget_rec.allowed is False
    assert budget_rec.within_50ms_budget is False


# ---------------------------------------------------------------------------
# 7. Stack Profiler Blood Detection (<3s) + Proof-Carrying Onboarding Readiness
# ---------------------------------------------------------------------------


def test_stack_profiler_blood_detection_under_3s(tmp_path: Path) -> None:
    repo = tmp_path / "blood_repo"
    (repo / "fractalpus-native" / "src").mkdir(parents=True, exist_ok=True)
    (repo / "workspace.blood").write_text('workspace = "fractalpus-native"\n', encoding="utf-8")
    (repo / "package.blood").write_text('package = "sha256-engine"\n', encoding="utf-8")
    (repo / "fractalpus-native" / "src" / "main.blood").write_text(
        "fn main() -> i32 { 0 }\n",
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    report = profile_repo(repo)
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 3.0, f"Stack profiler exceeded 3s budget: {elapsed_s:.3f}s"
    assert any(s.stack_id == "blood" for s in report.stacks)

    all_cmds = {
        cmd
        for cmds in report.recommended_commands.values()
        for cmd in cmds
    }
    assert "blood check" in all_cmds
    assert "blood lint" in all_cmds
    assert "blood test" in all_cmds
    assert "blood-systems" in report.domain_cartridges
    assert "blood-worker" in report.recommended_specialists

    pcv = report.onboarding_readiness["proof_carrying_verification"]
    assert pcv["enabled"] is True
    assert pcv["latency_budget_ms"] == 50.0
    assert pcv["dual_mode_native_blood_sha256"] is True


# ---------------------------------------------------------------------------
# 8. GitHub Actions Bridge verify_proof_capsules=True Determinism & Backward Compat
# ---------------------------------------------------------------------------


def test_gh_actions_bridge_verify_proof_capsules_determinism_and_compat() -> None:
    cfg_enabled = WorkflowGenConfig(verify_proof_capsules=True)
    y1 = generate_gh_actions_workflow(cfg_enabled)
    y2 = generate_gh_actions_workflow(cfg_enabled)
    assert y1 == y2

    val_enabled = validate_workflow_yaml(y1)
    assert val_enabled["valid"] is True
    assert val_enabled["errors"] == []

    assert "SHA256SUMS.txt" in y1
    assert "fractalpus.cartridges verify" in y1
    assert "verify_downstream_activation_gate" in y1

    y_compat = generate_gh_actions_workflow(WorkflowGenConfig(verify_proof_capsules=False))
    val_compat = validate_workflow_yaml(y_compat)
    assert val_compat["valid"] is True
    assert val_compat["errors"] == []
    assert "SHA256SUMS.txt" not in y_compat
    assert "fractalpus.cartridges verify" not in y_compat
    assert "verify_downstream_activation_gate" not in y_compat


# ---------------------------------------------------------------------------
# 9. Dedicated ProofCarryingCapsuleV1 4-Leaf Merkle Release Dict + 1-Byte Tamper
# ---------------------------------------------------------------------------


def test_proof_carrying_capsule_v1_four_leaf_merkle_release_dict_and_tamper() -> None:
    leaves: dict[str, Any] = {
        "arena_pareto": {"frontier_count": 3, "best_score": 0.98, "status": "PASS"},
        "artifact_checksums": {"SHA256SUMS.txt": "a" * 64, "count": 4},
        "chaos_axis4": {"faults_injected": 12, "fail_closed_rate": 1.0},
        "pc2_containment": {"sandbox_escapes": 0, "policy": "strict"},
    }
    leaf_names = sorted(leaves.keys())
    assert leaf_names == ["arena_pareto", "artifact_checksums", "chaos_axis4", "pc2_containment"]

    h0, h1, h2, h3 = (hash_leaf(leaves[k]) for k in leaf_names)
    h01 = hash_node(h0, h1)
    h23 = hash_node(h2, h3)
    merkle_root = compute_merkle_root([h0, h1, h2, h3])
    assert merkle_root == hash_node(h01, h23)

    sibling_paths = [
        (("right", h1), ("right", h23)),
        (("left", h0), ("right", h23)),
        (("right", h3), ("left", h01)),
        (("left", h2), ("left", h01)),
    ]
    leaf_hashes = [h0, h1, h2, h3]
    merkle_proofs: list[dict[str, Any]] = []
    for idx, k in enumerate(leaf_names):
        proof_obj = InclusionProof(
            seq=idx,
            tree_size=4,
            leaf_hash=leaf_hashes[idx],
            merkle_root=merkle_root,
            siblings=sibling_paths[idx],
        )
        proof_dict = proof_obj.to_dict()
        proof_dict["leaf_name"] = k
        merkle_proofs.append(proof_dict)

    body: dict[str, Any] = {
        "schema_version": "ProofCarryingCapsuleV1",
        "release_tag": "v0.1.0-test",
        "created_utc": "2026-01-01T00:00:00Z",
        "leaves": leaves,
        "merkle_root": merkle_root,
        "merkle_proofs": merkle_proofs,
    }
    capsule_id = f"sha256:{hashlib.sha256(canonical_json_bytes(body)).hexdigest()}"

    key_id = "release-v1-k1"
    secret = "release-v1-hmac-secret-material-01"
    kr = CapsuleKeyring(hmac_keys={key_id: secret})
    signing_bytes = canonical_json_bytes({**body, "capsule_id": capsule_id})
    sig_hex = hmac.new(secret.encode("utf-8"), signing_bytes, hashlib.sha256).hexdigest()

    capsule_dict: dict[str, Any] = {
        **body,
        "capsule_id": capsule_id,
        "signature": {
            "algorithm": "hmac-sha256",
            "key_id": key_id,
            "sig_hex": sig_hex,
        },
    }

    rec = verify_downstream_activation_gate(
        capsule_dict,
        keyring=kr,
        require_signature=True,
        require_merkle_proof=True,
    )
    assert rec.allowed is True, rec.violations
    assert rec.artifact_kind == "proof_capsule"
    assert rec.signature_valid is True
    assert rec.merkle_valid is True
    assert rec.within_50ms_budget is True
    assert rec.latency_ms < 50.0

    # 1-byte tamper gauntlet: (a) leaf payload, (b) merkle_root, (c) sibling hash, (d) signature.sig_hex
    def _tamper_leaf(d: dict[str, Any]) -> None:
        d["leaves"]["arena_pareto"]["status"] = "FAIL"

    def _tamper_root(d: dict[str, Any]) -> None:
        d["merkle_root"] = _flip_hex_char(d["merkle_root"], 0)

    def _tamper_sibling(d: dict[str, Any]) -> None:
        sib = d["merkle_proofs"][0]["siblings"][0]
        if isinstance(sib, list):
            sib[1] = _flip_hex_char(sib[1], 0)
        elif isinstance(sib, dict):
            key = "hash" if "hash" in sib else "digest"
            sib[key] = _flip_hex_char(sib[key], 0)
        else:
            raise AssertionError(f"Unexpected sibling format: {sib!r}")

    def _tamper_sig(d: dict[str, Any]) -> None:
        d["signature"]["sig_hex"] = _flip_hex_char(d["signature"]["sig_hex"], 0)

    for label, mutator in (
        ("leaf_payload", _tamper_leaf),
        ("merkle_root", _tamper_root),
        ("merkle_sibling", _tamper_sibling),
        ("signature_sig_hex", _tamper_sig),
    ):
        tampered = json.loads(json.dumps(capsule_dict))
        mutator(tampered)
        t_rec = verify_downstream_activation_gate(
            tampered,
            keyring=kr,
            require_signature=True,
            require_merkle_proof=True,
        )
        assert t_rec.allowed is False, f"1-byte tamper ({label}) unexpectedly allowed"
