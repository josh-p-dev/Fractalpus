"""End-to-end behavioral tests for ``fractalpus projects mailbox`` CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.projects.mailbox import verify_mailbox_ack


def _run_cli(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, str, str]:
    rc = cli_main(argv)
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _run_cli_json(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any], str, str]:
    rc, out, err = _run_cli(argv, capsys)
    parsed = json.loads(out)
    return rc, parsed, out, err


def test_projects_mailbox_end_to_end_round_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    secret_value = "test-mailbox-hmac-key-do-not-echo-98765"
    monkeypatch.setenv("TEST_MAILBOX_SIGNING_KEY", secret_value)

    payload = {"summary": "Cross-project handoff ready", "items": ["alpha", "beta"]}

    # 1. Send capsule from repo_a -> repo_b
    rc, send_res, send_out, send_err = _run_cli_json(
        [
            "projects",
            "mailbox",
            "send",
            "--source-repo",
            str(repo_a),
            "--target-repo",
            str(repo_b),
            "--from-project-id",
            "proj-alpha",
            "--to-project-id",
            "proj-beta",
            "--from-l0-cid",
            "cid-l0-alpha-001",
            "--topic",
            "federation-sync",
            "--payload-json",
            json.dumps(payload),
            "--signing-key-env",
            "TEST_MAILBOX_SIGNING_KEY",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert send_res["ok"] is True
    assert secret_value not in send_out
    assert secret_value not in send_err

    envelope_path = Path(send_res["target_inbox_path"])
    assert envelope_path.is_file()
    assert Path(send_res["source_outbox_path"]).is_file()

    # 2. Verify valid envelope -> PASS (exit 0)
    rc, verify_ok, verify_out, verify_err = _run_cli_json(
        [
            "projects",
            "mailbox",
            "verify",
            "--envelope",
            str(envelope_path),
            "--signing-key-env",
            "TEST_MAILBOX_SIGNING_KEY",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert verify_ok["ok"] is True
    assert verify_ok["valid"] is True
    assert verify_ok["message_id"] == send_res["message_id"]
    assert secret_value not in verify_out
    assert secret_value not in verify_err

    # 3. Mutate envelope -> verify MUST fail closed (non-zero exit)
    original_bytes = envelope_path.read_bytes()
    tampered = json.loads(original_bytes.decode("utf-8"))
    tampered["topic"] = "tampered-topic"
    envelope_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")

    # Also test tampering capsule payload directly
    tampered_cap = json.loads(original_bytes.decode("utf-8"))
    tampered_cap["capsule"]["title"] = "tampered-title"
    envelope_path.write_text(json.dumps(tampered_cap, indent=2), encoding="utf-8")

    rc, verify_bad, bad_out, bad_err = _run_cli_json(
        [
            "projects",
            "mailbox",
            "verify",
            "--envelope",
            str(envelope_path),
            "--signing-key-env",
            "TEST_MAILBOX_SIGNING_KEY",
            "--json",
        ],
        capsys,
    )
    assert rc != 0
    assert verify_bad["ok"] is False
    assert verify_bad["valid"] is False
    assert secret_value not in bad_out
    assert secret_value not in bad_err

    # 4. Restore valid envelope -> read returns delivered message
    envelope_path.write_bytes(original_bytes)
    rc, read_res, read_out, read_err = _run_cli_json(
        [
            "projects",
            "mailbox",
            "read",
            "--repo",
            str(repo_b),
            "--signing-key-env",
            "TEST_MAILBOX_SIGNING_KEY",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert read_res["ok"] is True
    assert len(read_res["verified"]) == 1
    assert read_res["verified"][0]["message_id"] == send_res["message_id"]
    assert read_res["rejected"] == []
    assert secret_value not in read_out
    assert secret_value not in read_err

    # 5. Ack message -> writes signed ack cleanly in both repos
    rc, ack_res, ack_out, ack_err = _run_cli_json(
        [
            "projects",
            "mailbox",
            "ack",
            "--target-repo",
            str(repo_b),
            "--source-repo",
            str(repo_a),
            "--envelope",
            str(envelope_path),
            "--ack-l0-cid",
            "cid-l0-beta-002",
            "--status",
            "acked",
            "--detail",
            "received cleanly",
            "--signing-key-env",
            "TEST_MAILBOX_SIGNING_KEY",
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert ack_res["ok"] is True
    assert ack_res["message_id"] == send_res["message_id"]
    assert secret_value not in ack_out
    assert secret_value not in ack_err

    target_ack = Path(ack_res["target_ack_path"])
    source_ack = Path(ack_res["source_ack_path"])
    assert target_ack.is_file()
    assert source_ack.is_file()
    assert verify_mailbox_ack(target_ack, signing_key=secret_value)["valid"] is True
    assert verify_mailbox_ack(source_ack, signing_key=secret_value)["valid"] is True


def test_projects_mailbox_signing_key_file_and_payload_file_and_replay(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    key_secret = "file-key-secret-value-54321"
    key_file = tmp_path / "mailbox.key"
    key_file.write_text(f"  {key_secret}\n", encoding="utf-8")

    payload_file = tmp_path / "payload.json"
    payload_file.write_text(json.dumps({"task": "sync-docs", "priority": 1}), encoding="utf-8")

    rc, send_res, send_out, send_err = _run_cli_json(
        [
            "projects",
            "mailbox",
            "send",
            "--source-repo",
            str(repo_a),
            "--target-repo",
            str(repo_b),
            "--from-project-id",
            "proj-a",
            "--to-project-id",
            "proj-b",
            "--from-l0-cid",
            "cid-a",
            "--payload-file",
            str(payload_file),
            "--signing-key-file",
            str(key_file),
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert send_res["ok"] is True
    assert key_secret not in send_out
    assert key_secret not in send_err

    # Read using --target-repo alias and --mark-seen
    rc, read_res, _, _ = _run_cli_json(
        [
            "projects",
            "mailbox",
            "read",
            "--target-repo",
            str(repo_b),
            "--mark-seen",
            "--signing-key-file",
            str(key_file),
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert len(read_res["verified"]) == 1
    seen_ledger = read_res["seen_ledger_path"]

    # Replay check via verify --seen-store must fail closed
    rc, replay_res, _, _ = _run_cli_json(
        [
            "projects",
            "mailbox",
            "verify",
            "--envelope",
            send_res["target_inbox_path"],
            "--seen-store",
            seen_ledger,
            "--signing-key-file",
            str(key_file),
            "--json",
        ],
        capsys,
    )
    assert rc != 0
    assert replay_res["ok"] is False
    assert replay_res["valid"] is False
    assert "replay" in replay_res["reason"]


def test_projects_mailbox_missing_key_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    monkeypatch.delenv("UNSET_MAILBOX_KEY_ENV", raising=False)

    # Missing key flags entirely
    rc, res_none, _, _ = _run_cli_json(
        [
            "projects",
            "mailbox",
            "read",
            "--repo",
            str(repo_b),
            "--json",
        ],
        capsys,
    )
    assert rc != 0
    assert res_none["ok"] is False

    # Unset env var
    rc, res_env, _, _ = _run_cli_json(
        [
            "projects",
            "mailbox",
            "send",
            "--source-repo",
            str(repo_a),
            "--target-repo",
            str(repo_b),
            "--from-project-id",
            "proj-a",
            "--to-project-id",
            "proj-b",
            "--from-l0-cid",
            "cid-a",
            "--payload-json",
            '{"hello": "world"}',
            "--signing-key-env",
            "UNSET_MAILBOX_KEY_ENV",
            "--json",
        ],
        capsys,
    )
    assert rc != 0
    assert res_env["ok"] is False

    # Nonexistent key file
    rc, res_file, _, _ = _run_cli_json(
        [
            "projects",
            "mailbox",
            "verify",
            "--envelope",
            str(tmp_path / "missing.json"),
            "--signing-key-file",
            str(tmp_path / "does_not_exist.key"),
            "--json",
        ],
        capsys,
    )
    assert rc != 0
    assert res_file["ok"] is False
    assert res_file["valid"] is False
