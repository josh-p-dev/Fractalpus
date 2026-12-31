"""Behavioral tests for live push transport, comms_push_receipts, and live-ancestor routing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.bus_cells import cs_transport_cell
from fractalpus.comms.directory import register_entry
from fractalpus.comms.envelope import EnvelopeKind, EnvelopePriority, make_envelope
from fractalpus.comms.router import _walk_to_live_ancestors, route_envelope


def test_send_conversation_message_forwards_ops_dir(monkeypatch: Any, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _FakeBus:
        @staticmethod
        def _is_nonempty_str(val: Any) -> bool:
            return isinstance(val, str) and bool(val.strip())

        @staticmethod
        def call_cs(method: str, payload: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            captured["method"] = method
            captured["payload"] = payload
            captured["kwargs"] = kwargs
            return {"ok": True}

    monkeypatch.setattr(cs_transport_cell, "get_org_bus", lambda: _FakeBus())
    cid = "11111111-1111-1111-1111-111111111111"
    res = cs_transport_cell.send_conversation_message(
        cid,
        "hello live ancestor",
        ops_dir=tmp_path,
        allow_file_inbox=False,
    )
    assert res["sent"] is True
    assert res["transport"] == "rpc:SendMessage"
    assert captured["method"] == "SendMessage"
    assert captured["kwargs"].get("ops_dir") == tmp_path


def test_route_envelope_records_true_delivery_status_receipts(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    live_cid = "22222222-2222-2222-2222-222222222222"
    register_entry("@l1-live", conversation_id=live_cid, role="l1", ops_dir=ops_dir)

    env_ok = make_envelope(
        to="@l1-live",
        kind=EnvelopeKind.DONE,
        priority=EnvelopePriority.NORMAL,
        message="completed cleanly",
        sender_cid="33333333-3333-3333-3333-333333333333",
    )
    res_ok = route_envelope(
        env_ok,
        ops_dir=ops_dir,
        transport=lambda cid, text, env: {"ok": True, "transport": "rpc:SendMessage", "cid": cid},
    )
    assert res_ok["delivery_state"] == "pushed_live"
    receipt_ok = json.loads(
        (ops_dir / "comms_push_receipts" / f"{env_ok.envelope_id}.json").read_text(encoding="utf-8")
    )
    assert receipt_ok["delivery_state"] == "pushed_live"
    assert receipt_ok["pushed_count"] == 1
    assert receipt_ok["spooled_count"] == 0

    env_fail = make_envelope(
        to="@l1-live",
        kind=EnvelopeKind.BLOCKED,
        priority=EnvelopePriority.URGENT,
        message="blocked on dep",
        sender_cid="33333333-3333-3333-3333-333333333333",
    )
    res_fail = route_envelope(
        env_fail,
        ops_dir=ops_dir,
        transport=lambda cid, text, env: {"ok": False, "transport": "unavailable", "error": "HTTP 404"},
    )
    assert res_fail["delivery_state"] == "spooled_inbox"
    receipt_fail = json.loads(
        (ops_dir / "comms_push_receipts" / f"{env_fail.envelope_id}.json").read_text(encoding="utf-8")
    )
    assert receipt_fail["delivery_state"] == "spooled_inbox"
    assert receipt_fail["pushed_count"] == 0
    assert receipt_fail["spooled_count"] == 1


def test_walk_to_live_ancestors_skips_retired_and_handles_cycles(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    l0_cid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    l2_cid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    l3_cid = "cccccccc-cccc-cccc-cccc-cccccccccccc"

    register_entry("@l0", conversation_id=l0_cid, role="l0", ops_dir=ops_dir)
    register_entry(
        "@l2-retired",
        conversation_id=l2_cid,
        role="l2",
        parent_cid=l0_cid,
        ops_dir=ops_dir,
    )
    dir_path = ops_dir / "bus_directory.json"
    dir_data = json.loads(dir_path.read_text(encoding="utf-8"))
    dir_data["entries"]["@l2-retired"]["status"] = "retired"
    dir_path.write_text(json.dumps(dir_data, indent=2), encoding="utf-8")
    # Test direct helper with retired L2 -> live L0
    walked, did_walk = _walk_to_live_ancestors(
        [
            {
                "logical_key": "@l2-retired",
                "conversation_id": l2_cid,
                "parent_cid": l0_cid,
                "status": "retired",
            }
        ],
        ops_dir=ops_dir,
    )
    assert did_walk is True
    assert len(walked) == 1
    assert walked[0]["conversation_id"] == l0_cid
    assert walked[0]["routed_via_ancestor_walk"] is True

    # Test cycle safety: A -> B -> A both archived
    c1 = "dddddddd-dddd-dddd-dddd-dddddddddddd"
    c2 = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
    register_entry("@cyc1", conversation_id=c1, parent_cid=c2, ops_dir=ops_dir)
    register_entry("@cyc2", conversation_id=c2, parent_cid=c1, ops_dir=ops_dir)
    dir_data = json.loads(dir_path.read_text(encoding="utf-8"))
    dir_data["entries"]["@cyc1"]["archived"] = True
    dir_data["entries"]["@cyc2"]["archived"] = True
    dir_path.write_text(json.dumps(dir_data, indent=2), encoding="utf-8")
    cycled, _ = _walk_to_live_ancestors(
        [{"logical_key": "@cyc1", "conversation_id": c1, "parent_cid": c2, "archived": True}],
        ops_dir=ops_dir,
    )
    assert len(cycled) == 1
    assert cycled[0]["conversation_id"] == c1

    # End-to-end route_envelope escalation to retired L2 delivers to live @l0
    delivered_to: list[str] = []
    env = make_envelope(
        to="@l2-retired",
        kind=EnvelopeKind.BLOCKED,
        priority=EnvelopePriority.URGENT,
        message="escalation past retired L2",
        sender_cid=l3_cid,
    )
    res = route_envelope(
        env,
        ops_dir=ops_dir,
        transport=lambda cid, text, e: (
            delivered_to.append(cid) or {"ok": True, "transport": "rpc:SendMessage", "cid": cid}
        ),
    )
    assert res["delivery_state"] == "pushed_live"
    assert l0_cid in delivered_to
