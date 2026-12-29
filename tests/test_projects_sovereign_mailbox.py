"""Behavioral tests for the Bidirectional Signed Cross-Project Sovereign Mailbox (#4230)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.projects import (
    MAILBOX_ACK_SCHEMA_VERSION,
    MAILBOX_ENVELOPE_SCHEMA_VERSION,
    MailboxHygieneError,
    ack_mailbox_message,
    read_mailbox_inbox,
    send_mailbox_capsule,
    transfer_swarm,
    verify_mailbox_ack,
    verify_mailbox_envelope,
)


def _make_repos(tmp_path: Path) -> tuple[Path, Path]:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    return repo_a, repo_b


def test_two_repo_round_trip_send_verify_read_and_ack(tmp_path: Path) -> None:
    repo_a, repo_b = _make_repos(tmp_path)
    key = "sovereign-shared-hmac-secret-test-key"

    # 1. Send signed capsule from repo_a -> repo_b
    receipt = send_mailbox_capsule(
        repo_a,
        repo_b,
        from_project_id="proj-alpha",
        to_project_id="proj-beta",
        from_l0_cid="cid-alpha-l0-001",
        payload={"mission": "sync-wave-5", "items": ["mailbox", "federation"]},
        signing_key=key,
        topic="federation",
    )
    assert receipt["ok"] is True
    assert receipt["seq"] == 1
    assert len(receipt["sha256_digest"]) == 64
    assert len(receipt["merkle_root"]) == 64
    inbox_file = Path(receipt["target_inbox_path"])
    outbox_file = Path(receipt["source_outbox_path"])
    assert inbox_file.is_file()
    assert outbox_file.is_file()

    # 2. Verify & read inbox on repo_b (mark_seen=True)
    inbox_read = read_mailbox_inbox(repo_b, signing_key=key, mark_seen=True)
    assert len(inbox_read["verified"]) == 1
    assert inbox_read["rejected"] == []
    verified_entry = inbox_read["verified"][0]
    assert verified_entry["valid"] is True
    assert verified_entry["message_id"] == receipt["message_id"]
    assert verified_entry["envelope"]["schema_version"] == MAILBOX_ENVELOPE_SCHEMA_VERSION
    assert verified_entry["capsule"]["arrival_tablet"]["mission"] == "sync-wave-5"
    assert Path(inbox_read["seen_ledger_path"]).is_file()

    # 3. Ack back from repo_b -> repo_a and verify signed ack in both repos
    ack_receipt = ack_mailbox_message(
        repo_b,
        repo_a,
        message_id=receipt["message_id"],
        ack_l0_cid="cid-beta-l0-002",
        status="acked",
        detail="accepted for wave-5 execution",
        signing_key=key,
    )
    assert ack_receipt["ok"] is True
    target_ack = Path(ack_receipt["target_ack_path"])
    source_ack = Path(ack_receipt["source_ack_path"])
    assert target_ack.is_file()
    assert source_ack.is_file()

    for ack_path in (target_ack, source_ack):
        ack_ver = verify_mailbox_ack(ack_path, signing_key=key)
        assert ack_ver["valid"] is True
        assert ack_ver["message_id"] == receipt["message_id"]
        assert ack_ver["status"] == "acked"
        assert ack_ver["ack"]["schema_version"] == MAILBOX_ACK_SCHEMA_VERSION

    # Wrong key rejects ack fail-closed
    bad_ack = verify_mailbox_ack(source_ack, signing_key="wrong-key")
    assert bad_ack["valid"] is False
    assert "signature_mismatch" in bad_ack["reason"]


def test_tampered_payload_on_disk_rejected_fail_closed(tmp_path: Path) -> None:
    repo_a, repo_b = _make_repos(tmp_path)
    key = "sovereign-tamper-test-key"

    receipt = send_mailbox_capsule(
        repo_a,
        repo_b,
        from_project_id="proj-alpha",
        to_project_id="proj-beta",
        from_l0_cid="cid-alpha-l0-001",
        payload={"mission": "original-payload"},
        signing_key=key,
    )
    inbox_file = Path(receipt["target_inbox_path"])
    data = json.loads(inbox_file.read_text(encoding="utf-8"))
    data["capsule"]["arrival_tablet"]["mission"] = "tampered-payload"
    inbox_file.write_text(json.dumps(data, indent=2), encoding="utf-8")

    ver = verify_mailbox_envelope(inbox_file, signing_key=key)
    assert ver["valid"] is False
    assert "sha256_digest_mismatch" in ver["reason"]

    inbox_read = read_mailbox_inbox(repo_b, signing_key=key, mark_seen=True)
    assert inbox_read["verified"] == []
    assert len(inbox_read["rejected"]) == 1


def test_replay_duplicate_message_id_and_regressed_seq_rejected(tmp_path: Path) -> None:
    repo_a, repo_b = _make_repos(tmp_path)
    key = "sovereign-replay-test-key"

    receipt_1 = send_mailbox_capsule(
        repo_a,
        repo_b,
        from_project_id="proj-alpha",
        to_project_id="proj-beta",
        from_l0_cid="cid-alpha-l0-001",
        payload={"step": "first"},
        signing_key=key,
        seq=5,
    )
    first_read = read_mailbox_inbox(repo_b, signing_key=key, mark_seen=True)
    assert len(first_read["verified"]) == 1
    assert first_read["rejected"] == []

    # Re-reading the same message_id must reject as duplicate replay
    replay_read = read_mailbox_inbox(repo_b, signing_key=key, mark_seen=True)
    assert replay_read["verified"] == []
    assert len(replay_read["rejected"]) == 1
    assert "replay_duplicate_message_id" in replay_read["rejected"][0]["reason"]

    # Sending a new message with regressed seq (<= 5) must also reject
    receipt_regressed = send_mailbox_capsule(
        repo_a,
        repo_b,
        from_project_id="proj-alpha",
        to_project_id="proj-beta",
        from_l0_cid="cid-alpha-l0-001",
        payload={"step": "regressed"},
        signing_key=key,
        seq=4,
    )
    ver_regressed = verify_mailbox_envelope(
        receipt_regressed["target_inbox_path"],
        signing_key=key,
        seen_store=first_read["seen_ledger_path"],
    )
    assert ver_regressed["valid"] is False
    assert "replay_regressed_seq" in ver_regressed["reason"]

    # Higher seq (6) succeeds cleanly
    receipt_next = send_mailbox_capsule(
        repo_a,
        repo_b,
        from_project_id="proj-alpha",
        to_project_id="proj-beta",
        from_l0_cid="cid-alpha-l0-001",
        payload={"step": "next"},
        signing_key=key,
        seq=6,
    )
    ver_next = verify_mailbox_envelope(
        receipt_next["target_inbox_path"],
        signing_key=key,
        seen_store=first_read["seen_ledger_path"],
    )
    assert ver_next["valid"] is True
    assert receipt_1["seq"] == 5


def test_secret_and_home_path_leak_blocked_fail_closed_without_writing(tmp_path: Path) -> None:
    repo_a, repo_b = _make_repos(tmp_path)
    key = "sovereign-hygiene-test-key"

    # 1. Secret token leak (constructed dynamically to avoid literal secret in source)
    fake_gh_token = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    with pytest.raises(MailboxHygieneError):
        send_mailbox_capsule(
            repo_a,
            repo_b,
            from_project_id="proj-alpha",
            to_project_id="proj-beta",
            from_l0_cid="cid-alpha-l0-001",
            payload={"token": fake_gh_token},
            signing_key=key,
        )

    # 2. Private home-path leak
    fake_home_path = "C:\\Users\\" + "private_dev_user\\secrets\\keys.json"
    with pytest.raises(MailboxHygieneError):
        send_mailbox_capsule(
            repo_a,
            repo_b,
            from_project_id="proj-alpha",
            to_project_id="proj-beta",
            from_l0_cid="cid-alpha-l0-001",
            payload={"path": fake_home_path},
            signing_key=key,
        )

    # Verify NOTHING was written to target inbox or source outbox
    assert not (repo_b / ".ops" / "cross_project_inbox").exists()
    assert not (repo_a / ".ops" / "cross_project_outbox").exists()


def test_transfer_swarm_signed_mailbox_and_legacy_backward_compat(tmp_path: Path) -> None:
    repo_a, repo_b = _make_repos(tmp_path)
    key = "sovereign-transfer-test-key"

    def _fake_launcher(project_id: str, repo: Path, brief: Path, **_kwargs: object) -> dict[str, object]:
        return {"ok": True, "project_id": project_id, "repo": str(repo), "brief": str(brief)}

    # Legacy path (no signing_key): 100% backward compatible
    legacy_res = transfer_swarm(
        "cid-src-l0",
        "proj-beta",
        repo_b,
        disjoint_file_fences=["fractalpus/projects/**"],
        summary="legacy handoff",
        launcher=_fake_launcher,
    )
    assert legacy_res["ok"] is True
    assert "mailbox_receipt" not in legacy_res
    assert Path(legacy_res["inbox_message_path"]).is_file()

    # Upgraded signed mailbox path
    signed_res = transfer_swarm(
        "cid-src-l0",
        "proj-beta",
        repo_b,
        disjoint_file_fences=["fractalpus/projects/**"],
        summary="signed handoff",
        launcher=_fake_launcher,
        signing_key=key,
        from_project_id="proj-alpha",
        source_repo_path=repo_a,
    )
    assert signed_res["ok"] is True
    assert signed_res["signed_mailbox"] is True
    mbx = signed_res["mailbox_receipt"]
    assert mbx["ok"] is True
    assert Path(mbx["target_inbox_path"]).is_file()
    assert Path(mbx["source_outbox_path"]).is_file()

    # Reading inbox on repo_b ignores legacy CrossProjectTransferV1 and verifies signed capsule
    inbox_read = read_mailbox_inbox(repo_b, signing_key=key, mark_seen=True)
    assert len(inbox_read["verified"]) == 1
    assert inbox_read["rejected"] == []
    assert inbox_read["verified"][0]["message_id"] == mbx["message_id"]
