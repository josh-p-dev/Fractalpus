"""Behavioral tests for P53: GeniusCapsuleV1 airlock, tamper-evidence, and Shift N->N+1 handoff."""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import pytest

import fractalpus.capsules as capsules_pkg
from fractalpus.capsules.airlock import (
    REDACTED_PATH_TOKEN,
    REDACTED_PII_TOKEN,
    REDACTED_SECRET_TOKEN,
    CapsuleAirlockError,
    audit_capsule_airlock,
    enforce_capsule_airlock,
    redact_capsule_payload,
)
from fractalpus.capsules.genius_capsule_v1 import (
    CapsuleHygieneError,
    CapsuleValidationError,
    GeniusCapsuleV1,
    canonical_json_bytes,
    export_genius_capsule,
    inspect_capsule,
    load_genius_capsule,
    pack_genius_capsule,
    save_genius_capsule,
    sign_capsule,
)
from fractalpus.capsules.genius_capsule_v1 import (
    verify_capsule as verify_executable_capsule,
)
from fractalpus.capsules.handoff import (
    SHIFT_HANDOFF_SCHEMA_VERSION,
    CapsuleVerificationError,
    HandoffCapsuleV1,
    ShiftHandoffState,
    export_capsule,
    export_shift_handoff_capsule,
    import_capsule,
    import_shift_handoff_capsule,
    inspect_handoff_capsule,
    load_capsule,
    verify_capsule,
    verify_shift_handoff_capsule,
)


def _synth_openrouter_key() -> str:
    return "s" + "k-or-v1-" + "abc123456789xyz"


def _synth_github_token() -> str:
    return "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0"


def _synth_aws_key() -> str:
    return "AK" + "IA" + "0123456789ABCDEF"


def _synth_win_user_path() -> str:
    return "C:" + "\\Us" + "ers\\" + "alice\\proj\\repo"


def _synth_macos_user_path() -> str:
    return "/Us" + "ers/" + "alice/workspace/repo"


def _synth_linux_home_path() -> str:
    return "/ho" + "me/" + "alice/work/repo"


def _synth_unc_path() -> str:
    return "\\\\" + "fileserver\\private_share\\dump.txt"


def _synth_internal_capture_path() -> str:
    return ".o" + "ps/cap" + "tures/screen.png"


def _synth_personal_email() -> str:
    return "alice.dev" + "@" + "acme-corp.io"


def _synth_safe_emails() -> tuple[str, ...]:
    return (
        "alice" + "@" + "example.com",
        "noreply" + "@" + "fractalpus.dev",
        "bot" + "@" + "users.noreply.github.com",
    )


def _sample_tablet() -> dict[str, Any]:
    return {
        "schema_version": "1.0",
        "title": "P53 Arrival Tablet",
        "invariants": ["Fail closed on tamper", "Zero leakage across shifts"],
        "checklist": ["Verify Merkle root", "Verify HMAC-SHA256 signature"],
    }


def _sample_portal() -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "plan_id": "portal-p53-roundtrip",
        "nodes": [
            {"id": "n1", "kind": "det", "depends_on": [], "spec": {"command": ["pytest", "-q"]}},
            {
                "id": "n2",
                "kind": "jev_s1",
                "depends_on": ["n1"],
                "spec": {"wire_type": "noul", "prompt": "verify invariants"},
            },
        ],
    }


def _sample_squad() -> dict[str, Any]:
    return {
        "squad_id": "squad-p53",
        "roles": [
            {"role": "builder", "tier": "L3"},
            {"role": "verifier", "tier": "L3"},
        ],
        "parameters": {"disjoint_ownership": True},
    }


def _sample_verifier() -> dict[str, Any]:
    return {
        "verifier_id": "verify-p53",
        "command": ["pytest", "-q", "tests/test_p53_genius_capsule_airlock_handoff.py"],
        "expected_exit_code": 0,
        "expected_sha256": "a" * 64,
        "artifact_hashes": {"capsule": "sha256:" + ("b" * 64)},
    }


def _sample_shift_state(shift_index: int = 3) -> ShiftHandoffState:
    return ShiftHandoffState(
        shift_index=shift_index,
        verified_ground_truth={
            "branch": "p53/airlock-handoff",
            "tests_green": True,
            "verified_commits": ["1111aaaa", "2222bbbb"],
        },
        active_runway={
            "next_step": "merge_pr",
            "open_issues": [5353],
            "blockers": [],
        },
        exact_cids={
            "l0_cid": "cid-l0-001",
            "l1_cid": "cid-l1-002",
            "l2_cid": "cid-l2-003",
        },
        rotation_chain=("shift-1", "shift-2", "shift-3"),
    )


# ---------------------------------------------------------------------------
# 1. Airlock secret, PII, and machine-local path detection & redaction
# ---------------------------------------------------------------------------


def test_airlock_detects_and_redacts_secrets_pii_paths_across_nested_containers() -> None:
    secret_key = _synth_openrouter_key()
    gh_tok = _synth_github_token()
    aws_key = _synth_aws_key()
    win_path = _synth_win_user_path()
    mac_path = _synth_macos_user_path()
    linux_path = _synth_linux_home_path()
    unc_path = _synth_unc_path()
    cap_path = _synth_internal_capture_path()
    personal_email = _synth_personal_email()
    safe_email_a, safe_email_b, safe_email_c = _synth_safe_emails()

    dirty_payload: dict[str, Any] = {
        "secrets_list": [secret_key, gh_tok, f"prefix {aws_key} suffix"],
        "api_key": "raw-credential-value-999",
        "personal_email": personal_email,
        "phone_number": "+1-555-0199",
        "notes": f"contact {personal_email} or {safe_email_a}",
        "safe_contacts": [safe_email_a, safe_email_b, safe_email_c],
        "paths_tuple": (win_path, mac_path, linux_path, unc_path, cap_path),
        "tags_set": {secret_key, personal_email, "clean-tag"},
        "frozen_paths": frozenset({linux_path, "relative/path.py"}),
        f"key:{secret_key}": "value-under-secret-key",
        f"key:{personal_email}": "value-under-email-key",
        f"key:{win_path}": "value-under-path-key",
    }

    report = audit_capsule_airlock(dirty_payload)
    assert not report.clean
    categories = {f.category for f in report.findings}
    codes = {f.code for f in report.findings}
    assert {"secret", "pii", "local_path"}.issubset(categories)
    assert "pii_email" in codes
    assert "sensitive_pii_key:personal_email" in codes
    assert "sensitive_pii_key:phone_number" in codes
    assert "openrouter_api_key" in codes
    assert "windows_user_path" in codes

    redacted, initial = redact_capsule_payload(dirty_payload)
    assert not initial.clean
    post_report = audit_capsule_airlock(redacted)
    assert post_report.clean, f"Residual leaks after redaction: {post_report.findings}"

    assert redacted["api_key"] == REDACTED_SECRET_TOKEN
    assert redacted["personal_email"] == REDACTED_PII_TOKEN
    assert redacted["phone_number"] == REDACTED_PII_TOKEN
    assert REDACTED_PII_TOKEN in redacted["notes"]
    assert safe_email_a in redacted["notes"]
    assert redacted["safe_contacts"] == [safe_email_a, safe_email_b, safe_email_c]
    assert all(REDACTED_PATH_TOKEN in p for p in redacted["paths_tuple"])
    assert "clean-tag" in redacted["tags_set"]
    assert REDACTED_SECRET_TOKEN in redacted["tags_set"]
    assert REDACTED_PII_TOKEN in redacted["tags_set"]
    assert "relative/path.py" in redacted["frozen_paths"]
    assert REDACTED_PATH_TOKEN in redacted["frozen_paths"]

    # Mapping keys containing secrets/emails/paths must also be redacted
    assert all(secret_key not in str(k) for k in redacted)
    assert all(personal_email not in str(k) for k in redacted)
    assert all(win_path not in str(k) for k in redacted)


def test_airlock_ignores_safe_placeholder_and_noreply_emails() -> None:
    payload = {
        "contacts": list(_synth_safe_emails()),
        "description": f"Send reports to {_synth_safe_emails()[1]}",
    }
    report = audit_capsule_airlock(payload)
    assert report.clean
    assert report.findings == ()


def test_airlock_fail_closed_on_unredactable_binary_payload() -> None:
    payload = {"blob": b"\x00\x01\x02raw-bytes"}
    with pytest.raises(CapsuleAirlockError) as exc_info:
        redact_capsule_payload(payload)
    assert any(f.code == "raw_binary" for f in exc_info.value.findings)

    with pytest.raises(CapsuleAirlockError):
        enforce_capsule_airlock(payload, redact=True)


# ---------------------------------------------------------------------------
# 2. Lossless GeniusCapsuleV1 round-trip + integrated airlock scrubbing
# ---------------------------------------------------------------------------


def test_genius_capsule_v1_lossless_roundtrip_and_airlock_integration(tmp_path: Path) -> None:
    signing_key = "test-signing-key-p53-v1"
    dirty_tablet = _sample_tablet()
    dirty_tablet["leaked_note"] = (
        f"key={_synth_openrouter_key()} mail={_synth_personal_email()} path={_synth_win_user_path()}"
    )

    # fail_on_unsanitized=True must reject fail-closed
    with pytest.raises(CapsuleHygieneError):
        pack_genius_capsule(
            arrival_tablet=dirty_tablet,
            portal=_sample_portal(),
            squad_cartridge=_sample_squad(),
            verifier_spec=_sample_verifier(),
            title="P53 Airlock Reject Test",
            fail_on_unsanitized=True,
        )

    # Default scrub=True scrubs via tablet scrubber + System-0 airlock and attests both
    packed = pack_genius_capsule(
        arrival_tablet=dirty_tablet,
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        title="P53 Scrubbed Capsule",
        domain_pack="security",
        publisher_id="p53-suite",
        scope="intra_repo",
        scrub=True,
        fail_on_unsanitized=False,
    )
    assert packed.hygiene_attestation["clean"] is True
    assert packed.hygiene_attestation["redactions_count"] > 0
    assert "airlock_audit_sha256" in packed.hygiene_attestation
    assert _synth_openrouter_key() not in packed.arrival_tablet["leaked_note"]
    assert _synth_personal_email() not in packed.arrival_tablet["leaked_note"]
    assert _synth_win_user_path() not in packed.arrival_tablet["leaked_note"]

    signed = sign_capsule(packed, signing_key, key_id="p53-k1")
    out_file = tmp_path / "genius_capsule.json"
    written = save_genius_capsule(signed, out_file)
    assert written > 0

    loaded = load_genius_capsule(out_file)
    assert loaded == signed
    assert loaded.canonical_bytes() == signed.canonical_bytes()

    ver = verify_executable_capsule(loaded, signing_key=signing_key, require_signature=True)
    assert ver.valid
    assert ver.signature_valid
    assert ver.hygiene_clean
    assert ver.capsule_id == signed.capsule_id

    summary = inspect_capsule(loaded)
    assert summary.capsule_id == signed.capsule_id
    assert summary.signature_summary["signed"] is True
    assert summary.signature_summary["key_id"] == "p53-k1"

    export_path = tmp_path / "exported_genius.json"
    receipt = export_genius_capsule(signed, export_path, scope="intra_repo")
    assert receipt.exported is True
    assert receipt.bytes_written > 0
    assert load_genius_capsule(export_path) == signed


# ---------------------------------------------------------------------------
# 3. Shift N -> Parent -> Shift N+1 handoff capsules & legacy compatibility
# ---------------------------------------------------------------------------


def test_shift_handoff_state_strict_schema_validation() -> None:
    valid = _sample_shift_state(shift_index=0)
    roundtripped = ShiftHandoffState.from_dict(valid.to_dict())
    assert roundtripped == valid

    # Reject bool for shift_index
    bad_bool = valid.to_dict()
    bad_bool["shift_index"] = True
    with pytest.raises(CapsuleValidationError):
        ShiftHandoffState.from_dict(bad_bool)

    # Reject negative shift_index
    bad_neg = valid.to_dict()
    bad_neg["shift_index"] = -1
    with pytest.raises(CapsuleValidationError):
        ShiftHandoffState.from_dict(bad_neg)

    # Reject wrong schema_version
    bad_ver = valid.to_dict()
    bad_ver["schema_version"] = "shift_handoff.v999"
    with pytest.raises(CapsuleValidationError):
        ShiftHandoffState.from_dict(bad_ver)

    # Reject non-mapping ground truth
    bad_gt = valid.to_dict()
    bad_gt["verified_ground_truth"] = ["not-a-dict"]
    with pytest.raises(CapsuleValidationError):
        ShiftHandoffState.from_dict(bad_gt)

    # Reject empty string in rotation_chain
    bad_chain = valid.to_dict()
    bad_chain["rotation_chain"] = ["shift-1", "   "]
    with pytest.raises(CapsuleValidationError):
        ShiftHandoffState.from_dict(bad_chain)


def test_shift_handoff_capsule_lossless_roundtrip_and_import(tmp_path: Path) -> None:
    signing_key = "shift-handoff-hmac-secret-p53"
    state = _sample_shift_state(shift_index=4)
    capsule_file = tmp_path / "shift_4_to_5.capsule.json"

    exported = export_shift_handoff_capsule(
        state,
        source_project="fractalpus-shift-4",
        target_project="fractalpus-shift-5",
        scars=[{"id": "scar-1", "lesson": "always run ruff and pytest"}],
        calibration_priors={"confidence_floor": 0.85},
        smartscripts=[{"id": "ss-1", "steps": ["verify", "merge"]}],
        key_id="shift-k1",
        signing_key=signing_key,
        output_path=capsule_file,
    )
    assert capsule_file.is_file()
    assert exported.shift_handoff is not None
    assert exported.shift_handoff["schema_version"] == SHIFT_HANDOFF_SCHEMA_VERSION

    loaded = load_capsule(capsule_file)
    assert isinstance(loaded, HandoffCapsuleV1)
    assert loaded == exported

    ver = verify_shift_handoff_capsule(capsule_file, signing_key=signing_key)
    assert ver.valid
    assert ver.signature_valid
    assert ver.hygiene_clean

    summary = inspect_handoff_capsule(loaded)
    assert summary["shift_handoff_schema_version"] == SHIFT_HANDOFF_SCHEMA_VERSION
    assert summary["shift_index"] == 4
    assert summary["airlock_clean"] is True

    import_root = tmp_path / "shift_5_workspace"
    receipt, imported_state = import_shift_handoff_capsule(
        capsule_file,
        target_dir=import_root,
        signing_key=signing_key,
        expected_target_project="fractalpus-shift-5",
    )
    assert receipt.imported is True
    assert imported_state == state
    assert imported_state.verified_ground_truth == state.verified_ground_truth
    assert imported_state.active_runway == state.active_runway
    assert imported_state.exact_cids == state.exact_cids
    assert imported_state.shift_index == 4
    assert imported_state.rotation_chain == ("shift-1", "shift-2", "shift-3")

    written_state_path = Path(receipt.imported_dir) / "shift_handoff.json"
    assert written_state_path.is_file()
    disk_state = ShiftHandoffState.from_dict(json.loads(written_state_path.read_text("utf-8")))
    assert disk_state == state


def test_legacy_handoff_capsule_without_shift_handoff_remains_backwards_compatible(
    tmp_path: Path,
) -> None:
    signing_key = "legacy-hmac-key-p53"
    legacy_cap = export_capsule(
        source_project="proj-a",
        target_project="proj-b",
        scars=[{"id": "s1", "note": "legacy scar"}],
        calibration_priors={"alpha": 1},
        smartscripts=[{"id": "cmd-1", "cmd": "pytest -q"}],
        key_id="legacy-k1",
        signing_key=signing_key,
    )
    assert legacy_cap.shift_handoff is None
    assert "shift_handoff" not in legacy_cap.canonical_payload_dict()

    ver_general = verify_capsule(legacy_cap, signing_key=signing_key)
    assert ver_general.valid

    receipt = import_capsule(
        legacy_cap,
        target_dir=tmp_path / "legacy_import",
        signing_key=signing_key,
        expected_target_project="proj-b",
    )
    assert receipt.imported is True

    # Shift-specific verifier and importer must reject a legacy capsule missing shift_handoff
    ver_shift = verify_shift_handoff_capsule(legacy_cap, signing_key=signing_key)
    assert not ver_shift.valid
    assert ver_shift.status == "invalid_schema"

    with pytest.raises(CapsuleVerificationError):
        import_shift_handoff_capsule(
            legacy_cap,
            target_dir=tmp_path / "shift_import_should_fail",
            signing_key=signing_key,
        )


# ---------------------------------------------------------------------------
# 4. Tamper-evident checksum rejection & fail-closed airlock on signed import
# ---------------------------------------------------------------------------


def test_tamper_evident_rejection_for_genius_capsule_v1() -> None:
    signing_key = "tamper-test-key-v1"
    cap = pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        title="Tamper Target",
        signing_key=signing_key,
        key_id="k1",
    )
    base_dict = cap.to_dict()

    # 1) Mutate merkle_root
    mut_merkle = copy.deepcopy(base_dict)
    mut_merkle["merkle_root"] = "f" * 64
    res_merkle = verify_executable_capsule(mut_merkle, signing_key=signing_key)
    assert not res_merkle.valid

    # 2) Mutate section contents
    mut_sec = copy.deepcopy(base_dict)
    mut_sec["arrival_tablet"]["title"] = "Tampered Title"
    res_sec = verify_executable_capsule(mut_sec, signing_key=signing_key)
    assert not res_sec.valid

    # 3) Mutate HMAC-SHA256 signature
    mut_sig = copy.deepcopy(base_dict)
    mut_sig["signature"]["sig_hex"] = "0" * 64
    res_sig = verify_executable_capsule(mut_sig, signing_key=signing_key)
    assert not res_sig.valid
    assert not res_sig.signature_valid


def test_tamper_evident_rejection_for_shift_handoff_capsule(tmp_path: Path) -> None:
    signing_key = "shift-tamper-key-p53"
    cap = export_shift_handoff_capsule(
        _sample_shift_state(shift_index=2),
        source_project="src",
        target_project="dst",
        signing_key=signing_key,
        key_id="k2",
    )
    base_dict = cap.to_dict()

    # 1) Mutate payload_sha256
    mut_sha = copy.deepcopy(base_dict)
    mut_sha["payload_sha256"] = "e" * 64
    assert not verify_shift_handoff_capsule(mut_sha, signing_key=signing_key).valid

    # 2) Mutate shift_handoff field
    mut_shift = copy.deepcopy(base_dict)
    mut_shift["shift_handoff"]["shift_index"] = 99
    assert not verify_shift_handoff_capsule(mut_shift, signing_key=signing_key).valid

    # 3) Mutate HMAC-SHA256 signature
    mut_sig = copy.deepcopy(base_dict)
    mut_sig["signature_hmac_sha256"] = "0" * 64
    res_sig = verify_shift_handoff_capsule(mut_sig, signing_key=signing_key)
    assert not res_sig.valid
    assert not res_sig.signature_valid

    with pytest.raises(CapsuleVerificationError):
        import_shift_handoff_capsule(
            mut_shift,
            target_dir=tmp_path / "tampered_import",
            signing_key=signing_key,
        )


def test_fail_closed_airlock_rejects_import_even_when_capsule_is_validly_signed(
    tmp_path: Path,
) -> None:
    signing_key = "valid-signer-key-p53"
    leaked_shift = _sample_shift_state(shift_index=7).to_dict()
    leaked_shift["verified_ground_truth"]["leaked_token"] = _synth_openrouter_key()
    leaked_shift["active_runway"]["owner_email"] = _synth_personal_email()

    canonical_payload = {
        "schema_version": "genius_capsule.v1",
        "source_project": "src-signed-leak",
        "target_project": "dst-signed-leak",
        "created_at_utc": "2026-12-30T12:00:00Z",
        "expires_at_utc": None,
        "scars": [],
        "calibration_priors": {},
        "smartscripts": [],
        "shift_handoff": leaked_shift,
    }
    payload_sha256 = hashlib.sha256(canonical_json_bytes(canonical_payload)).hexdigest()
    unsigned = HandoffCapsuleV1(
        schema_version="genius_capsule.v1",
        capsule_id=f"sha256:{payload_sha256}",
        source_project="src-signed-leak",
        target_project="dst-signed-leak",
        created_at_utc="2026-12-30T12:00:00Z",
        expires_at_utc=None,
        key_id="k-leak",
        scars=(),
        calibration_priors={},
        smartscripts=(),
        payload_sha256=payload_sha256,
        signature_hmac_sha256=None,
        shift_handoff=leaked_shift,
    )
    valid_sig = (
        hmac.new(signing_key.encode("utf-8"), unsigned.signing_payload_bytes(), hashlib.sha256)
        .hexdigest()
        .lower()
    )
    validly_signed_leaked = HandoffCapsuleV1.from_dict(
        {**unsigned.to_dict(), "signature_hmac_sha256": valid_sig}
    )

    ver = verify_shift_handoff_capsule(validly_signed_leaked, signing_key=signing_key)
    assert not ver.valid
    assert ver.status == "airlock_rejected"
    assert ver.signature_valid is True
    assert ver.hygiene_clean is False

    import_dir = tmp_path / "should_remain_empty"
    with pytest.raises(CapsuleAirlockError):
        import_shift_handoff_capsule(
            validly_signed_leaked,
            target_dir=import_dir,
            signing_key=signing_key,
        )
    assert not import_dir.exists()


# ---------------------------------------------------------------------------
# 5. Live fractalpus.capsules entrypoint dispatch on real temp files
# ---------------------------------------------------------------------------


def test_live_capsules_package_entrypoint_dispatch_on_temp_files(tmp_path: Path) -> None:
    key = "entrypoint-dispatch-key"

    # Executable GeniusCapsuleV1 through fractalpus.capsules
    exec_cap = capsules_pkg.pack_genius_capsule(
        arrival_tablet=_sample_tablet(),
        portal=_sample_portal(),
        squad_cartridge=_sample_squad(),
        verifier_spec=_sample_verifier(),
        title="Entrypoint Exec Capsule",
        signing_key=key,
        key_id="ep-1",
    )
    exec_path = tmp_path / "exec_capsule.json"
    capsules_pkg.save_capsule(exec_cap, exec_path)
    loaded_exec = capsules_pkg.load_capsule(exec_path)
    assert isinstance(loaded_exec, GeniusCapsuleV1)
    assert capsules_pkg.verify_capsule(exec_path, signing_key=key).valid

    # HandoffCapsuleV1 through fractalpus.capsules
    handoff_path = tmp_path / "handoff_capsule.json"
    handoff_cap = capsules_pkg.export_capsule(
        source_project="ep-src",
        target_project="ep-dst",
        scars=[{"id": "ep-scar", "summary": "verified via live entrypoint"}],
        signing_key=key,
        key_id="ep-2",
        output_path=handoff_path,
    )
    loaded_handoff = capsules_pkg.load_capsule(handoff_path)
    assert isinstance(loaded_handoff, HandoffCapsuleV1)
    assert loaded_handoff == handoff_cap
    assert capsules_pkg.verify_capsule(handoff_path, signing_key=key).valid
