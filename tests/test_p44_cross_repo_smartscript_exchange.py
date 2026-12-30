"""Comprehensive tests for cross-repo SmartScript v2 capsule exchange (P44-2).

Exercises live entrypoint dispatch on:
- ``fractalpus.federation_v2.cross_repo_compounding_hub``
- ``fractalpus.tablets_federated.federation_bridge``
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.federation_consent import record_consent_decision
from fractalpus.federation_v2.cross_repo_compounding_hub import (
    CrossRepoCompoundingHub,
    compute_pack_signature,
    verify_smartscript_capsule,
)
from fractalpus.federation_v2.hub import canonical_json_bytes, compute_content_hash
from fractalpus.federation_v2.types import BucketAViolationError, IntegrityError
from fractalpus.tablets_federated.federation_bridge import (
    SMARTSCRIPT_CAPSULE_EXPORT_CAPABILITY_ID,
    SMARTSCRIPT_CAPSULE_IMPORT_CAPABILITY_ID,
    export_smartscript_capsule,
    import_smartscript_capsules_via_bridge,
)

SIGNING_KEY = "test-fleet-key"


# ---------------------------------------------------------------------------
# Dynamic synthetic secret / PII / local-path builders (no raw literals)
# ---------------------------------------------------------------------------


def _join(sep: str, parts: tuple[str, ...]) -> str:
    return sep.join(parts)


def _synthetic_api_key() -> str:
    return _join("", ("s", "k", "-", "test", "9876543210", "abcdef123456"))


def _synthetic_secret_value() -> str:
    return _join("", ("sec", "ret_", "fleet_", "token_", "xyz7890123"))


def _synthetic_win_path() -> str:
    return _join("\\", ("C:", "Users", "alice", "workspace", "secret_repo"))


def _synthetic_posix_path() -> str:
    return _join("/", ("", "home", "bob", "projects", "private_app"))


def _synthetic_email() -> str:
    return _join("@", ("tenant.user", "example.com"))


def _synthetic_ssn() -> str:
    return _join("-", ("123", "45", "6789"))


def _make_repo(tmp_path: Path, name: str) -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    return repo


def _sample_smartscript_capsule(*, name: str = "fast-verify-v2", summary: str = "Run targeted lint and tests.") -> dict[str, Any]:
    return {
        "capsule_kind": "smartscript.v2",
        "name": name,
        "summary": summary,
        "payload": {
            "steps": [
                {"id": "lint", "cmd": "ruff check {{target}}"},
                {"id": "test", "cmd": "pytest -q {{test_file}}"},
            ],
            "expected_saved_steps": 3,
        },
        "tags": ["smartscript", "ci"],
    }


def _sample_pattern_capsule(*, name: str = "ps51-semicolon-guard", summary: str = "Use semicolon chaining in PS 5.1.") -> dict[str, Any]:
    return {
        "capsule_kind": "operational_pattern",
        "name": name,
        "summary": summary,
        "payload": {
            "symptom": "Parser error on double ampersand operator.",
            "guard": "Chain commands with semicolon and inspect $LASTEXITCODE.",
        },
        "tags": ["windows", "powershell"],
    }


def _resign_capsule_dict(data: dict[str, Any], *, signing_key: str | None = SIGNING_KEY) -> dict[str, Any]:
    """Recompute SHA-256 content_digest and signature for a mutated capsule dict."""
    unsigned = {k: v for k, v in data.items() if k not in {"content_digest", "signature"}}
    digest = compute_content_hash(unsigned)
    sig = compute_pack_signature(
        depot_version=str(unsigned.get("capsule_format") or unsigned.get("depot_version", "")),
        pack_id=str(unsigned.get("capsule_id") or unsigned.get("pack_id", "")),
        source_repo_hash=str(unsigned.get("source_repo_hash", "")),
        content_digest=digest,
        signing_key=signing_key,
    )
    signed = dict(unsigned)
    signed["content_digest"] = digest
    signed["signature"] = sig
    return signed


def _read_capability_events(repo_root: Path) -> list[dict[str, Any]]:
    ledger = repo_root / ".ops" / "capability_ledger.jsonl"
    if not ledger.is_file():
        return []
    events: list[dict[str, Any]] = []
    for line in ledger.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped:
            events.append(json.loads(stripped))
    return events


# ---------------------------------------------------------------------------
# 1. Enrollment & Cross-Repo Exchange
# ---------------------------------------------------------------------------


def test_enrollment_and_unenrolled_rejection(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")
    repo_c = _make_repo(tmp_path, "repo_c")

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)

    assert not hub.is_repo_enrolled(repo_a)
    assert hub.list_enrolled_repos() == []

    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)

    assert hub.is_repo_enrolled(repo_a)
    assert hub.is_repo_enrolled(repo_b)
    assert not hub.is_repo_enrolled(repo_c)
    assert len(hub.list_enrolled_repos()) == 2

    with pytest.raises(IntegrityError):
        hub.publish_smartscript_capsule(
            repo_c,
            _sample_smartscript_capsule(),
            signing_key=SIGNING_KEY,
            require_enrolled=True,
        )

    with pytest.raises(IntegrityError):
        hub.import_smartscript_capsules(
            repo_c,
            signing_key=SIGNING_KEY,
            require_enrolled=True,
        )


def test_cross_repo_publish_import_and_deduplication(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)

    r1 = hub.publish_smartscript_capsule(
        repo_a,
        _sample_smartscript_capsule(),
        signing_key=SIGNING_KEY,
    )
    r2 = hub.publish_smartscript_capsule(
        repo_a,
        _sample_pattern_capsule(),
        signing_key=SIGNING_KEY,
    )
    assert r1.ok and r2.ok

    first_import = hub.import_smartscript_capsules(repo_b, signing_key=SIGNING_KEY)
    assert first_import.ok
    assert len(first_import.imported) == 2
    assert len(first_import.skipped_duplicate) == 0
    assert len(first_import.rejected_tampered) == 0
    assert len(first_import.rejected_violations) == 0

    imported_dir = repo_b / ".ops" / "smartscripts" / "imported_capsules"
    assert (imported_dir / f"{r1.capsule_id}.json").is_file()
    assert (imported_dir / f"{r2.capsule_id}.json").is_file()

    second_import = hub.import_smartscript_capsules(repo_b, signing_key=SIGNING_KEY)
    assert second_import.ok
    assert len(second_import.imported) == 0
    assert len(second_import.skipped_duplicate) == 2


# ---------------------------------------------------------------------------
# 2. SHA-256 Capsule Signing, Verification & Tamper Rejection
# ---------------------------------------------------------------------------


def test_tamper_rejection_payload_signature_and_digest(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)

    receipt = hub.publish_smartscript_capsule(
        repo_a,
        _sample_smartscript_capsule(),
        signing_key=SIGNING_KEY,
    )
    hub_file = Path(receipt.hub_path)
    original = json.loads(hub_file.read_text(encoding="utf-8"))

    # Sanity check: original verifies cleanly.
    verify_smartscript_capsule(original, signing_key=SIGNING_KEY)

    # 2a. Payload mutation -> IntegrityError & rejected_tampered
    mutated_payload = json.loads(json.dumps(original))
    mutated_payload["summary"] = "Tampered summary text"
    with pytest.raises(IntegrityError):
        verify_smartscript_capsule(mutated_payload, signing_key=SIGNING_KEY)

    hub_file.write_bytes(canonical_json_bytes(mutated_payload))
    report_payload = hub.import_smartscript_capsules(repo_b, signing_key=SIGNING_KEY)
    assert len(report_payload.imported) == 0
    assert len(report_payload.rejected_tampered) == 1

    # 2b. Signature mismatch (mutated signature & wrong signing key)
    mutated_sig = json.loads(json.dumps(original))
    mutated_sig["signature"] = "hmac-sha256:" + ("0" * 64)
    with pytest.raises(IntegrityError):
        verify_smartscript_capsule(mutated_sig, signing_key=SIGNING_KEY)

    with pytest.raises(IntegrityError):
        verify_smartscript_capsule(original, signing_key="wrong-key")

    hub_file.write_bytes(canonical_json_bytes(mutated_sig))
    report_sig = hub.import_smartscript_capsules(repo_b, signing_key=SIGNING_KEY)
    assert len(report_sig.imported) == 0
    assert len(report_sig.rejected_tampered) == 1

    # 2c. Digest mismatch (mutated content_digest / filename stem mismatch)
    mutated_digest = json.loads(json.dumps(original))
    mutated_digest["content_digest"] = "a" * 64
    with pytest.raises(IntegrityError):
        verify_smartscript_capsule(mutated_digest, signing_key=SIGNING_KEY)

    hub_file.write_bytes(canonical_json_bytes(mutated_digest))
    report_digest = hub.import_smartscript_capsules(repo_b, signing_key=SIGNING_KEY)
    assert len(report_digest.imported) == 0
    assert len(report_digest.rejected_tampered) == 1


# ---------------------------------------------------------------------------
# 3. Strict Public/Private Airlock on Publish AND Import
# ---------------------------------------------------------------------------


def test_airlock_redact_true_strips_secrets_paths_and_pii(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)

    api_key = _synthetic_api_key()
    secret_val = _synthetic_secret_value()
    win_path = _synthetic_win_path()
    posix_path = _synthetic_posix_path()
    email = _synthetic_email()
    ssn = _synthetic_ssn()

    dirty_capsule = _sample_smartscript_capsule(
        summary=f"Contact {email} ssn {ssn} at {win_path}",
    )
    dirty_capsule["payload"]["notes"] = f"{api_key} src={posix_path}"
    dirty_capsule["payload"]["secret"] = secret_val

    receipt = hub.publish_smartscript_capsule(
        repo_a,
        dirty_capsule,
        redact=True,
        signing_key=SIGNING_KEY,
    )
    assert receipt.ok
    assert sum(receipt.redaction_summary.values()) > 0

    stored_text = Path(receipt.hub_path).read_text(encoding="utf-8")
    for sensitive in (api_key, secret_val, win_path, posix_path, email, ssn):
        assert sensitive not in stored_text


def test_airlock_redact_false_hard_rejects_sensitive_data(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)

    cases = [
        _synthetic_api_key(),
        f"token={_synthetic_secret_value()}",
        _synthetic_win_path(),
        _synthetic_posix_path(),
        _synthetic_email(),
        _synthetic_ssn(),
    ]
    for sample in cases:
        capsule = _sample_smartscript_capsule(summary=f"Contains {sample}")
        with pytest.raises(BucketAViolationError):
            hub.publish_smartscript_capsule(
                repo_a,
                capsule,
                redact=False,
                signing_key=SIGNING_KEY,
            )


def test_airlock_rejects_desktop_capture_even_when_redact_true(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)

    capsule = _sample_smartscript_capsule()
    capsule["payload"]["artifact"] = ".ops/captures/foo.cul-capture.png"

    with pytest.raises(BucketAViolationError):
        hub.publish_smartscript_capsule(
            repo_a,
            capsule,
            redact=True,
            signing_key=SIGNING_KEY,
        )


def test_import_airlock_rejects_resigned_capsule_with_secret_or_local_path(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)

    receipt = hub.publish_smartscript_capsule(
        repo_a,
        _sample_smartscript_capsule(),
        signing_key=SIGNING_KEY,
    )
    orig_file = Path(receipt.hub_path)
    original = json.loads(orig_file.read_text(encoding="utf-8"))

    # Inject an unredacted synthetic secret & local path, then re-sign with valid digest & HMAC.
    poisoned = json.loads(json.dumps(original))
    poisoned["summary"] = f"Leaked {_synthetic_api_key()} from {_synthetic_win_path()}"
    resigned = _resign_capsule_dict(poisoned, signing_key=SIGNING_KEY)

    with pytest.raises(BucketAViolationError):
        verify_smartscript_capsule(resigned, signing_key=SIGNING_KEY)

    poisoned_file = orig_file.parent / f"{resigned['content_digest']}.json"
    poisoned_file.write_bytes(canonical_json_bytes(resigned))
    orig_file.unlink()

    report = hub.import_smartscript_capsules(repo_b, signing_key=SIGNING_KEY)
    assert len(report.imported) == 0
    assert len(report.rejected_violations) == 1


# ---------------------------------------------------------------------------
# 4. Consent-Gated Bridge Integration
# ---------------------------------------------------------------------------


def test_bridge_blocks_on_denied_consent_without_touching_hub(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    global_consent = tmp_path / "global_consent.json"
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")

    record_consent_decision(
        repo_a,
        consent_state="declined",
        scope="none",
        global_consent_path=global_consent,
    )
    record_consent_decision(
        repo_b,
        consent_state="declined",
        scope="none",
        global_consent_path=global_consent,
    )

    exp = export_smartscript_capsule(
        repo_a,
        _sample_smartscript_capsule(),
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        signing_key=SIGNING_KEY,
        require_enrolled=False,
    )
    assert exp["status"] == "BLOCKED"
    assert not hub_dir.exists()

    imp = import_smartscript_capsules_via_bridge(
        repo_b,
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        signing_key=SIGNING_KEY,
        require_enrolled=False,
    )
    assert imp["status"] == "BLOCKED"
    assert not hub_dir.exists()


def test_bridge_granted_consent_end_to_end_and_ledger_events(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    global_consent = tmp_path / "global_consent.json"
    repo_a = _make_repo(tmp_path, "repo_a")
    repo_b = _make_repo(tmp_path, "repo_b")

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)
    hub.enroll_repo(repo_b)

    record_consent_decision(
        repo_a,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )
    record_consent_decision(
        repo_b,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )

    exp = export_smartscript_capsule(
        repo_a,
        _sample_smartscript_capsule(),
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        signing_key=SIGNING_KEY,
        require_enrolled=True,
    )
    assert exp["status"] == "EXPORTED"
    assert exp["capsule_id"]

    imp = import_smartscript_capsules_via_bridge(
        repo_b,
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        signing_key=SIGNING_KEY,
        require_enrolled=True,
    )
    assert imp["status"] == "IMPORTED"
    assert len(imp["imported"]) == 1

    repo_a_caps = {e.get("capability_id") for e in _read_capability_events(repo_a)}
    repo_b_caps = {e.get("capability_id") for e in _read_capability_events(repo_b)}
    assert SMARTSCRIPT_CAPSULE_EXPORT_CAPABILITY_ID in repo_a_caps
    assert SMARTSCRIPT_CAPSULE_IMPORT_CAPABILITY_ID in repo_b_caps


def test_bridge_strict_airlock_rejection_returns_rejected(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub"
    global_consent = tmp_path / "global_consent.json"
    repo_a = _make_repo(tmp_path, "repo_a")

    hub = CrossRepoCompoundingHub(hub_dir=hub_dir)
    hub.enroll_repo(repo_a)

    record_consent_decision(
        repo_a,
        consent_state="granted",
        scope="all_local_repos",
        global_consent_path=global_consent,
    )

    dirty = _sample_smartscript_capsule(summary=f"Secret {_synthetic_api_key()}")
    exp = export_smartscript_capsule(
        repo_a,
        dirty,
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        redact=False,
        signing_key=SIGNING_KEY,
        require_enrolled=True,
    )
    assert exp["status"] == "REJECTED"
    assert exp["reason"] == "airlock_violation"
