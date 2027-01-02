"""Behavioral and re-export parity tests for the SING-18A federated_tablets decomposition."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

import fractalpus.federated_tablets as ft
from fractalpus.federated_tablets_cells import (
    bundle_and_registry,
    capsule_export_ops,
    downstream_activation,
    hygiene_and_integrity,
)


def _sample_tablet_payload(rule_id: str = "rule-001") -> dict[str, object]:
    return {
        "rule_id": rule_id,
        "statement": "Always validate bundle content hashes before admission.",
        "mechanism": "SHA-256 canonical JSON digest comparison.",
        "counterexamples": [],
        "verifier_suite": [{"kind": "unit", "target": "verify_bundle_integrity"}],
        "domain_tags": ["security", "federation"],
    }


def _sample_scar_payload() -> dict[str, object]:
    return {
        "scar_id": "scar-001",
        "hypothesis": "Unverified bundles can be trusted locally.",
        "failure_mode": "signature_bypass",
        "failing_witness": {"bundle_id": "tampered"},
        "domain_tags": ["security"],
    }


def _sample_eval_payload() -> dict[str, object]:
    return {
        "benchmark_id": "bench-001",
        "manifest_sha256": "a" * 64,
        "outcome": "pass",
        "metrics": {"score": 1.0},
        "domain_tags": ["eval"],
    }


def test_facade_reexports_match_owning_cells() -> None:
    assert ft.HygieneViolation is hygiene_and_integrity.HygieneViolation
    assert ft.HygieneViolationError is hygiene_and_integrity.HygieneViolationError
    assert ft.scan_bundle_hygiene is hygiene_and_integrity.scan_bundle_hygiene
    assert ft.verify_bundle_integrity is hygiene_and_integrity.verify_bundle_integrity

    assert ft.VerificationResult is bundle_and_registry.VerificationResult
    assert ft.BundleRecord is bundle_and_registry.BundleRecord
    assert ft.SyncReport is bundle_and_registry.SyncReport
    assert ft.PruneReport is bundle_and_registry.PruneReport
    assert ft.FederatedBundle is bundle_and_registry.FederatedBundle
    assert ft.PublisherKeyring is bundle_and_registry.PublisherKeyring
    assert ft.FederatedRegistry is bundle_and_registry.FederatedRegistry

    assert ft.AirgapExportBlockedError is capsule_export_ops.AirgapExportBlockedError
    assert ft.assert_tablet_export_allowed is capsule_export_ops.assert_tablet_export_allowed
    assert ft.export_bundle is capsule_export_ops.export_bundle
    assert ft.export_proof_capsule is capsule_export_ops.export_proof_capsule
    assert ft.verify_proof_capsule is capsule_export_ops.verify_proof_capsule
    assert ft.import_proof_capsule is capsule_export_ops.import_proof_capsule
    assert ft.export_web_asset_contract_capsule is capsule_export_ops.export_web_asset_contract_capsule
    assert ft.verify_web_asset_contract_capsule is capsule_export_ops.verify_web_asset_contract_capsule
    assert ft.run_web_asset_contract_capsule is capsule_export_ops.run_web_asset_contract_capsule
    assert ft.verify_bundle_merkle_inclusion is capsule_export_ops.verify_bundle_merkle_inclusion

    assert ft.DownstreamActivationReceipt is downstream_activation.DownstreamActivationReceipt
    assert ft._detect_artifact_kind is downstream_activation._detect_artifact_kind
    assert ft._verify_detached_signature_any_keyring is downstream_activation._verify_detached_signature_any_keyring
    assert ft._replay_ast_witnesses_bounded is downstream_activation._replay_ast_witnesses_bounded
    assert ft.verify_downstream_activation_gate is downstream_activation.verify_downstream_activation_gate


def test_facade_line_count_under_ceiling() -> None:
    facade_path = Path(ft.__file__)
    line_count = len(facade_path.read_text(encoding="utf-8").splitlines())
    assert line_count <= 1100, f"Facade must be <= 1100 LOC, got {line_count}"


@pytest.mark.parametrize(
    "module_name",
    [
        "fractalpus.federated_tablets",
        "fractalpus.federated_tablets_cells",
        "fractalpus.federated_tablets_cells.hygiene_and_integrity",
        "fractalpus.federated_tablets_cells.bundle_and_registry",
        "fractalpus.federated_tablets_cells.capsule_export_ops",
        "fractalpus.federated_tablets_cells.downstream_activation",
    ],
)
def test_isolated_import_no_cycles(module_name: str) -> None:
    repo_root = str(Path(ft.__file__).resolve().parent.parent)
    proc = subprocess.run(
        [sys.executable, "-B", "-I", "-c", f"import sys; sys.path.insert(0, {repo_root!r}); import {module_name}"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Import failed for {module_name}: {proc.stderr}"


def test_bundle_sign_verify_registry_supersede_and_prune() -> None:
    keyring = ft.PublisherKeyring({"pub-k1": b"super-secret-signing-key-bytes"})
    t1 = ft.FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="publisher-alpha",
        reason="Initial tablet",
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2027-02-01T00:00:00Z",
        payload=_sample_tablet_payload("rule-001"),
        scope_tags=("core",),
    )
    t1_signed = keyring.sign_bundle(t1, "pub-k1")
    ft.verify_bundle_integrity(t1_signed, keyring=keyring, require_signature=True)

    t2 = ft.FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="publisher-alpha",
        reason="Supersedes initial tablet",
        created_utc="2027-01-02T00:00:00Z",
        expiry_utc="2027-03-01T00:00:00Z",
        payload=_sample_tablet_payload("rule-002"),
        scope_tags=("core",),
        supersedes_bundle_id=t1_signed.bundle_id,
    )
    t2_signed = keyring.sign_bundle(t2, "pub-k1")

    scar = ft.FederatedBundle.create(
        artifact_type="graveyard_scar",
        publisher_id="publisher-alpha",
        reason="Record failure witness",
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2027-01-10T00:00:00Z",
        payload=_sample_scar_payload(),
    )
    scar_signed = keyring.sign_bundle(scar, "pub-k1")

    eval_r = ft.FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="publisher-alpha",
        reason="Record eval pass",
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2027-03-01T00:00:00Z",
        payload=_sample_eval_payload(),
    )
    eval_signed = keyring.sign_bundle(eval_r, "pub-k1")

    def _always_pass(_bundle: ft.FederatedBundle) -> ft.VerificationResult:
        return ft.VerificationResult(passed=True, witness={"checked": True})

    reg = ft.FederatedRegistry(
        tablet_verifier=_always_pass,
        keyring=keyring,
        require_signature=True,
    )
    rec1 = reg.import_bundle(t1_signed, now_utc="2027-01-03T00:00:00Z")
    assert rec1.trust_tier == "locally_verified"

    rec2 = reg.import_bundle(t2_signed, now_utc="2027-01-03T00:00:00Z")
    assert rec2.trust_tier == "locally_verified"
    assert reg.get_record(t1_signed.bundle_id).trust_tier == "superseded"  # type: ignore[union-attr]

    assert reg.import_bundle(scar_signed, now_utc="2027-01-03T00:00:00Z").trust_tier == "locally_verified"
    assert reg.import_bundle(eval_signed, now_utc="2027-01-03T00:00:00Z").trust_tier == "locally_verified"

    prune_report = reg.prune(now_utc="2027-01-15T00:00:00Z")
    assert scar_signed.bundle_id in prune_report.expired_ids
    assert t1_signed.bundle_id in prune_report.superseded_ids
    assert prune_report.active_remaining == 2


def test_hygiene_scan_detects_synthetic_leaks() -> None:
    clean = ft.scan_bundle_hygiene({"note": "clean public content"})
    assert clean == []

    fake_win_path = "C" + ":" + "\\Users\\alice\\project"
    findings = ft.scan_bundle_hygiene({"path": fake_win_path})
    assert any(f.code == "windows_local_path" for f in findings)

    fake_token = "gh" + "p_" + ("A" * 24)
    tok_findings = ft.scan_bundle_hygiene({"note": fake_token})
    assert any(f.code == "github_token" for f in tok_findings)


def test_export_airgap_gate_and_sync_roundtrip(tmp_path: Path) -> None:
    keyring = ft.PublisherKeyring({"pub-k1": b"signing-key-for-export"})
    bundle = ft.FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="publisher-beta",
        reason="Export roundtrip",
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2027-03-01T00:00:00Z",
        payload=_sample_eval_payload(),
    )
    out_file = tmp_path / "sync" / "receipt.json"

    with pytest.raises(ft.AirgapExportBlockedError):
        ft.export_bundle(bundle, out_file, cfg={"federated_tablets": {"export_enabled": False}})

    with pytest.raises(ft.AirgapExportBlockedError):
        ft.export_bundle(
            bundle,
            out_file,
            cfg={"privacy": {"airgap_mode": True}, "federated_tablets": {"export_enabled": True}},
        )

    dest = ft.export_bundle(
        bundle,
        out_file,
        keyring=keyring,
        key_id="pub-k1",
        cfg={"federated_tablets": {"export_enabled": True}},
    )
    assert dest.is_file()

    reg = ft.FederatedRegistry(keyring=keyring, require_signature=True)
    report = reg.sync_from_directory(tmp_path / "sync", now_utc="2027-01-02T00:00:00Z")
    assert report.admitted == [bundle.bundle_id]
    assert report.rejected_hygiene == []
    assert report.rejected_integrity == []


def test_downstream_activation_allows_valid_and_rejects_bad() -> None:
    keyring = ft.PublisherKeyring({"pub-k1": b"activation-gate-key"})
    bundle = ft.FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="publisher-gamma",
        reason="Gate test",
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2027-03-01T00:00:00Z",
        payload=_sample_eval_payload(),
    )
    signed = keyring.sign_bundle(bundle, "pub-k1")

    ok_receipt = ft.verify_downstream_activation_gate(
        signed,
        keyring=keyring,
        require_signature=True,
        now_utc="2027-01-02T00:00:00Z",
    )
    assert ok_receipt.allowed is True
    assert ok_receipt.artifact_kind == "federated_tablet"
    assert ok_receipt.signature_valid is True
    assert ok_receipt.privacy_clean is True

    bad_receipt = ft.verify_downstream_activation_gate({"unknown": True})
    assert bad_receipt.allowed is False
    assert bad_receipt.artifact_kind == "unknown"


def test_cli_self_test_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    rc = ft.main(["--self-test"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "fractalpus.federated_tablets" in out


def test_facade_override_intercepts_export_guard_and_config_loader(tmp_path: Path) -> None:
    bundle = ft.FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="publisher-override",
        reason="Facade override test",
        created_utc="2027-01-01T00:00:00Z",
        expiry_utc="2027-03-01T00:00:00Z",
        payload=_sample_eval_payload(),
    )
    out_file = tmp_path / "override.json"

    calls: list[str] = []
    orig_guard = ft.assert_tablet_export_allowed
    orig_loader = ft._load_tablet_export_cfg

    def _custom_guard(cfg: dict[str, object] | None = None, *, repo_root: Path | str | None = None) -> None:
        calls.append("guard")
        orig_guard(cfg, repo_root=repo_root)

    def _custom_loader(_repo_root: Path | str | None = None) -> dict[str, object]:
        calls.append("loader")
        return {"federated_tablets": {"export_enabled": True}}

    ft.assert_tablet_export_allowed = _custom_guard  # type: ignore[assignment]
    ft._load_tablet_export_cfg = _custom_loader  # type: ignore[assignment]
    try:
        dest = ft.export_bundle(bundle, out_file)
        assert dest.is_file()
    finally:
        ft.assert_tablet_export_allowed = orig_guard
        ft._load_tablet_export_cfg = orig_loader

    assert "guard" in calls
    assert "loader" in calls

