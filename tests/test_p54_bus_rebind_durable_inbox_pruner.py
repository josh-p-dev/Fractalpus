"""Behavioral tests for P54.3: bus rebind durable-inbox clean exit & corrupt shift-card auto-pruner."""
from __future__ import annotations

import argparse
import json
import pathlib
import uuid

import pytest

from fractalpus.bus import resolve_org_bus
from fractalpus.bus.rebind import cmd_rebind, rebind_children
from fractalpus.bus_cells.cs_transport_cell import (
    ConversationServiceError,
    send_conversation_message,
)
from fractalpus.bus_cells.durable_inbox_cell import read_durable_inbox


def _write_shift_card(
    shifts_dir: pathlib.Path,
    filename: str,
    *,
    cid: str,
    parent_cid: str,
    slot: str = "l1_worker",
) -> pathlib.Path:
    card_path = shifts_dir / filename
    payload = {
        "conversation_id": cid,
        "parent_conversation_id": parent_cid,
        "slot": slot,
        "role": "L1",
        "status": "active",
    }
    card_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return card_path


def test_rebind_http_404_durable_inbox_fallback_exits_zero(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP 404 on SendMessage queues to durable inbox and rebind_children exits 0."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    inbox_dir = ops_dir / "bus_inbox"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("FRACTALPUS_BUS_INBOX_DIR", str(inbox_dir))

    old_parent_cid = str(uuid.uuid4())
    new_parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())

    card_path = _write_shift_card(
        shifts_dir,
        "shift_valid_child.json",
        cid=child_cid,
        parent_cid=old_parent_cid,
    )

    ob = resolve_org_bus()

    def _raise_404(method: str, payload: dict, *, timeout: float = 5.0) -> dict:
        raise ConversationServiceError(
            "ConversationService/SendMessage HTTP 404: Not Found",
            status_code=404,
            method="SendMessage",
        )

    monkeypatch.setattr(ob, "call_cs", _raise_404)
    monkeypatch.setattr(ob, "send_conversation_message", send_conversation_message)

    result, rc = rebind_children(
        from_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        shifts_dir=str(shifts_dir),
        dry_run=False,
        no_notify=False,
    )

    assert rc == 0, f"Expected clean exit 0 on durable-inbox fallback, got rc={rc}, result={result}"

    updated_card = json.loads(card_path.read_text(encoding="utf-8"))
    assert updated_card["parent_conversation_id"] == new_parent_cid

    # Verify durable inbox sentinel was written for the child CID
    inbox_files = list(inbox_dir.glob("*.json"))
    assert len(inbox_files) >= 1
    queued_messages = read_durable_inbox(child_cid, inbox_dir=inbox_dir)
    assert len(queued_messages) >= 1
    assert queued_messages[0]["conversation_id"] == child_cid

    assert result.get("durable_inbox_queued_count", 0) >= 1

    # Locate the enriched rebound receipt for child_cid
    rebound_records = result.get("rebound") or []
    child_receipt = None
    for rec in rebound_records:
        if isinstance(rec, dict) and rec.get("conversation_id") == child_cid:
            child_receipt = rec.get("notify_receipt") or rec.get("receipt") or rec
            break

    assert isinstance(child_receipt, dict), f"Missing receipt for {child_cid} in {result}"
    assert child_receipt.get("transport") == "durable_inbox"
    assert child_receipt.get("http_status") == 404
    assert child_receipt.get("fallback_used") is True
    assert child_receipt.get("queued") is True


def test_rebind_durable_inbox_queue_failure_preserves_nonzero_exit(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When HTTP 404 fallback fails to write the durable inbox sentinel, rebind exits non-zero."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    inbox_dir = ops_dir / "bus_inbox"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    monkeypatch.setenv("FRACTALPUS_BUS_INBOX_DIR", str(inbox_dir))

    old_parent_cid = str(uuid.uuid4())
    new_parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())

    _write_shift_card(
        shifts_dir,
        "shift_fail_queue.json",
        cid=child_cid,
        parent_cid=old_parent_cid,
    )

    ob = resolve_org_bus()

    def _raise_404(method: str, payload: dict, *, timeout: float = 5.0) -> dict:
        raise ConversationServiceError(
            "ConversationService/SendMessage HTTP 404: Not Found",
            status_code=404,
            method="SendMessage",
        )

    def _raise_disk_full(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(ob, "call_cs", _raise_404)
    monkeypatch.setattr(ob, "send_conversation_message", send_conversation_message)
    monkeypatch.setattr(ob, "write_durable_inbox_sentinel", _raise_disk_full)

    result, rc = rebind_children(
        from_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        shifts_dir=str(shifts_dir),
        dry_run=False,
        no_notify=False,
    )

    assert rc != 0, f"Expected non-zero rc when durable inbox write fails, got rc={rc}, result={result}"


def test_cmd_rebind_no_notify_exits_zero_without_transport_call(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """cmd_rebind with --no-notify updates the shift card, exits 0, and never calls transport."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    old_parent_cid = str(uuid.uuid4())
    new_parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())

    card_path = _write_shift_card(
        shifts_dir,
        "shift_no_notify.json",
        cid=child_cid,
        parent_cid=old_parent_cid,
    )

    ob = resolve_org_bus()
    transport_calls: list[tuple[str, object]] = []

    def _forbid_send(*args, **kwargs):
        transport_calls.append(("send_conversation_message", args))
        raise AssertionError("send_conversation_message must not be called when no_notify=True")

    def _forbid_call_cs(*args, **kwargs):
        transport_calls.append(("call_cs", args))
        raise AssertionError("call_cs must not be called when no_notify=True")

    monkeypatch.setattr(ob, "send_conversation_message", _forbid_send)
    monkeypatch.setattr(ob, "call_cs", _forbid_call_cs)

    args = argparse.Namespace(
        manifest="",
        to_parent=new_parent_cid,
        parent_cid="",
        from_parent=old_parent_cid,
        out_manifest="",
        dry_run=False,
        no_notify=True,
        only_live=False,
        include_done_active=False,
        exclude=[],
        shifts_dir=str(shifts_dir),
        repo_root="",
        slot="",
        rotation_seq=None,
        expected_rotation_seq=None,
        logical_role="",
        force=False,
    )

    rc = cmd_rebind(args)
    captured = capsys.readouterr()

    assert rc == 0, f"Expected rc=0 for --no-notify, got rc={rc}, stderr={captured.err}"
    assert transport_calls == []

    updated_card = json.loads(card_path.read_text(encoding="utf-8"))
    assert updated_card["parent_conversation_id"] == new_parent_cid


def test_rebind_corrupt_shift_card_quarantined_without_crashing_valid_cards(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Corrupt invalid-JSON shift card is reported in dry-run and quarantined on live rebind."""
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    old_parent_cid = str(uuid.uuid4())
    new_parent_cid = str(uuid.uuid4())
    child_cid = str(uuid.uuid4())

    valid_card_path = _write_shift_card(
        shifts_dir,
        "shift_valid.json",
        cid=child_cid,
        parent_cid=old_parent_cid,
    )

    corrupt_filename = "shift18_cli_shelfware_audit.json"
    corrupt_bytes = b'{"conversation_id": "broken'
    corrupt_path = shifts_dir / corrupt_filename
    corrupt_path.write_bytes(corrupt_bytes)

    # 1. Dry-run: corrupt file stays in place, reported with quarantined=False
    dry_result, dry_rc = rebind_children(
        from_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        shifts_dir=str(shifts_dir),
        dry_run=True,
        no_notify=True,
    )

    assert dry_rc == 0
    assert corrupt_path.exists()
    dry_quarantined = dry_result.get("quarantined_corrupt_cards") or []
    dry_match = [e for e in dry_quarantined if e.get("file") == corrupt_filename]
    assert len(dry_match) == 1
    assert dry_match[0].get("quarantined") is False

    # 2. Live run: valid card rebound, corrupt file moved to .corrupt/ with forensic bytes intact
    live_result, live_rc = rebind_children(
        from_parent_cid=old_parent_cid,
        new_parent_cid=new_parent_cid,
        shifts_dir=str(shifts_dir),
        dry_run=False,
        no_notify=True,
    )

    assert live_rc == 0
    updated_valid = json.loads(valid_card_path.read_text(encoding="utf-8"))
    assert updated_valid["parent_conversation_id"] == new_parent_cid

    quarantined_dest = shifts_dir / ".corrupt" / corrupt_filename
    assert not corrupt_path.exists()
    assert quarantined_dest.is_file()
    assert quarantined_dest.read_bytes() == corrupt_bytes

    live_quarantined = live_result.get("quarantined_corrupt_cards") or []
    live_match = [e for e in live_quarantined if e.get("file") == corrupt_filename]
    assert len(live_match) == 1
    assert live_match[0].get("quarantined") is True
