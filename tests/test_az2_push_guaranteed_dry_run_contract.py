"""Behavioral tests for AZ-2 (#8097): push-guaranteed live vs dry-run contract & recipient liveness."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fractalpus.bus.finish import (
    build_terminal_push_marker,
    cmd_finish,
    resolve_execution_mode,
)
from fractalpus.bus.send import _handle_send, check_recipient_liveness


def _write_directory(ops_dir: Path, entries: dict[str, Any]) -> None:
    ops_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0",
        "updated_at_utc": "2027-01-01T00:00:00Z",
        "entries": entries,
        "topics": {},
    }
    (ops_dir / "bus_directory.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _make_send_args(**overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "to": "",
        "kind": "DONE",
        "priority": "",
        "message": "hello",
        "msg": "",
        "payload_json": "",
        "from_cid": "",
        "from_slot": "",
        "from_role": "",
        "correlation_id": "",
        "idempotency_key": "",
        "ttl_s": None,
        "wave_complete": False,
        "ops_dir": "",
        "conversation_id": "",
        "cid_pos": "",
        "dry_run": False,
        "file_inbox": None,
        "json": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def _make_finish_args(output: Path, **overrides: Any) -> argparse.Namespace:
    defaults: dict[str, Any] = {
        "output": str(output),
        "status": "pr_ready",
        "issue": 8097,
        "pr_number": 9001,
        "pr_url": "https://github.com/josh-p-dev/Fractalpus/pull/9001",
        "commit_sha": "abcdef1234567",
        "gh_issue_updated": False,
        "completed_at_utc": "2027-01-01T00:00:00Z",
        "completed_utc": "",
        "slot": "l3_az2_8097",
        "conversation_id": "cid-az2-8097",
        "deliverable_path": "deliverable.md",
        "epic": 8094,
        "branch": "feat/az2-8097-dry-run-contract",
        "summary": "AZ-2 test closeout",
        "receipts": "",
        "l3_subagents_count": 0,
        "sync_board": False,
        "board_status": "in-review",
        "close": False,
        "repo": "",
        "ops_dir": "",
        "dry_run": False,
        "json": True,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def test_send_rejects_retired_recipient_loudly(tmp_path: Path, capsys: Any) -> None:
    ops_dir = tmp_path / ".ops"
    _write_directory(
        ops_dir,
        {
            "@l2_old": {
                "role_key": "@l2_old",
                "conversation_id": "cid-retired-001",
                "slot": "l2_old",
                "status": "retired",
                "archived": False,
            }
        },
    )

    args = _make_send_args(to="@l2_old", ops_dir=str(ops_dir))
    rc = _handle_send(args)
    out = json.loads(capsys.readouterr().out)

    assert rc == 2
    assert out["ok"] is False
    assert out["error_code"] == "recipient_retired"
    assert out["status"] == "retired"
    assert out["archived"] is False
    assert "@l2_old" in out["error"]
    assert "rebind" in out["hint"]


def test_send_rejects_archived_recipient_loudly(tmp_path: Path, capsys: Any) -> None:
    ops_dir = tmp_path / ".ops"
    _write_directory(
        ops_dir,
        {
            "@l2_arch": {
                "role_key": "@l2_arch",
                "conversation_id": "cid-archived-001",
                "slot": "l2_arch",
                "status": "active",
                "archived": True,
            }
        },
    )

    args = _make_send_args(to="cid-archived-001", ops_dir=str(ops_dir))
    rc = _handle_send(args)
    out = json.loads(capsys.readouterr().out)

    assert rc == 2
    assert out["ok"] is False
    assert out["error_code"] == "recipient_archived"
    assert out["archived"] is True
    assert "cid-archived-001" in out["error"]
    assert "rebind" in out["hint"]


def test_legacy_send_rejects_retired_cid(tmp_path: Path, capsys: Any) -> None:
    ops_dir = tmp_path / ".ops"
    _write_directory(
        ops_dir,
        {
            "@legacy_old": {
                "role_key": "@legacy_old",
                "conversation_id": "cid-legacy-retired",
                "slot": "legacy_old",
                "status": "retired",
                "archived": False,
            }
        },
    )

    args = _make_send_args(to="", kind="", conversation_id="cid-legacy-retired", ops_dir=str(ops_dir))
    rc = _handle_send(args)
    out = json.loads(capsys.readouterr().out)

    assert rc == 2
    assert out["ok"] is False
    assert out["error_code"] == "recipient_retired"


def test_send_allows_active_recipient(tmp_path: Path, capsys: Any) -> None:
    ops_dir = tmp_path / ".ops"
    _write_directory(
        ops_dir,
        {
            "@l2_active": {
                "role_key": "@l2_active",
                "conversation_id": "cid-active-001",
                "slot": "l2_active",
                "status": "active",
                "archived": False,
            }
        },
    )

    fake_receipt = {"ok": True, "envelope_id": "env-123", "delivery_state": "delivered"}
    with patch("fractalpus.comms.router.send_comms_message", return_value=fake_receipt) as mock_send:
        args = _make_send_args(to="@l2_active", ops_dir=str(ops_dir))
        rc = _handle_send(args)

    out = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert out["ok"] is True
    assert mock_send.called


def test_check_recipient_liveness_unregistered_and_fail_open(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _write_directory(ops_dir, {})

    res = check_recipient_liveness("unregistered-cid", ops_dir=ops_dir)
    assert res["ok"] is True
    assert res["found"] is False

    with patch("fractalpus.comms.directory.load_directory", side_effect=OSError("disk error")):
        res_err = check_recipient_liveness("any-cid", ops_dir=ops_dir)
    assert res_err["ok"] is True
    assert res_err["directory_unavailable"] is True


def test_finish_live_closeout_receipt_contract(tmp_path: Path, capsys: Any) -> None:
    out_file = tmp_path / "DONE.json"
    args = _make_finish_args(out_file, dry_run=False)
    rc = cmd_finish(args)
    receipt = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert out_file.is_file()
    assert receipt["ok"] is True
    assert receipt["dry_run"] is False
    assert receipt["execution_mode"] == "live"
    assert receipt["terminal_push_marker"] == "[DONE]"
    assert receipt["terminal_push"]["marker"] == "[DONE]"
    assert receipt["terminal_push"]["execution_mode"] == "live"
    assert receipt["terminal_push"]["guaranteed"] is True


def test_finish_dry_run_emits_dry_run_done_without_writing(tmp_path: Path, capsys: Any) -> None:
    out_file = tmp_path / "DONE.json"
    args = _make_finish_args(out_file, dry_run=True)
    rc = cmd_finish(args)
    receipt = json.loads(capsys.readouterr().out)

    assert rc == 0
    assert not out_file.exists()
    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["written"] is False
    assert receipt["execution_mode"] == "dry_run"
    assert receipt["terminal_push_marker"] == "[DRY_RUN_DONE]"
    assert receipt["terminal_push"]["marker"] == "[DRY_RUN_DONE]"
    assert receipt["terminal_push"]["execution_mode"] == "dry_run"
    assert receipt["terminal_push"]["guaranteed"] is True


def test_finish_blocked_and_validation_error_emit_blocked_marker(tmp_path: Path, capsys: Any) -> None:
    out_file = tmp_path / "DONE.json"
    blocked_args = _make_finish_args(out_file, status="blocked", dry_run=True)
    rc_blocked = cmd_finish(blocked_args)
    blocked_receipt = json.loads(capsys.readouterr().out)

    assert rc_blocked == 0
    assert blocked_receipt["execution_mode"] == "dry_run"
    assert blocked_receipt["terminal_push_marker"] == "[BLOCKED]"
    assert blocked_receipt["terminal_push"]["guaranteed"] is True

    invalid_args = _make_finish_args(out_file, pr_url="not-a-url", dry_run=False)
    rc_invalid = cmd_finish(invalid_args)
    captured = capsys.readouterr()
    invalid_receipt = json.loads(captured.out)

    assert rc_invalid == 2
    assert invalid_receipt["ok"] is False
    assert invalid_receipt["execution_mode"] == "live"
    assert invalid_receipt["terminal_push_marker"] == "[BLOCKED]"
    assert invalid_receipt["terminal_push"]["guaranteed"] is True

    assert resolve_execution_mode(False) == "live"
    assert resolve_execution_mode(True) == "dry_run"
    assert build_terminal_push_marker(status="done", execution_mode="dry_run", ok=True) == "[DRY_RUN_DONE]"
    assert build_terminal_push_marker(status="done", execution_mode="live", ok=False) == "[BLOCKED]"
    assert build_terminal_push_marker(status="blocked", execution_mode="live", ok=True) == "[BLOCKED]"
    assert build_terminal_push_marker(status="pr_ready", execution_mode="live", ok=True) == "[DONE]"
