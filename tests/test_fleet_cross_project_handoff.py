"""Live behavioral tests for cross-project task handoff over the Bucket-A airlock."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.fleet.cross_project_handoff import (
    INBOX_REL,
    PROCESSED_REL,
    RECEIPTS_REL,
    SCHEMA_VERSION,
    BucketAAirlockError,
    CrossProjectHandoffRelay,
    HandoffIntegrityError,
    validate_safe_token,
)


def test_two_repo_round_trip(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    relay = CrossProjectHandoffRelay()

    dispatched = relay.dispatch_handoff(
        source_repo="org/repo-a",
        target_repo_path=repo_b,
        target_repo="org/repo-b",
        source_visibility="private",
        target_visibility="private",
        task_title="Implement parser update",
        task_instructions="Add support for schema v1.0 envelopes.",
        context_payload={"priority": "P1", "tags": ["fleet", "airlock"]},
        handoff_id="handoff-rt-001",
        correlation_id="corr-rt-001",
    )

    assert dispatched.schema_version == SCHEMA_VERSION
    assert dispatched.handoff_id == "handoff-rt-001"
    assert dispatched.correlation_id == "corr-rt-001"
    assert len(dispatched.content_sha256) == 64

    inbox_file = repo_b / INBOX_REL / "handoff-rt-001.json"
    assert inbox_file.is_file()

    # Poll leaves the envelope in inbox
    polled = relay.poll_inbox(repo_b)
    assert len(polled) == 1
    assert polled[0].handoff_id == "handoff-rt-001"
    assert inbox_file.is_file()

    # Consume archives it to processed/
    consumed = relay.consume_inbox(repo_b, verify_integrity=True, archive_processed=True)
    assert len(consumed) == 1
    assert consumed[0].content_sha256 == dispatched.content_sha256
    assert not inbox_file.exists()
    assert (repo_b / PROCESSED_REL / "handoff-rt-001.json").is_file()

    # Emit completion receipt back to repo_a
    receipt = relay.acknowledge_receipt(
        source_repo_path=repo_a,
        envelope=consumed[0],
        status="completed",
        summary="Parser update landed and verified.",
        artifacts=["fractalpus/fleet/cross_project_handoff.py"],
        metadata={"tests_passed": True},
        receipt_id="receipt-rt-001",
    )

    receipt_file = repo_a / RECEIPTS_REL / "receipt-rt-001.json"
    assert receipt_file.is_file()

    verified = relay.verify_receipt(receipt_file, expected_correlation_id="corr-rt-001")
    assert verified.receipt_id == receipt.receipt_id
    assert verified.handoff_id == dispatched.handoff_id
    assert verified.correlation_id == dispatched.correlation_id
    assert verified.status == "completed"
    assert verified.content_sha256 == receipt.content_sha256


@pytest.mark.parametrize(
    ("label", "secret_value"),
    [
        ("ghp_token", "ghp_" + "1234567890abcdefghij1234567890"),
        ("sk_token", "sk-" + "proj-1234567890abcdefghij"),
        ("private_key", "-----BEGIN " + "OPENSSH PRIVATE KEY-----"),
        ("aiza_key", "AIza" + "SyA1234567890abcdefghij123456"),
        ("akia_key", "AKIA" + "IOSFODNN7EXAMPLE"),
        ("bearer_token", "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456"),
        ("api_key_assign", "api_key=super_secret_value_12345"),
        ("windows_user_path_bs", "C:\\" + "Users\\" + "alice\\secret\\file.txt"),
        ("windows_user_path_fs", "C:/" + "Users/" + "bob/project"),
        ("posix_home_path", "/" + "home/" + "alice/repo"),
        ("posix_users_path", "/" + "Users/" + "bob/.ssh/id_rsa"),
        ("unc_path", r"\\fileserver\share\secret"),
        ("founder_horcrux", ".ops/founder_horcrux/key.json"),
    ],
)
def test_airlock_rejects_sensitive_values_without_writing_or_leaking(
    tmp_path: Path,
    label: str,
    secret_value: str,
) -> None:
    target_repo = tmp_path / f"target_{label}"
    target_repo.mkdir()
    relay = CrossProjectHandoffRelay()

    with pytest.raises(BucketAAirlockError) as exc_info:
        relay.dispatch_handoff(
            source_repo="org/repo-a",
            target_repo_path=target_repo,
            task_title="Sensitive payload test",
            task_instructions=f"Do not leak {secret_value}",
            source_visibility="private",
            target_visibility="private",
        )

    err = exc_info.value
    assert err.violations
    assert secret_value not in str(err)
    for v in err.violations:
        assert secret_value not in v.message
        assert secret_value not in v.redacted_excerpt

    # Fail-closed: ZERO files or directories created in target repo inbox
    assert not (target_repo / INBOX_REL).exists()


def test_airlock_rejects_private_to_public_handoff(tmp_path: Path) -> None:
    target_repo = tmp_path / "public_target"
    target_repo.mkdir()
    relay = CrossProjectHandoffRelay()

    with pytest.raises(BucketAAirlockError) as exc_info:
        relay.dispatch_handoff(
            source_repo="org/private-repo",
            target_repo_path=target_repo,
            source_visibility="private",
            target_visibility="public",
            task_title="Cross-boundary task",
            task_instructions="Harmless instructions.",
        )

    assert any(v.rule_id == "AIRGAP_PRIVATE_TO_PUBLIC" for v in exc_info.value.violations)
    assert not (target_repo / INBOX_REL).exists()


def test_airlock_rejects_nested_secret_in_context_payload(tmp_path: Path) -> None:
    target_repo = tmp_path / "nested_target"
    target_repo.mkdir()
    relay = CrossProjectHandoffRelay()
    nested_secret = "ghp_" + "NestedSecretToken9876543210abcd"

    with pytest.raises(BucketAAirlockError) as exc_info:
        relay.dispatch_handoff(
            source_repo="org/repo-a",
            target_repo_path=target_repo,
            task_title="Nested payload test",
            task_instructions="Clean instructions.",
            context_payload={"outer": {"items": [{"note": nested_secret}]}},
        )

    assert nested_secret not in str(exc_info.value)
    assert any("context_payload.outer.items[0].note" in v.field_path for v in exc_info.value.violations)
    assert not (target_repo / INBOX_REL).exists()


def test_tamper_detection_on_envelope_and_receipt(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    relay = CrossProjectHandoffRelay()

    envelope = relay.dispatch_handoff(
        source_repo="org/repo-a",
        target_repo_path=repo_b,
        task_title="Tamper test",
        task_instructions="Original instructions.",
        handoff_id="handoff-tamper-001",
        correlation_id="corr-tamper-001",
    )

    # Tamper with delivered envelope on disk
    inbox_file = repo_b / INBOX_REL / "handoff-tamper-001.json"
    tampered = json.loads(inbox_file.read_text(encoding="utf-8"))
    tampered["task_instructions"] = "Tampered instructions."
    inbox_file.write_text(json.dumps(tampered), encoding="utf-8")

    with pytest.raises(HandoffIntegrityError) as env_exc:
        relay.consume_inbox(repo_b, verify_integrity=True, archive_processed=True)
    assert isinstance(env_exc.value, BucketAAirlockError)

    # Emit valid receipt then tamper with it on disk
    relay.acknowledge_receipt(
        source_repo_path=repo_a,
        envelope=envelope,
        status="completed",
        summary="Original summary.",
        receipt_id="receipt-tamper-001",
    )
    receipt_file = repo_a / RECEIPTS_REL / "receipt-tamper-001.json"

    # Correlation ID mismatch check on untampered receipt
    with pytest.raises(HandoffIntegrityError):
        relay.verify_receipt(receipt_file, expected_correlation_id="corr-wrong-999")

    # Tamper with receipt content
    tampered_receipt = json.loads(receipt_file.read_text(encoding="utf-8"))
    tampered_receipt["summary"] = "Tampered summary."
    receipt_file.write_text(json.dumps(tampered_receipt), encoding="utf-8")

    with pytest.raises(HandoffIntegrityError) as rec_exc:
        relay.verify_receipt(receipt_file, expected_correlation_id="corr-tamper-001")
    assert isinstance(rec_exc.value, BucketAAirlockError)


@pytest.mark.parametrize("bad_id", ["../escape", "a/b", r"a\b", "", ".."])
def test_validate_safe_token_rejects_path_traversal(bad_id: str) -> None:
    with pytest.raises(ValueError):
        validate_safe_token(bad_id, "handoff_id")
