"""Behavioral tests for zero-stall comms push transport (HTTP 404 / dead-target fallback)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.bus import send as bus_send
from fractalpus.comms.auto_push import handle_auto_push_event
from fractalpus.comms.directory import list_inbox, register_entry
from fractalpus.comms.envelope import EnvelopeKind, EnvelopePriority
from fractalpus.comms.router import send_comms_message


def _register_chain(ops_dir: Path) -> None:
    register_entry(
        role_key="@l0",
        conversation_id="cid-l0",
        slot="l0",
        role="l0",
        level="L0",
        ops_dir=ops_dir,
    )
    register_entry(
        role_key="@l1",
        conversation_id="cid-l1",
        slot="l1",
        role="l1",
        level="L1",
        parent_cid="cid-l0",
        ops_dir=ops_dir,
    )
    register_entry(
        role_key="@l2",
        conversation_id="cid-l2",
        slot="l2",
        role="l2",
        level="L2",
        parent_cid="cid-l1",
        ops_dir=ops_dir,
    )
    register_entry(
        role_key="@l3",
        conversation_id="cid-l3",
        slot="l3",
        role="l3",
        level="L3",
        parent_cid="cid-l2",
        ops_dir=ops_dir,
    )


def test_http_404_on_direct_target_falls_back_to_live_ancestor(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _register_chain(ops_dir)
    attempts: list[str] = []

    def fake_transport(cid: str, _text: str, _env: Any) -> dict[str, Any]:
        attempts.append(cid)
        if cid == "cid-l3":
            return {"ok": False, "http_status": 404, "error": "HTTP 404 Not Found"}
        return {"ok": True, "transport": "conversation_service", "cid": cid}

    res = send_comms_message(
        to="@l3",
        kind=EnvelopeKind.DONE.value,
        priority=EnvelopePriority.NORMAL.value,
        message="slice complete",
        sender_cid="cid-worker",
        ops_dir=ops_dir,
        transport=fake_transport,
    )

    assert res["ok"] is True
    assert res["delivery_state"] == "pushed_live"
    assert attempts == ["cid-l3", "cid-l2"]
    receipt = res["delivery_receipt"]
    assert receipt["original_recipient"] == "cid-l3"
    assert receipt["fallback_ancestor"] == "cid-l2"
    assert receipt["status"] == "delivered_fallback"
    assert receipt["attempt_count"] == 2


def test_archived_target_and_cycle_walk_safely_to_live_ancestor(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    dir_path = ops_dir / "comms_directory.json"
    ops_dir.mkdir(parents=True, exist_ok=True)
    dir_path.write_text(
        json.dumps(
            {
                "version": "1.0",
                "entries": {
                    "@a": {
                        "logical_key": "@a",
                        "conversation_id": "cid-a",
                        "parent_cid": "cid-b",
                        "status": "archived",
                    },
                    "@b": {
                        "logical_key": "@b",
                        "conversation_id": "cid-b",
                        "parent_cid": "cid-a",
                        "status": "retired",
                    },
                },
                "topics": {},
            }
        ),
        encoding="utf-8",
    )

    attempts: list[str] = []

    def fake_transport(cid: str, _text: str, _env: Any) -> dict[str, Any]:
        attempts.append(cid)
        return {"ok": False, "http_status": 404, "error": "archived conversation"}

    res = send_comms_message(
        to="cid-a",
        kind=EnvelopeKind.BLOCKED.value,
        priority=EnvelopePriority.URGENT.value,
        message="cycle test",
        sender_cid="cid-worker",
        ops_dir=ops_dir,
        transport=fake_transport,
    )

    assert res["ok"] is True
    assert res["delivery_state"] == "spooled_inbox"
    assert res["spooled_count"] == 1
    assert len(attempts) <= 2
    receipt = res["delivery_receipt"]
    assert receipt["status"] == "spooled"
    assert receipt["original_recipient"] == "cid-a"
    inbox_items = list_inbox(["cid-a"], ops_dir=ops_dir)
    assert len(inbox_items) == 1


def test_multihop_dead_chain_falls_back_to_l0_or_spools_when_all_fail(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    _register_chain(ops_dir)
    attempts: list[str] = []

    def l0_only_transport(cid: str, _text: str, _env: Any) -> dict[str, Any]:
        attempts.append(cid)
        if cid == "cid-l0":
            return {"ok": True, "transport": "conversation_service", "cid": cid}
        return {"ok": False, "http_status": 410, "error": "conversation retired"}

    res_l0 = send_comms_message(
        to="@l3",
        kind=EnvelopeKind.DONE.value,
        priority=EnvelopePriority.NORMAL.value,
        message="hop to root",
        sender_cid="cid-worker",
        ops_dir=ops_dir,
        transport=l0_only_transport,
    )
    assert res_l0["delivery_state"] == "pushed_live"
    assert attempts == ["cid-l3", "cid-l2", "cid-l1", "cid-l0"]
    assert res_l0["delivery_receipt"]["fallback_ancestor"] == "cid-l0"
    assert res_l0["delivery_receipt"]["status"] == "delivered_fallback"
    assert res_l0["delivery_receipt"]["attempt_count"] == 4

    def all_dead_transport(_cid: str, _text: str, _env: Any) -> dict[str, Any]:
        return {"ok": False, "http_status": 404, "error": "not found"}

    res_spool = send_comms_message(
        to="@l3",
        kind=EnvelopeKind.DONE.value,
        priority=EnvelopePriority.NORMAL.value,
        message="must spool",
        sender_cid="cid-worker",
        ops_dir=ops_dir,
        transport=all_dead_transport,
    )
    assert res_spool["delivery_state"] == "spooled_inbox"
    assert res_spool["delivery_receipt"]["status"] == "spooled"
    assert res_spool["delivery_receipt"]["http_status"] == 404
    assert res_spool["delivery_receipt"]["attempt_count"] >= 1


def test_auto_push_and_bus_send_propagate_delivery_receipt(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    ops_dir = tmp_path / ".ops"
    _register_chain(ops_dir)
    done_path = tmp_path / "DONE.json"
    done_payload = {"status": "completed", "role": "builder", "summary": "vq3 done"}
    done_path.write_text(json.dumps(done_payload), encoding="utf-8")

    def fallback_transport(cid: str, _text: str, _env: Any) -> dict[str, Any]:
        if cid == "cid-l2":
            return {"ok": False, "http_status": 404, "error": "HTTP 404"}
        return {"ok": True, "transport": "conversation_service", "cid": cid}

    event = {
        "tool_name": "write_file",
        "tool_input": {"Path": str(done_path), "Content": json.dumps(done_payload)},
        "conversation_id": "cid-l2",
        "cwd": str(tmp_path),
    }
    auto_res = handle_auto_push_event(event, ops_dir=ops_dir, transport=fallback_transport)
    assert auto_res["ok"] is True
    assert auto_res["triggered"] is True
    assert auto_res["actions"]
    action_receipt = auto_res["actions"][0]["delivery_receipt"]
    assert action_receipt["status"] in ("delivered", "delivered_fallback")

    monkeypatch.setattr(
        "fractalpus.comms.router.default_live_transport",
        fallback_transport,
    )
    args = argparse.Namespace(
        to="@l2",
        kind=EnvelopeKind.DONE.value,
        priority=EnvelopePriority.NORMAL.value,
        message="via bus send",
        payload_json="",
        from_cid="cid-worker",
        from_slot="",
        from_role="",
        correlation_id="",
        idempotency_key="bus-send-vq3-test",
        ttl_s=None,
        wave_complete=False,
        ops_dir=str(ops_dir),
    )
    rc = bus_send._handle_send(args)
    assert rc == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["delivery_receipt"]["original_recipient"] == "cid-l2"
    assert out["delivery_receipt"]["fallback_ancestor"] == "cid-l1"
    assert out["delivery_receipt"]["status"] == "delivered_fallback"
