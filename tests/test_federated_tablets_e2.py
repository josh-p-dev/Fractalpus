"""Contract tests for Epic E-2 zero-trust federated tablets, scars, and eval receipts."""
from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.federated_tablets import (
    ARTIFACT_TYPES,
    EVAL_OUTCOMES,
    SCHEMA_VERSION,
    TRUST_TIERS,
    BundleRecord,
    FederatedBundle,
    FederatedRegistry,
    HygieneViolation,
    HygieneViolationError,
    IntegrityError,
    PruneReport,
    PublisherKeyring,
    SyncReport,
    VerificationResult,
    canonical_json_bytes,
    compute_bundle_id,
    export_bundle,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)

CREATED_UTC = "2026-12-01T00:00:00Z"
NOW_UTC = "2026-12-10T00:00:00Z"
EXPIRY_UTC = "2027-06-01T00:00:00Z"
AFTER_EXPIRY_UTC = "2027-06-02T00:00:00Z"
VALID_SHA256 = "a" * 64


def _tablet_payload(
    *,
    rule_id: str = "disjoint-writer-lock-001",
    domain_tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "rule_id": rule_id,
        "statement": "Each parallel worker owns a strictly disjoint file set.",
        "mechanism": "Validate normalized path ownership before worker launch.",
        "counterexamples": ["Concurrent edits to one module silently overwrite."],
        "verifier_suite": [{"check_id": "disjoint-check", "kind": "unit"}],
        "domain_tags": domain_tags if domain_tags is not None else ["orchestration", "safety"],
    }


def _scar_payload(
    *,
    scar_id: str = "scar-symlink-traversal-002",
    failing_witness: dict[str, Any] | None = None,
    domain_tags: list[str] | None = None,
) -> dict[str, Any]:
    witness = (
        {"test_id": "test_sync_rejects_symlink", "exit_code": 1}
        if failing_witness is None
        else failing_witness
    )
    return {
        "scar_id": scar_id,
        "hypothesis": "Allowing symlinks inside sync directories simplifies shared caches.",
        "failure_mode": "A symlink targeting a parent directory escapes the sync root.",
        "failing_witness": witness,
        "domain_tags": domain_tags if domain_tags is not None else ["security", "filesystem"],
    }


def _eval_payload(
    *,
    benchmark_id: str = "e2-cache-retention-v1",
    manifest_sha256: str = VALID_SHA256,
    outcome: str = "negative",
    domain_tags: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "benchmark_id": benchmark_id,
        "manifest_sha256": manifest_sha256,
        "outcome": outcome,
        "metrics": {"win_rate": 0.41, "loss_rate": 0.59, "n_pairs": 100},
        "domain_tags": domain_tags if domain_tags is not None else ["benchmark", "memory"],
    }


def _make_tablet(
    *,
    rule_id: str = "disjoint-writer-lock-001",
    publisher_id: str = "swarm-alpha",
    reason: str = "Prevent concurrent edits on shared module",
    created_utc: str = CREATED_UTC,
    expiry_utc: str = EXPIRY_UTC,
    scope_tags: tuple[str, ...] = ("coordination", "git"),
    supersedes_bundle_id: str | None = None,
    remote_claims: dict[str, Any] | None = None,
    domain_tags: list[str] | None = None,
) -> FederatedBundle:
    return FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id=publisher_id,
        reason=reason,
        created_utc=created_utc,
        expiry_utc=expiry_utc,
        scope_tags=scope_tags,
        payload=_tablet_payload(rule_id=rule_id, domain_tags=domain_tags),
        supersedes_bundle_id=supersedes_bundle_id,
        remote_claims=remote_claims if remote_claims is not None else {},
    )


def _make_scar(
    *,
    scar_id: str = "scar-symlink-traversal-002",
    failing_witness: dict[str, Any] | None = None,
    created_utc: str = CREATED_UTC,
    expiry_utc: str = EXPIRY_UTC,
) -> FederatedBundle:
    return FederatedBundle.create(
        artifact_type="graveyard_scar",
        publisher_id="swarm-alpha",
        reason="Record falsified symlink sync optimization",
        created_utc=created_utc,
        expiry_utc=expiry_utc,
        scope_tags=("transport", "security"),
        payload=_scar_payload(scar_id=scar_id, failing_witness=failing_witness),
    )


def _make_eval(
    *,
    benchmark_id: str = "e2-cache-retention-v1",
    manifest_sha256: str = VALID_SHA256,
    outcome: str = "negative",
    created_utc: str = CREATED_UTC,
    expiry_utc: str = EXPIRY_UTC,
) -> FederatedBundle:
    return FederatedBundle.create(
        artifact_type="eval_receipt",
        publisher_id="swarm-beta",
        reason="Publish honest benchmark outcome",
        created_utc=created_utc,
        expiry_utc=expiry_utc,
        scope_tags=("evaluation", "rsi"),
        payload=_eval_payload(
            benchmark_id=benchmark_id,
            manifest_sha256=manifest_sha256,
            outcome=outcome,
        ),
    )


def _dynamic_leak_vectors() -> list[tuple[str, str]]:
    """Build synthetic leak strings dynamically so this file stays hygiene-clean."""
    return [
        ("windows_user_path", "".join(["C:", "\\", "Us", "ers", "\\", "al", "ice", "\\secret.txt"])),
        ("windows_d_drive_path", "".join(["D:", "\\", "pr", "ivate", "\\data.json"])),
        ("windows_forward_slash_path", "".join(["C:", "/", "Us", "ers", "/", "al", "ice", "/key"])),
        ("linux_home_path", "".join(["/ho", "me/", "bo", "b/repo"])),
        ("macos_user_path", "".join(["/Us", "ers/", "ca", "rol/.ssh/id"])),
        ("unc_path", "".join(["\\\\", "corp-file", "\\share\\secret"])),
        ("github_token", "".join(["gh", "p_", "A" * 36])),
        ("github_fine_grained_pat", "".join(["github_", "pat_", "B" * 30])),
        ("openai_style_key", "".join(["sk", "-", "C" * 32])),
        ("aws_access_key", "".join(["AK", "IA", "IOSFODNN7EXAMPLE"])),
        ("pem_private_key_header", "".join(["-----", "BEGIN ", "RSA ", "PRIVATE ", "KEY", "-----"])),
        ("bearer_token", "".join(["Bea", "rer ", "tok_" + "X" * 24])),
        ("rfc1918_192", "".join(["192.", "168.", "1.", "42"])),
        ("rfc1918_10", "".join(["10.", "20.", "30.", "40"])),
        ("rfc1918_172", "".join(["172.", "20.", "1.", "5"])),
    ]


def _pass_verifier(bundle: FederatedBundle) -> VerificationResult:
    return VerificationResult(passed=True, witness={"check": "local_ok", "rule": bundle.bundle_id}, duration_ms=1.0)


def _fail_verifier(bundle: FederatedBundle) -> VerificationResult:
    return VerificationResult(passed=False, witness={"check": "local_failed", "rule": bundle.bundle_id}, duration_ms=0.5)


def test_constants_frozen_contract() -> None:
    assert SCHEMA_VERSION == "1.0"
    assert set(ARTIFACT_TYPES) == {"knowledge_tablet", "graveyard_scar", "eval_receipt"}
    assert {"locally_verified", "rejected_local_check", "superseded", "expired"}.issubset(set(TRUST_TIERS))
    assert set(EVAL_OUTCOMES) == {"pass", "fail", "inconclusive", "negative"}


# ---------------------------------------------------------------------------
# (a) Content-Addressing, Tamper Detection & Keyring
# ---------------------------------------------------------------------------


def test_canonical_json_key_order_invariance_and_bundle_id() -> None:
    payload_a = {
        "rule_id": "rule-order-001",
        "statement": "Order does not change digest.",
        "mechanism": "Sorted keys in canonical JSON.",
        "counterexamples": [],
        "verifier_suite": [{"check_id": "c1", "kind": "unit"}],
        "domain_tags": ["core"],
    }
    payload_b = {
        "domain_tags": ["core"],
        "verifier_suite": [{"kind": "unit", "check_id": "c1"}],
        "counterexamples": [],
        "mechanism": "Sorted keys in canonical JSON.",
        "statement": "Order does not change digest.",
        "rule_id": "rule-order-001",
    }
    assert canonical_json_bytes(payload_a) == canonical_json_bytes(payload_b)

    bundle_a = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="swarm-a",
        reason="Verify key-order invariance",
        created_utc=CREATED_UTC,
        expiry_utc=EXPIRY_UTC,
        scope_tags=("core",),
        payload=payload_a,
    )
    bundle_b = FederatedBundle.create(
        artifact_type="knowledge_tablet",
        publisher_id="swarm-a",
        reason="Verify key-order invariance",
        created_utc=CREATED_UTC,
        expiry_utc=EXPIRY_UTC,
        scope_tags=("core",),
        payload=payload_b,
    )
    assert bundle_a.bundle_id == bundle_b.bundle_id
    assert bundle_a.bundle_id == compute_bundle_id(bundle_a.unsigned_body())
    assert bundle_a.to_canonical_json() == bundle_b.to_canonical_json()
    assert bundle_a.bundle_id.startswith("sha256:")
    assert len(bundle_a.bundle_id) == len("sha256:") + 64


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
def test_canonical_json_rejects_non_finite_floats(bad_value: float) -> None:
    with pytest.raises(ValueError):
        canonical_json_bytes({"metric": bad_value})


def test_single_char_payload_mutation_fails_integrity() -> None:
    bundle = _make_tablet()
    tampered = copy.deepcopy(bundle.to_dict())
    tampered["payload"]["statement"] = tampered["payload"]["statement"][:-1] + "?"

    with pytest.raises(IntegrityError):
        verify_bundle_integrity(FederatedBundle.from_dict(tampered))


@pytest.mark.parametrize(
    ("created_utc", "expiry_utc", "reason", "artifact_type"),
    [
        ("2026-12-01T00:00:00+02:00", EXPIRY_UTC, "Non-UTC created", "knowledge_tablet"),
        ("not-a-timestamp", EXPIRY_UTC, "Malformed created", "knowledge_tablet"),
        (CREATED_UTC, "2026-12-01T00:00:00+02:00", "Non-UTC expiry", "knowledge_tablet"),
        (CREATED_UTC, "not-a-timestamp", "Malformed expiry", "knowledge_tablet"),
        (CREATED_UTC, CREATED_UTC, "Equal expiry and created", "knowledge_tablet"),
        (EXPIRY_UTC, CREATED_UTC, "Expiry before created", "knowledge_tablet"),
        (CREATED_UTC, EXPIRY_UTC, "", "knowledge_tablet"),
        (CREATED_UTC, EXPIRY_UTC, "   ", "knowledge_tablet"),
        (CREATED_UTC, EXPIRY_UTC, "Valid reason", "unknown_type"),
    ],
)
def test_invalid_envelope_fields_fail_with_integrity_error(
    created_utc: str,
    expiry_utc: str,
    reason: str,
    artifact_type: str,
) -> None:
    with pytest.raises(IntegrityError):
        FederatedBundle.create(
            artifact_type=artifact_type,
            publisher_id="swarm-alpha",
            reason=reason,
            created_utc=created_utc,
            expiry_utc=expiry_utc,
            scope_tags=("core",),
            payload=_tablet_payload(),
        )


def test_keyring_sign_verify_add_key_and_tamper_rejection() -> None:
    bundle = _make_tablet()
    keyring = PublisherKeyring(keys={"k1": b"alpha-secret-bytes"})
    signed = keyring.sign_bundle(bundle, "k1")

    assert signed.signature is not None
    assert keyring.verify_signature(signed) is True
    verify_bundle_integrity(signed, keyring=keyring, require_signature=True)

    # Dynamic key addition works for rotation.
    keyring.add_key("k2", b"beta-secret-bytes")
    signed_k2 = keyring.sign_bundle(bundle, "k2")
    assert keyring.verify_signature(signed_k2) is True
    verify_bundle_integrity(signed_k2, keyring=keyring, require_signature=True)

    # Wrong key secret rejects signature.
    wrong_keyring = PublisherKeyring(keys={"k1": b"wrong-secret-bytes"})
    assert wrong_keyring.verify_signature(signed) is False
    with pytest.raises(IntegrityError):
        verify_bundle_integrity(signed, keyring=wrong_keyring, require_signature=True)

    # Unknown key_id rejects signature.
    unknown_keyring = PublisherKeyring(keys={"other-key": b"alpha-secret-bytes"})
    assert unknown_keyring.verify_signature(signed) is False
    with pytest.raises(IntegrityError):
        verify_bundle_integrity(signed, keyring=unknown_keyring, require_signature=True)

    # Tampered signed bundle fails integrity check.
    tampered = copy.deepcopy(signed.to_dict())
    tampered["reason"] = tampered["reason"] + "!"
    with pytest.raises(IntegrityError):
        verify_bundle_integrity(FederatedBundle.from_dict(tampered), keyring=keyring, require_signature=True)

    # require_signature=True rejects unsigned bundles.
    with pytest.raises(IntegrityError):
        verify_bundle_integrity(bundle, keyring=keyring, require_signature=True)

    registry = FederatedRegistry(tablet_verifier=_pass_verifier, keyring=keyring, require_signature=True)
    with pytest.raises(IntegrityError):
        registry.import_bundle(bundle, now_utc=NOW_UTC)


# ---------------------------------------------------------------------------
# (b) Fail-Closed Public-Hygiene Redaction Gate (Export AND Import)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("vector_name", "vector_value"), _dynamic_leak_vectors())
def test_hygiene_blocks_all_synthetic_leak_vectors(vector_name: str, vector_value: str) -> None:
    obj = {"nested": {"list": [{"note": f"prefix {vector_value} suffix"}]}}
    violations = scan_bundle_hygiene(obj)
    assert violations, f"Expected hygiene violation for {vector_name}"
    assert all(isinstance(v, HygieneViolation) for v in violations)
    # Violation details must never echo raw secret values.
    for v in violations:
        assert vector_value not in v.detail, f"Raw vector leaked in violation detail for {vector_name}"


def test_hygiene_scans_secret_kv_dict_keys_and_custom_patterns() -> None:
    fake_secret = "".join(["val_", "S" * 16])
    pw_assign = "".join(["pass", "word", "=", fake_secret])
    api_key_name = "".join(["api", "_key"])
    forbidden_marker = "".join(["internal-", "codename-", "999"])

    obj = {
        "nested": [
            {api_key_name: fake_secret},
            {"detail": pw_assign},
            {forbidden_marker: "harmless"},
        ]
    }
    violations = scan_bundle_hygiene(obj, forbidden_patterns=(forbidden_marker,))
    assert len(violations) >= 3
    for v in violations:
        assert fake_secret not in v.detail


def test_hygiene_export_and_import_fail_closed_without_side_effects(tmp_path: Path) -> None:
    leak_token = "".join(["gh", "p_", "Z" * 36])
    dirty_bundle = _make_tablet(reason=f"Bad export carrying {leak_token}")
    dest = tmp_path / "should_not_exist.json"

    with pytest.raises(HygieneViolationError) as export_exc:
        export_bundle(dirty_bundle, dest, cfg={"federated_tablets": {"export_enabled": True}})
    assert isinstance(export_exc.value.violations, tuple)
    assert len(export_exc.value.violations) >= 1
    assert not dest.exists()
    assert leak_token not in str(export_exc.value)
    assert all(leak_token not in v.detail for v in export_exc.value.violations)

    registry = FederatedRegistry(tablet_verifier=_pass_verifier)
    with pytest.raises(HygieneViolationError) as import_exc:
        registry.import_bundle(dirty_bundle, now_utc=NOW_UTC)
    assert len(import_exc.value.violations) >= 1
    assert registry.active_bundles(now_utc=NOW_UTC) == []
    assert registry.get_record(dirty_bundle.bundle_id) is None

    clean_bundle = _make_tablet()
    assert scan_bundle_hygiene(clean_bundle.to_dict()) == []


# ---------------------------------------------------------------------------
# (c) Zero-Trust Remote Self-Grade Rejection
# ---------------------------------------------------------------------------


def test_forged_remote_self_grade_rejected_by_local_verifier() -> None:
    forged = _make_tablet(
        rule_id="unverified-shortcut-999",
        remote_claims={
            "self_certified": True,
            "grade": "PASS",
            "verified_by": "remote_swarm",
        },
    )
    registry = FederatedRegistry(tablet_verifier=_fail_verifier)
    record = registry.import_bundle(forged, now_utc=NOW_UTC)

    assert isinstance(record, BundleRecord)
    assert record.trust_tier == "rejected_local_check"
    assert isinstance(record.verification_witness, dict)
    assert record.verification_witness.get("check") == "local_failed"
    assert registry.active_bundles(now_utc=NOW_UTC) == []


def test_local_verifier_exception_quarantines_bundle() -> None:
    bundle = _make_tablet(rule_id="raising-verifier-rule")

    def _boom(_bundle: FederatedBundle) -> VerificationResult:
        raise RuntimeError("verifier crashed locally")

    registry = FederatedRegistry(tablet_verifier=_boom)
    record = registry.import_bundle(bundle, now_utc=NOW_UTC)

    assert record.trust_tier == "rejected_local_check"
    assert registry.active_bundles(now_utc=NOW_UTC) == []


def test_missing_tablet_verifier_fails_closed() -> None:
    bundle = _make_tablet(
        rule_id="no-verifier-rule",
        remote_claims={"self_certified": True, "grade": "PASS"},
    )
    registry = FederatedRegistry(tablet_verifier=None)
    record = registry.import_bundle(bundle, now_utc=NOW_UTC)

    assert record.trust_tier == "rejected_local_check"
    assert registry.active_bundles(now_utc=NOW_UTC) == []


# ---------------------------------------------------------------------------
# (d) Two-Swarm Export -> Sync -> Local Re-Verify Round-Trip
# ---------------------------------------------------------------------------


def test_two_swarm_export_sync_with_poisoned_neighbors(tmp_path: Path) -> None:
    keyring = PublisherKeyring(keys={"swarm-a-k1": b"shared-e2-signing-secret"})
    sync_dir = tmp_path / "federated_outbox"

    good_tablet = _make_tablet(rule_id="good-rule-001")
    good_scar = _make_scar(scar_id="good-scar-001")
    good_eval = _make_eval(benchmark_id="good-eval-001", outcome="negative")
    bad_tablet = _make_tablet(rule_id="failing-rule-001", remote_claims={"self_certified": True})

    export_bundle(good_tablet, sync_dir / "01_good_tablet.json", keyring=keyring, key_id="swarm-a-k1", cfg={"federated_tablets": {"export_enabled": True}})
    export_bundle(good_scar, sync_dir / "02_bundle_stream.jsonl", keyring=keyring, key_id="swarm-a-k1", append_jsonl=True, cfg={"federated_tablets": {"export_enabled": True}})
    export_bundle(good_eval, sync_dir / "02_bundle_stream.jsonl", keyring=keyring, key_id="swarm-a-k1", append_jsonl=True, cfg={"federated_tablets": {"export_enabled": True}})
    export_bundle(bad_tablet, sync_dir / "03_bad_tablet.json", keyring=keyring, key_id="swarm-a-k1", cfg={"federated_tablets": {"export_enabled": True}})

    # Poisoned neighbor 1: hygiene-violating file.
    leak_path = "".join(["/ho", "me/", "bo", "b/private.key"])
    hygiene_dict = _make_tablet(rule_id="hygiene-leak-001", reason=f"Leaks {leak_path}").to_dict()
    (sync_dir / "04_hygiene_poison.json").write_text(json.dumps(hygiene_dict), encoding="utf-8")

    # Poisoned neighbor 2: tampered/corrupt JSON file.
    tampered_dict = copy.deepcopy(good_tablet.to_dict())
    tampered_dict["payload"]["statement"] = "mutated after signing"
    (sync_dir / "05_tampered.json").write_text(json.dumps(tampered_dict), encoding="utf-8")

    # Poisoned neighbor 3: invalid JSONL line.
    with (sync_dir / "02_bundle_stream.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")

    def _selective_verifier(bundle: FederatedBundle) -> VerificationResult:
        if bundle.payload.get("rule_id") == "good-rule-001":
            return VerificationResult(passed=True, witness={"ok": True}, duration_ms=0.5)
        return VerificationResult(passed=False, witness={"ok": False}, duration_ms=0.2)

    consumer = FederatedRegistry(
        tablet_verifier=_selective_verifier,
        keyring=keyring,
        require_signature=True,
    )
    report = consumer.sync_from_directory(sync_dir, now_utc=NOW_UTC)

    assert isinstance(report, SyncReport)
    assert len(report.admitted) == 3
    assert len(report.rejected_local_check) == 1
    assert len(report.rejected_hygiene) == 1
    assert len(report.rejected_integrity) >= 2

    active_ids = {rec.bundle.bundle_id for rec in consumer.active_bundles(now_utc=NOW_UTC)}
    assert active_ids == {good_tablet.bundle_id, good_scar.bundle_id, good_eval.bundle_id}
    assert bad_tablet.bundle_id not in active_ids


def test_sync_from_directory_rejects_symlinks(tmp_path: Path) -> None:
    sync_dir = tmp_path / "sync_root"
    sync_dir.mkdir()
    outside_file = tmp_path / "outside.json"
    outside_bundle = _make_tablet(rule_id="outside-secret-rule")
    export_bundle(outside_bundle, outside_file, cfg={"federated_tablets": {"export_enabled": True}})

    link_path = sync_dir / "escape_link.json"
    try:
        os.symlink(outside_file, link_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"OS does not permit symlink creation in this environment: {exc}")

    registry = FederatedRegistry(tablet_verifier=_pass_verifier)
    report = registry.sync_from_directory(sync_dir, now_utc=NOW_UTC)

    assert len(report.admitted) == 0
    assert len(report.rejected_integrity) >= 1
    assert registry.active_bundles(now_utc=NOW_UTC) == []


# ---------------------------------------------------------------------------
# (e) graveyard_scar & eval_receipt Validation
# ---------------------------------------------------------------------------


def test_graveyard_scar_requires_non_empty_failing_witness() -> None:
    # Empty dict witness rejected.
    with pytest.raises(IntegrityError):
        _make_scar(failing_witness={})

    # Missing failing_witness field rejected.
    bad_payload = _scar_payload()
    del bad_payload["failing_witness"]
    with pytest.raises(IntegrityError):
        FederatedBundle.create(
            artifact_type="graveyard_scar",
            publisher_id="swarm-alpha",
            reason="Prose-only scar note without witness",
            created_utc=CREATED_UTC,
            expiry_utc=EXPIRY_UTC,
            scope_tags=("safety",),
            payload=bad_payload,
        )

    # Valid witness admitted.
    good_scar = _make_scar(failing_witness={"test_id": "test_x", "exit_code": 1})
    registry = FederatedRegistry()
    rec = registry.import_bundle(good_scar, now_utc=NOW_UTC)
    assert rec.trust_tier == "locally_verified"

    # Optional scar_verifier failure quarantines the scar.
    strict_registry = FederatedRegistry(scar_verifier=_fail_verifier)
    quarantined = strict_registry.import_bundle(good_scar, now_utc=NOW_UTC)
    assert quarantined.trust_tier == "rejected_local_check"
    assert strict_registry.active_bundles(now_utc=NOW_UTC) == []


@pytest.mark.parametrize(
    "bad_sha",
    [
        "A" * 64,        # uppercase
        "a" * 63,        # too short
        "a" * 65,        # too long
        "g" * 64,        # non-hex character
        "",              # empty
    ],
)
def test_eval_receipt_rejects_invalid_manifest_sha256(bad_sha: str) -> None:
    with pytest.raises(IntegrityError):
        _make_eval(manifest_sha256=bad_sha)


def test_eval_receipt_rejects_invalid_outcome() -> None:
    with pytest.raises(IntegrityError):
        _make_eval(outcome="mostly_good")


@pytest.mark.parametrize("outcome", ["pass", "fail", "negative", "inconclusive"])
def test_eval_receipt_preserves_all_honest_outcomes(outcome: str) -> None:
    bundle = _make_eval(benchmark_id=f"bench-{outcome}", outcome=outcome)
    registry = FederatedRegistry()
    rec = registry.import_bundle(bundle, now_utc=NOW_UTC)
    assert rec.trust_tier == "locally_verified"

    active = registry.active_bundles(artifact_type="eval_receipt", now_utc=NOW_UTC)
    assert len(active) == 1
    assert active[0].bundle.payload["outcome"] == outcome


# ---------------------------------------------------------------------------
# (f) Dedup, Supersession Chain + Cycle Guard, & Bi-Temporal Expiry Pruning
# ---------------------------------------------------------------------------


def test_dedup_counts_duplicate_in_sync_report_and_returns_existing_record(tmp_path: Path) -> None:
    bundle = _make_tablet(rule_id="dup-rule-001")
    registry = FederatedRegistry(tablet_verifier=_pass_verifier)

    first = registry.import_bundle(bundle, now_utc=NOW_UTC)
    second = registry.import_bundle(bundle, now_utc=NOW_UTC)
    assert first.bundle.bundle_id == second.bundle.bundle_id
    assert first.admitted_utc == second.admitted_utc

    sync_dir = tmp_path / "dups"
    export_bundle(bundle, sync_dir / "a.json", cfg={"federated_tablets": {"export_enabled": True}})
    export_bundle(bundle, sync_dir / "b.json", cfg={"federated_tablets": {"export_enabled": True}})
    report = registry.sync_from_directory(sync_dir, now_utc=NOW_UTC)
    assert len(report.admitted) == 0
    assert len(report.duplicates) == 2


def test_supersession_chain_and_cycle_guard() -> None:
    bundle_a = _make_tablet(rule_id="chain-rule-v1")
    bundle_b = _make_tablet(rule_id="chain-rule-v2", supersedes_bundle_id=bundle_a.bundle_id)

    registry = FederatedRegistry(tablet_verifier=_pass_verifier)
    registry.import_bundle(bundle_a, now_utc=NOW_UTC)
    rec_b = registry.import_bundle(bundle_b, now_utc=NOW_UTC)

    rec_a = registry.get_record(bundle_a.bundle_id)
    assert rec_a is not None
    assert rec_a.trust_tier == "superseded"
    assert rec_a.superseded_by == bundle_b.bundle_id
    assert rec_b.trust_tier == "locally_verified"

    active_ids = [r.bundle.bundle_id for r in registry.active_bundles(now_utc=NOW_UTC)]
    assert active_ids == [bundle_b.bundle_id]

    # Cycle guard: verify direct cycle detection raises IntegrityError("supersession_cycle_detected")
    # for both self-supersession and an A -> B -> A chain.
    with pytest.raises(IntegrityError, match="supersession_cycle_detected"):
        registry._check_supersession_cycle(bundle_a.bundle_id, bundle_a.bundle_id)
    with pytest.raises(IntegrityError, match="supersession_cycle_detected"):
        registry._check_supersession_cycle(bundle_a.bundle_id, bundle_b.bundle_id)

    # Also verify forged self-supersession rejected on import_bundle.
    self_ref_id = "sha256:" + ("b" * 64)
    self_bundle_dict = _make_tablet(
        rule_id="self-cycle",
        supersedes_bundle_id=self_ref_id,
    ).to_dict()
    self_bundle_dict["bundle_id"] = self_ref_id
    self_bundle_dict["supersedes_bundle_id"] = self_ref_id
    with pytest.raises(IntegrityError):
        registry.import_bundle(self_bundle_dict, now_utc=NOW_UTC)

    # Cycle guard: mutual A -> B -> A cycle via unsigned_body/digest check fails with IntegrityError.
    cycle_a_dict = _make_tablet(rule_id="cycle-a").to_dict()
    cycle_a_id = cycle_a_dict["bundle_id"]
    cycle_b = _make_tablet(rule_id="cycle-b", supersedes_bundle_id=cycle_a_id)
    cycle_a_repointed = _make_tablet(rule_id="cycle-a", supersedes_bundle_id=cycle_b.bundle_id)
    registry.import_bundle(cycle_a_dict, now_utc=NOW_UTC)
    registry.import_bundle(cycle_b, now_utc=NOW_UTC)
    # Re-creating a cycle where A points to B while B already points to A must be rejected.
    with pytest.raises(IntegrityError):
        registry.import_bundle(
            {
                **cycle_a_repointed.to_dict(),
                "bundle_id": cycle_a_id,
            },
            now_utc=NOW_UTC,
        )


def test_bitemporal_expiry_import_and_prune_and_filtering() -> None:
    short_lived = _make_tablet(
        rule_id="short-lived-rule",
        created_utc=CREATED_UTC,
        expiry_utc="2026-12-20T00:00:00Z",
        domain_tags=["alpha"],
    )
    long_lived = _make_tablet(
        rule_id="long-lived-rule",
        created_utc=CREATED_UTC,
        expiry_utc=EXPIRY_UTC,
        domain_tags=["beta"],
    )
    replacement = _make_tablet(
        rule_id="replacement-rule",
        created_utc=CREATED_UTC,
        expiry_utc=EXPIRY_UTC,
        supersedes_bundle_id=long_lived.bundle_id,
        domain_tags=["beta"],
    )
    already_expired = _make_tablet(
        rule_id="already-expired-rule",
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2026-06-01T00:00:00Z",
        domain_tags=["legacy"],
    )

    registry = FederatedRegistry(tablet_verifier=_pass_verifier)

    expired_rec = registry.import_bundle(already_expired, now_utc=NOW_UTC)
    assert expired_rec.trust_tier == "expired"

    registry.import_bundle(short_lived, now_utc=NOW_UTC)
    registry.import_bundle(long_lived, now_utc=NOW_UTC)
    registry.import_bundle(replacement, now_utc=NOW_UTC)

    # Active filtering by artifact_type and domain_tag before short_lived expires.
    beta_active = registry.active_bundles(artifact_type="knowledge_tablet", domain_tag="beta", now_utc=NOW_UTC)
    assert [r.bundle.bundle_id for r in beta_active] == [replacement.bundle_id]

    # Prune after short_lived expires but before replacement expires.
    mid_prune = registry.prune(now_utc="2027-01-01T00:00:00Z")
    assert isinstance(mid_prune, PruneReport)
    assert short_lived.bundle_id in mid_prune.expired_ids
    assert already_expired.bundle_id in mid_prune.expired_ids
    assert long_lived.bundle_id in mid_prune.superseded_ids
    assert mid_prune.active_remaining == 1

    remaining_ids = [r.bundle.bundle_id for r in registry.active_bundles(now_utc="2027-01-01T00:00:00Z")]
    assert remaining_ids == [replacement.bundle_id]

    # Prune after all bundles expire.
    final_prune = registry.prune(now_utc=AFTER_EXPIRY_UTC)
    assert replacement.bundle_id in final_prune.expired_ids
    assert final_prune.active_remaining == 0
    assert registry.active_bundles(now_utc=AFTER_EXPIRY_UTC) == []


def test_order_independent_supersession_reconciliation() -> None:
    bundle_a = _make_tablet(rule_id="perm-rule-v1")
    bundle_b = _make_tablet(rule_id="perm-rule-v2", supersedes_bundle_id=bundle_a.bundle_id)

    reg_ab = FederatedRegistry(tablet_verifier=_pass_verifier)
    reg_ab.import_bundle(bundle_a, now_utc=NOW_UTC)
    reg_ab.import_bundle(bundle_b, now_utc=NOW_UTC)

    reg_ba = FederatedRegistry(tablet_verifier=_pass_verifier)
    reg_ba.import_bundle(bundle_b, now_utc=NOW_UTC)
    reg_ba.import_bundle(bundle_a, now_utc=NOW_UTC)

    for reg in (reg_ab, reg_ba):
        rec_a = reg.get_record(bundle_a.bundle_id)
        rec_b = reg.get_record(bundle_b.bundle_id)
        assert rec_a is not None and rec_b is not None
        assert rec_a.trust_tier == "superseded"
        assert rec_a.superseded_by == bundle_b.bundle_id
        assert rec_b.trust_tier == "locally_verified"
        assert [r.bundle.bundle_id for r in reg.active_bundles(now_utc=NOW_UTC)] == [bundle_b.bundle_id]


def test_active_bundles_default_clock_excludes_expired_without_prune(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.federated_tablets as ft_mod

    expired_later = _make_tablet(
        rule_id="default-clock-expiring",
        created_utc=CREATED_UTC,
        expiry_utc="2026-12-20T00:00:00Z",
    )
    still_valid = _make_tablet(
        rule_id="default-clock-valid",
        created_utc=CREATED_UTC,
        expiry_utc="2027-06-01T00:00:00Z",
    )

    monkeypatch.setattr(ft_mod, "_utc_now_iso", lambda: NOW_UTC)
    registry = FederatedRegistry(tablet_verifier=_pass_verifier)
    registry.import_bundle(expired_later)
    registry.import_bundle(still_valid)

    assert {r.bundle.bundle_id for r in registry.active_bundles()} == {
        expired_later.bundle_id,
        still_valid.bundle_id,
    }

    # Advance default clock past expired_later.expiry_utc with NO prior prune() and NO now_utc arg.
    monkeypatch.setattr(ft_mod, "_utc_now_iso", lambda: "2027-01-01T00:00:00Z")
    active = registry.active_bundles()
    assert [r.bundle.bundle_id for r in active] == [still_valid.bundle_id]


def test_prune_repeated_calls_return_cumulative_sorted_inventory() -> None:
    short_lived = _make_tablet(
        rule_id="cum-short-lived",
        created_utc=CREATED_UTC,
        expiry_utc="2026-12-20T00:00:00Z",
    )
    already_expired = _make_tablet(
        rule_id="cum-already-expired",
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2026-06-01T00:00:00Z",
    )
    old_rule = _make_tablet(rule_id="cum-old-rule")
    new_rule = _make_tablet(rule_id="cum-new-rule", supersedes_bundle_id=old_rule.bundle_id)

    registry = FederatedRegistry(tablet_verifier=_pass_verifier)
    registry.import_bundle(already_expired, now_utc=NOW_UTC)
    registry.import_bundle(short_lived, now_utc=NOW_UTC)
    registry.import_bundle(old_rule, now_utc=NOW_UTC)
    registry.import_bundle(new_rule, now_utc=NOW_UTC)

    prune_ts = "2027-01-01T00:00:00Z"
    first = registry.prune(now_utc=prune_ts)
    second = registry.prune(now_utc=prune_ts)

    expected_expired = sorted([already_expired.bundle_id, short_lived.bundle_id])
    expected_superseded = sorted([old_rule.bundle_id])

    assert first.expired_ids == expected_expired
    assert first.superseded_ids == expected_superseded
    assert first.active_remaining == 1

    assert second.expired_ids == first.expired_ids
    assert second.superseded_ids == first.superseded_ids
    assert second.active_remaining == first.active_remaining
