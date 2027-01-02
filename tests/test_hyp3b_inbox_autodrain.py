"""Tests for HYP-3B (#9613) atomic .ops/bus_inbox/ auto-drain on bus reads & rebind."""
from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.bus import rebind as rebind_mod
from fractalpus.bus_cells.inbox_autodrain_cell import drain_bus_inbox, resolve_inbox_dir


def test_missing_and_empty_inbox_returns_zero(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    missing = drain_bus_inbox(ops_dir=ops_dir)
    assert missing["drained_inbox_count"] == 0
    assert missing["drained_messages"] == []
    assert missing["quarantined_count"] == 0
    assert missing["inbox_dir"] == str(ops_dir / "bus_inbox")

    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True)
    empty = drain_bus_inbox(ops_dir=ops_dir)
    assert empty["drained_inbox_count"] == 0
    assert empty["drained_messages"] == []
    assert empty["quarantined_count"] == 0


def test_resolve_inbox_dir_respects_env_and_explicit(monkeypatch, tmp_path: pathlib.Path) -> None:
    env_ops = tmp_path / "env_ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(env_ops))
    monkeypatch.delenv("FRACTALPUS_BUS_INBOX_DIR", raising=False)
    assert resolve_inbox_dir() == env_ops / "bus_inbox"

    explicit_ops = tmp_path / "explicit_ops"
    assert resolve_inbox_dir(ops_dir=explicit_ops) == explicit_ops / "bus_inbox"


def test_atomic_at_most_once_drain(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True)

    msg1 = {"message_id": "m1", "recipient_cid": "11111111-1111-1111-1111-111111111111", "message": "hello"}
    msg2 = {"message_id": "m2", "conversation_id": "22222222-2222-2222-2222-222222222222", "message": "world"}
    (inbox_dir / "01_m1.json").write_text(json.dumps(msg1), encoding="utf-8")
    (inbox_dir / "02_m2.json").write_text(json.dumps(msg2), encoding="utf-8")

    first = drain_bus_inbox(ops_dir=ops_dir)
    assert first["drained_inbox_count"] == 2
    assert [m["message_id"] for m in first["drained_messages"]] == ["m1", "m2"]
    assert first["quarantined_count"] == 0

    second = drain_bus_inbox(ops_dir=ops_dir)
    assert second["drained_inbox_count"] == 0
    assert second["drained_messages"] == []
    assert second["quarantined_count"] == 0

    assert list(inbox_dir.glob("*.json")) == []
    drained_files = sorted(p.name for p in (inbox_dir / ".drained").glob("*.json"))
    assert drained_files == ["01_m1.json", "02_m2.json"]


def test_recipient_filtering_leaves_other_recipients_untouched(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True)

    cid_a = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    cid_b = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    (inbox_dir / "a.json").write_text(
        json.dumps({"message_id": "for-a", "recipient_cid": cid_a, "message": "hi a"}),
        encoding="utf-8",
    )
    (inbox_dir / "b.json").write_text(
        json.dumps({"message_id": "for-b", "conversation_id": cid_b, "message": "hi b"}),
        encoding="utf-8",
    )

    res_a = drain_bus_inbox(ops_dir=ops_dir, recipient_cid=cid_a)
    assert res_a["drained_inbox_count"] == 1
    assert res_a["drained_messages"][0]["message_id"] == "for-a"

    remaining = [p.name for p in sorted(inbox_dir.glob("*.json"))]
    assert remaining == ["b.json"]

    res_b = drain_bus_inbox(ops_dir=ops_dir, recipient_cid=cid_b)
    assert res_b["drained_inbox_count"] == 1
    assert res_b["drained_messages"][0]["message_id"] == "for-b"
    assert list(inbox_dir.glob("*.json")) == []


def test_corrupt_json_and_non_dict_quarantined_without_crashing(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    inbox_dir.mkdir(parents=True)

    (inbox_dir / "bad_syntax.json").write_text("{not valid json", encoding="utf-8")
    (inbox_dir / "bad_type.json").write_text(json.dumps(["a", "list"]), encoding="utf-8")
    (inbox_dir / "good.json").write_text(
        json.dumps({"message_id": "ok-1", "message": "valid"}),
        encoding="utf-8",
    )

    res = drain_bus_inbox(ops_dir=ops_dir)
    assert res["drained_inbox_count"] == 1
    assert res["drained_messages"][0]["message_id"] == "ok-1"
    assert res["quarantined_count"] == 2

    quarantined = sorted(p.name for p in (inbox_dir / ".corrupt").glob("*.json"))
    assert quarantined == ["bad_syntax.json", "bad_type.json"]
    assert list(inbox_dir.glob("*.json")) == []


def test_rebind_children_surfaces_drained_inbox_messages(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    inbox_dir = ops_dir / "bus_inbox"
    shifts_dir = ops_dir / "shifts"
    inbox_dir.mkdir(parents=True)
    shifts_dir.mkdir(parents=True)

    new_parent = "12345678-1234-1234-1234-1234567890ab"
    other_cid = "87654321-4321-4321-4321-ba0987654321"
    (inbox_dir / "for_new.json").write_text(
        json.dumps({"message_id": "m-new", "recipient_cid": new_parent, "message": "wake up"}),
        encoding="utf-8",
    )
    (inbox_dir / "for_other.json").write_text(
        json.dumps({"message_id": "m-other", "recipient_cid": other_cid, "message": "stay put"}),
        encoding="utf-8",
    )

    fake_supervisor = SimpleNamespace(
        rebind_children=lambda **_kwargs: ({"action": "rebind", "rebound": []}, 0)
    )
    fake_ob = SimpleNamespace(
        _warn_non_uuid_cid=lambda _cid, context="": "",
        _resolve_shifts_dir_for_manifest=lambda *_a, **_kw: shifts_dir,
        _is_retired_card=lambda *_a, **_kw: False,
        _check_matching_done_sentinel=lambda *_a, **_kw: (False, "no_done"),
        get_conv_state=lambda _cid: "RUNNING",
        send_conversation_message=lambda _cid, _text: {"sent": True},
        normalize_bus_level=lambda lv: lv,
        resolve_project_id=lambda **_kw: "proj-test",
        _atomic_write_json=lambda *_a, **_kw: None,
        _parse_http_status=lambda _err: None,
        org_bus_supervisor=fake_supervisor,
        _enrich_rebind_receipts=lambda result, _receipts: dict(result),
    )

    with (
        patch.object(rebind_mod, "resolve_org_bus", return_value=fake_ob),
        patch("fractalpus.comms.directory.load_directory", return_value={"entries": {}}),
    ):
        payload, rc = rebind_mod.rebind_children(
            new_parent_cid=new_parent,
            repo_root=str(tmp_path),
            no_notify=True,
        )

    assert rc == 0
    assert payload["drained_inbox_count"] == 1
    assert payload["drained_messages"][0]["message_id"] == "m-new"
    assert [p.name for p in inbox_dir.glob("*.json")] == ["for_other.json"]
