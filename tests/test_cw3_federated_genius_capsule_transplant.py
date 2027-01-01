"""CW-3 (#8441) tests for airlocked GeniusCapsuleV1 export and gated transplant runner."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from fractalpus.federation_consent import record_consent_decision
from fractalpus.tablets_federated.capsule_runner import (
    GeniusCapsuleRunner,
    transplant_and_verify,
)
from fractalpus.tablets_federated.genius_capsule import (
    DEFAULT_GENIUS_CAPSULES_SUBDIR,
    GeniusCapsuleV1,
    GeniusVerifierSpec,
    build_genius_capsule,
    export_genius_capsule,
)
from fractalpus.tablets_federated.schema import (
    DomainPackTablet,
    compute_capsule_id,
)
from fractalpus.tablets_federated.signing import TabletKeyring, TabletTrustPolicy


def _make_keyring(key_id: str = "cw3-test-key") -> TabletKeyring:
    secret = hashlib.sha256(b"cw3-synthetic-hmac-seed").digest()
    return TabletKeyring(hmac_keys={key_id: secret})


def _synth_hf_token() -> str:
    return "hf" + "_" + "aB1cD2eF3gH4iJ5kL6mN"


def _synth_win_user_path() -> str:
    return "C:" + "\\Us" + "ers\\" + "alice\\workspace\\secret.txt"


def _make_tablet(*, title: str = "CW3 Clean Capsule Tablet") -> DomainPackTablet:
    return DomainPackTablet.create(
        domain_pack="general",
        title=title,
        publisher_id="cw3-test-publisher",
        invariants=("verify digest and consent before applying transplant",),
        pitfalls=("never bypass public egress airlock",),
        checklist=("run shadow replay before target write",),
        verifier_hints=("confirm result.json marker",),
        tags=("cw3", "synthetic"),
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2030-01-01T00:00:00Z",
    )


def _make_portal(callable_name: str = "workspace.write_json") -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "plan_id": "cw3-portal-write-result",
        "metadata": {"domain_pack": "general"},
        "nodes": [
            {
                "id": "write_marker",
                "kind": "det",
                "depends_on": [],
                "spec": {
                    "callable": callable_name,
                    "effect_class": "pure",
                    "idempotent": True,
                    "params": {
                        "path": "result.json",
                        "data": {"status": "PASS", "marker": "CW3_OK"},
                    },
                },
            }
        ],
    }


def _make_verifier() -> GeniusVerifierSpec:
    return GeniusVerifierSpec(
        verifier_id="verify-cw3-marker",
        description="Confirm result.json contains expected CW3_OK marker.",
        kind="json_field",
        target="result.json::marker",
        expected="CW3_OK",
        counterfactual_mutant={
            "op": "set_json_field",
            "path": "result.json",
            "field": "marker",
            "value": "MUTATED",
        },
    )


def _build_clean_capsule(keyring: TabletKeyring, key_id: str = "cw3-test-key") -> GeniusCapsuleV1:
    return build_genius_capsule(
        _make_tablet(),
        executable_portals=(_make_portal(),),
        verifiers=(_make_verifier(),),
        keyring=keyring,
        key_id=key_id,
        signature_scheme="hmac-sha256",
        publisher_id="cw3-test-publisher",
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2030-01-01T00:00:00Z",
    )


def _grant_export_consent(repo_root: Path, global_consent: Path) -> None:
    repo_root.mkdir(parents=True, exist_ok=True)
    record_consent_decision(
        repo_root,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
        persist_global=False,
    )


def _resign_raw_capsule(
    raw: dict[str, Any],
    keyring: TabletKeyring,
    key_id: str = "cw3-test-key",
) -> dict[str, Any]:
    body = {k: v for k, v in raw.items() if k not in {"capsule_id", "signature"}}
    updated = dict(raw)
    updated["capsule_id"] = compute_capsule_id(body)
    unsigned = GeniusCapsuleV1.from_dict({**updated, "signature": None})
    updated["signature"] = {
        "algorithm": "hmac-sha256",
        "key_id": key_id,
        "sig_hex": keyring.sign("hmac-sha256", key_id, unsigned.signing_bytes()),
    }
    return updated


def test_export_blocks_synthetic_secret_via_airlock(tmp_path: Path, monkeypatch: Any) -> None:
    """Case 1a: Exporting a capsule with a synthetic secret fails closed via airlock."""
    kr = _make_keyring()
    cap = _build_clean_capsule(kr)
    dirty = cap.to_dict()
    dirty["title"] = f"leak {_synth_hf_token()}"
    dirty = _resign_raw_capsule(dirty, kr)

    repo_root = tmp_path / "repo_secret"
    fed_dir = tmp_path / "fed_secret"
    global_consent = tmp_path / "global_consent.json"
    _grant_export_consent(repo_root, global_consent)

    # Ensure check_github_egress_airlock itself is exercised and blocks the payload.
    from fractalpus.tablets_federated import genius_capsule as gc_mod
    from fractalpus.tablets_federated.scrubber import TabletHygieneReport

    monkeypatch.setattr(
        gc_mod,
        "scan_tablet_hygiene",
        lambda *_a, **_kw: TabletHygieneReport(clean=True, violations=(), digest_sha256="0" * 64),
    )

    receipt = export_genius_capsule(
        repo_root,
        dirty,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        provenance="synthetic_test",
        record_ledger=False,
    )
    assert receipt.status == "REJECTED"
    assert receipt.bytes_written == 0
    assert receipt.reason.startswith("airlock_blocked:")
    assert not (fed_dir / DEFAULT_GENIUS_CAPSULES_SUBDIR).exists()


def test_export_blocks_synthetic_local_path(tmp_path: Path) -> None:
    """Case 1b: Exporting a capsule containing a local host path fails closed with zero writes."""
    kr = _make_keyring()
    cap = _build_clean_capsule(kr)
    dirty = cap.to_dict()
    dirty["title"] = f"path {_synth_win_user_path()}"
    dirty = _resign_raw_capsule(dirty, kr)

    repo_root = tmp_path / "repo_path"
    fed_dir = tmp_path / "fed_path"
    global_consent = tmp_path / "global_consent.json"
    _grant_export_consent(repo_root, global_consent)

    receipt = export_genius_capsule(
        repo_root,
        dirty,
        federation_dir=fed_dir,
        global_consent_path=global_consent,
        provenance="synthetic_test",
        record_ledger=False,
    )
    assert receipt.status == "REJECTED"
    assert receipt.bytes_written == 0
    assert not (fed_dir / DEFAULT_GENIUS_CAPSULES_SUBDIR).exists()


def test_transplant_without_consent_fails_closed(tmp_path: Path) -> None:
    """Case 2: Importing/applying without explicit consent returns applied=False, reason='consent_required'."""
    kr = _make_keyring()
    policy = TabletTrustPolicy(trusted_key_ids=("cw3-test-key",))
    cap = _build_clean_capsule(kr)
    target_ws = tmp_path / "ws_no_consent"

    receipt = transplant_and_verify(
        cap,
        target_ws,
        trust_policy=policy,
        keyring=kr,
        provenance="synthetic_test",
        now_utc="2026-06-01T00:00:00Z",
    )
    assert receipt.applied is False
    assert receipt.reason == "consent_required"
    assert receipt.verification_reason == "consent_required"
    assert receipt.status == "REJECTED"
    assert receipt.portals_executed == 0
    assert not target_ws.exists()


def test_transplant_tampered_digest_fails_closed(tmp_path: Path) -> None:
    """Case 3: Tampered SHA-256 digest fails closed with zero target-repo mutations."""
    kr = _make_keyring()
    policy = TabletTrustPolicy(trusted_key_ids=("cw3-test-key",))
    cap = _build_clean_capsule(kr)
    target_ws = tmp_path / "ws_tampered"
    target_ws.mkdir()
    sentinel = target_ws / "keep.txt"
    sentinel.write_text("unchanged", encoding="utf-8")

    # 3a: Mutated payload causing capsule_id digest mismatch.
    tampered = cap.to_dict()
    tampered["title"] = "tampered title"
    rec_tampered = GeniusCapsuleRunner().run_transplant(
        tampered,
        target_ws,
        trust_policy=policy,
        keyring=kr,
        consent=True,
        provenance="synthetic_test",
        now_utc="2026-06-01T00:00:00Z",
    )
    assert rec_tampered.applied is False
    assert rec_tampered.status == "REJECTED"
    assert rec_tampered.portals_executed == 0
    assert not (target_ws / "result.json").exists()
    assert sentinel.read_text(encoding="utf-8") == "unchanged"

    # 3b: Caller-pinned expected_sha256 mismatch.
    rec_pin_mismatch = transplant_and_verify(
        cap,
        target_ws,
        trust_policy=policy,
        keyring=kr,
        consent=True,
        expected_sha256="0" * 64,
        provenance="synthetic_test",
        now_utc="2026-06-01T00:00:00Z",
    )
    assert rec_pin_mismatch.applied is False
    assert rec_pin_mismatch.status == "REJECTED"
    assert rec_pin_mismatch.reason == "digest_mismatch"
    assert not (target_ws / "result.json").exists()
    assert sentinel.read_text(encoding="utf-8") == "unchanged"


def test_transplant_consented_clean_capsule_shadow_replays_and_applies(tmp_path: Path) -> None:
    """Case 4: Clean, consented, digest-verified capsule runs shadow replay then applies cleanly."""
    kr = _make_keyring()
    policy = TabletTrustPolicy(trusted_key_ids=("cw3-test-key",))
    cap = _build_clean_capsule(kr)
    target_ws = tmp_path / "ws_clean"
    expected_digest = hashlib.sha256(cap.canonical_bytes()).hexdigest()

    receipt = transplant_and_verify(
        cap,
        target_ws,
        trust_policy=policy,
        keyring=kr,
        consent=True,
        expected_sha256=expected_digest,
        provenance="synthetic_test",
        now_utc="2026-06-01T00:00:00Z",
    )
    assert receipt.status == "PASS"
    assert receipt.verified is True
    assert receipt.shadow_replay_passed is True
    assert receipt.applied is True
    assert receipt.reason == "ok"
    assert receipt.portals_passed == 1
    assert receipt.verifiers_passed == 1

    result_file = target_ws / "result.json"
    assert result_file.is_file()
    data = json.loads(result_file.read_text(encoding="utf-8"))
    assert data["marker"] == "CW3_OK"
    assert data["status"] == "PASS"

    receipt_dict = receipt.to_dict()
    assert receipt_dict["applied"] is True
    assert receipt_dict["reason"] == "ok"
    assert receipt_dict["shadow_replay_passed"] is True


def test_transplant_shadow_replay_failure_leaves_target_untouched(tmp_path: Path) -> None:
    """Shadow replay failure blocks apply and keeps target workspace unmodified."""
    kr = _make_keyring()
    policy = TabletTrustPolicy(trusted_key_ids=("cw3-test-key",))
    failing_verifier = GeniusVerifierSpec(
        verifier_id="verify-will-fail",
        description="Expects marker that portal does not write.",
        kind="json_field",
        target="result.json::marker",
        expected="NEVER_WRITTEN",
    )
    cap = build_genius_capsule(
        _make_tablet(),
        executable_portals=(_make_portal(),),
        verifiers=(failing_verifier,),
        keyring=kr,
        key_id="cw3-test-key",
        signature_scheme="hmac-sha256",
        publisher_id="cw3-test-publisher",
        created_utc="2026-01-01T00:00:00Z",
        expiry_utc="2030-01-01T00:00:00Z",
    )
    target_ws = tmp_path / "ws_shadow_fail"

    receipt = transplant_and_verify(
        cap,
        target_ws,
        trust_policy=policy,
        keyring=kr,
        consent=True,
        provenance="synthetic_test",
        now_utc="2026-06-01T00:00:00Z",
    )
    assert receipt.status == "FAIL"
    assert receipt.shadow_replay_passed is False
    assert receipt.applied is False
    assert receipt.reason == "shadow_replay_failed"
    assert not target_ws.exists()
