"""Tests for uniform --json parity on bus/feedback CLIs and bus wake --all-active (#6900)."""

from __future__ import annotations

import json
import types
from pathlib import Path

from fractalpus.bus import wake as bus_wake
from fractalpus.commands import bus_cmd, feedback_cmd


def _write_card(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def test_bus_transport_status_json_parity(capsys) -> None:
    rc_default = bus_cmd._dispatch_bus(["transport-status"])
    # _dispatch_bus forwards to org_bus; cmd_bus handles transport-status directly.
    assert isinstance(rc_default, int)

    import argparse

    ns_plain = argparse.Namespace(bus_args=["transport-status"])
    assert bus_cmd.cmd_bus(ns_plain) == 0
    out_plain = capsys.readouterr().out
    data_plain = json.loads(out_plain)
    assert "native_bus_binary" in data_plain
    assert "s0_ipc_client" in data_plain

    ns_json = argparse.Namespace(bus_args=["transport-status", "--json"])
    assert bus_cmd.cmd_bus(ns_json) == 0
    out_json = capsys.readouterr().out
    data_json = json.loads(out_json)
    assert data_json == data_plain


def test_bus_wake_all_active_dry_run_and_filters(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    active_cid = "11111111-1111-4111-8111-111111111111"
    excluded_cid = "22222222-2222-4222-8222-222222222222"
    done_cid = "33333333-3333-4333-8333-333333333333"
    archived_cid = "44444444-4444-4444-8444-444444444444"
    ended_cid = "55555555-5555-4555-8555-555555555555"

    _write_card(
        shifts_dir / "active" / "active.json",
        {"conversation_id": active_cid, "slot": "uw-active", "level": "L3", "status": "active"},
    )
    _write_card(
        shifts_dir / "active" / "excluded.json",
        {"conversation_id": excluded_cid, "slot": "uw-excl", "level": "L2", "status": "paused"},
    )
    _write_card(
        shifts_dir / "active" / "done.json",
        {"conversation_id": done_cid, "slot": "uw-done", "level": "L3", "status": "completed"},
    )
    _write_card(
        shifts_dir / "active" / "archived.json",
        {"conversation_id": archived_cid, "slot": "uw-arch", "level": "L3", "archived": True},
    )
    _write_card(
        shifts_dir / "active" / "ended.json",
        {"conversation_id": ended_cid, "slot": "uw-end", "level": "L1", "title": "[SHIFT-ENDED] old"},
    )

    result = bus_wake.wake_active_conversations(
        shifts_dir=str(shifts_dir),
        dry_run=True,
        exclude_cids=[excluded_cid],
        org_bus_mod=types.SimpleNamespace(send_conversation_message=lambda cid, msg: {"ok": True}),
    )

    assert result["ok"] is True
    assert result["action"] == "wake"
    assert result["dry_run"] is True
    assert result["total_targets"] == 2
    assert result["woken_count"] == 1
    assert [entry["conversation_id"] for entry in result["woken"]] == [active_cid]
    assert result["skipped"] == [{"conversation_id": excluded_cid, "reason": "excluded"}]
    assert result["errors"] == []


def test_bus_wake_all_active_idempotent_twice(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    paused_cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    card_path = shifts_dir / "active" / "paused.json"
    _write_card(
        card_path,
        {"conversation_id": paused_cid, "slot": "uw-paused", "level": "L2", "status": "paused"},
    )
    original_text = card_path.read_text(encoding="utf-8")

    sent: list[tuple[str, str]] = []

    def _fake_send(cid: str, message: str) -> dict[str, object]:
        sent.append((cid, message))
        return {"ok": True, "sent": True}

    fake_ob = types.SimpleNamespace(send_conversation_message=_fake_send)

    first = bus_wake.wake_active_conversations(
        shifts_dir=str(shifts_dir),
        dry_run=False,
        org_bus_mod=fake_ob,
    )
    second = bus_wake.wake_active_conversations(
        shifts_dir=str(shifts_dir),
        dry_run=False,
        org_bus_mod=fake_ob,
    )

    assert first["ok"] is True
    assert second["ok"] is True
    assert first["woken_count"] == 1
    assert second["woken_count"] == 1
    assert len(sent) == 2
    assert sent[0][0] == paused_cid
    assert sent[1][0] == paused_cid
    assert card_path.read_text(encoding="utf-8") == original_text


def test_bus_wake_requires_all_active_emits_json_error(capsys) -> None:
    import argparse

    ns = argparse.Namespace(
        all_active=False,
        repo_root="",
        shifts_dir="",
        dry_run=True,
        message="",
        exclude=[],
    )
    rc = bus_wake._cmd_wake(ns)
    assert rc == 2
    err = capsys.readouterr().err
    payload = json.loads(err)
    assert payload["ok"] is False
    assert payload["action"] == "wake"


def test_feedback_subcommands_emit_valid_json(tmp_path: Path, capsys) -> None:
    draft_file = tmp_path / "draft.md"
    draft_file.write_text("# Feedback\n\nAll clean.\n", encoding="utf-8")

    rc_list = feedback_cmd._dispatch_feedback(["list", "--repo-root", str(tmp_path), "--json"])
    assert rc_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert isinstance(list_payload.get("drafts"), list)

    rc_verify = feedback_cmd._dispatch_feedback(["verify", "--file", str(draft_file), "--json"])
    assert rc_verify == 0
    verify_payload = json.loads(capsys.readouterr().out)
    assert verify_payload["passed"] is True
    assert verify_payload["tier"] == "standard"

    rc_missing = feedback_cmd._dispatch_feedback(
        ["verify", "--file", str(tmp_path / "missing.md"), "--json"]
    )
    assert rc_missing == 2
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_payload["passed"] is False
    assert "error" in missing_payload
