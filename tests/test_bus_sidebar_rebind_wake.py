"""Behavioral unit tests for C1 (#6030): rebind, retire --json, tidy, and wake."""

from __future__ import annotations

import argparse
import json
import pathlib
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.bus import rebind, retire, tidy, wake

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
UUID_C = "33333333-3333-4333-8333-333333333333"
UUID_PARENT = "99999999-9999-4999-8999-999999999999"


def test_rebind_excludes_staleness_sidecars(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    staleness = active_dir / f"{UUID_A}.staleness.json"
    staleness.write_text(json.dumps({"stale": True}), encoding="utf-8")

    card_path = active_dir / f"{UUID_A}.json"
    card_path.write_text(
        json.dumps({"conversation_id": UUID_A, "parent_cid": UUID_PARENT, "level": "L2"}),
        encoding="utf-8",
    )

    assert rebind._is_staleness_filename(staleness.name) is True
    ok, reason = rebind._is_valid_shift_card_file(staleness)
    assert (ok, reason) == (False, "staleness_sidecar")

    # rewrite_parent_references must also skip *.staleness.json
    rw = rebind.rewrite_parent_references(
        from_cid=UUID_PARENT,
        new_cid=UUID_C,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
    )
    assert rw["ok"] is True
    assert rw["rewritten_count"] == 1
    assert rw["errors"] == []

    fake_ob = SimpleNamespace(
        _warn_non_uuid_cid=lambda _cid, context="": "",
        _resolve_shifts_dir_for_manifest=lambda *_a, **_k: shifts_dir,
        _is_retired_card=lambda _c: False,
        _check_matching_done_sentinel=lambda *_a, **_k: (False, "not_done"),
        get_conv_state=lambda _cid: "IDLE",
        send_conversation_message=lambda _cid, _t: {"sent": True},
        normalize_bus_level=lambda lvl, default="": str(lvl or default).lower(),
        resolve_project_id=lambda **_k: "proj",
        _atomic_write_json=lambda *_a, **_k: None,
        _enrich_rebind_receipts=lambda res, _rcpts: res,
        org_bus_supervisor=SimpleNamespace(
            rebind_children=lambda **_k: ({"action": "rebind", "rebound": []}, 0)
        ),
    )
    monkeypatch.setattr(rebind, "resolve_org_bus", lambda _m=None: fake_ob)

    res, rc = rebind.rebind_children(
        new_parent_cid=UUID_C,
        from_parent_cid=UUID_PARENT,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
        no_notify=True,
    )
    assert rc == 0
    assert res["skipped_invalid_cards"] == []
    assert res["quarantined_corrupt_cards"] == []
    assert staleness.exists()


def test_rebind_skips_enoent_stale_card_during_staging(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    card_a = active_dir / f"{UUID_A}.json"
    card_a.write_text(json.dumps({"conversation_id": UUID_A, "level": "L2"}), encoding="utf-8")

    orig_read_bytes = pathlib.Path.read_bytes

    def _flaky_read_bytes(self: pathlib.Path) -> bytes:
        if self.name == f"{UUID_A}.json":
            raise FileNotFoundError(2, "No such file or directory", str(self))
        return orig_read_bytes(self)

    monkeypatch.setattr(pathlib.Path, "read_bytes", _flaky_read_bytes)

    fake_ob = SimpleNamespace(
        _warn_non_uuid_cid=lambda _cid, context="": "",
        _resolve_shifts_dir_for_manifest=lambda *_a, **_k: shifts_dir,
        _is_retired_card=lambda _c: False,
        _check_matching_done_sentinel=lambda *_a, **_k: (False, "not_done"),
        get_conv_state=lambda _cid: "IDLE",
        send_conversation_message=lambda _cid, _t: {"sent": True},
        normalize_bus_level=lambda lvl, default="": str(lvl or default).lower(),
        resolve_project_id=lambda **_k: "proj",
        _atomic_write_json=lambda *_a, **_k: None,
        _enrich_rebind_receipts=lambda res, _rcpts: res,
        org_bus_supervisor=SimpleNamespace(
            rebind_children=lambda **_k: ({"action": "rebind", "rebound": []}, 0)
        ),
    )
    monkeypatch.setattr(rebind, "resolve_org_bus", lambda _m=None: fake_ob)

    res, rc = rebind.rebind_children(
        new_parent_cid=UUID_C,
        from_parent_cid=UUID_PARENT,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        dry_run=True,
        no_notify=True,
    )
    assert rc == 0
    assert {"file": f"{UUID_A}.json", "reason": "enoent_stale_card"} in res["skipped_invalid_cards"]


def test_retire_registers_json_flag_and_emits_structured_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    retire.register_retire_commands(sub)

    args = parser.parse_args(["retire", "--json", "--cid", UUID_A])
    assert args.json is True

    def _boom(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("simulated retire boom")

    monkeypatch.setattr(retire, "run_cmd_retire", _boom)
    rc = retire.cmd_retire(args)
    assert rc == 1
    captured = capsys.readouterr()
    payload = json.loads(captured.err)
    assert payload["ok"] is False
    assert payload["action"] == "retire"
    assert "simulated retire boom" in payload["error"]


def test_tidy_isolates_http_500_and_sweeps_finished_worker_sniper(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tidy.config_loader, "load_config", lambda _p: {})
    convs = [
        {
            "conversationId": UUID_A,
            "projectId": tmp_path.name,
            "annotations": {"title": "[DONE] sniper lane A", "tags": ["sniper", "l3"]},
            "state": {"runState": "RUN_STATE_IDLE"},
        },
        {
            "conversationId": UUID_B,
            "projectId": tmp_path.name,
            "annotations": {"title": "[COMPLETED] worker lane B", "tags": ["worker", "l3"]},
            "state": {"runState": "RUN_STATE_IDLE"},
        },
    ]

    def _call_cs(method: str, payload: dict[str, Any]) -> dict[str, Any]:
        if method == "ListConversations":
            return {"conversations": convs}
        if method == "UpdateConversation":
            if payload.get("conversationId") == UUID_A:
                raise RuntimeError("HTTP 500 Internal Server Error")
            return {"ok": True}
        return {}

    fake_ob = SimpleNamespace(call_cs=_call_cs)
    res = tidy.tidy_bus_sidebar(
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        dry_run=False,
        unpin_non_l0=False,
        archive_done=True,
        reap_untitled=False,
        reap_retired_orphans=False,
        org_bus_mod=fake_ob,
    )
    archived_cids = [item["conversation_id"] for item in res["archived"]]
    error_cids = [item["conversation_id"] for item in res["errors"]]
    assert UUID_B in archived_cids
    assert UUID_A in error_cids


def test_wake_active_conversations_skips_retired_and_isolates_errors(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    # Active card A (will succeed)
    (active_dir / f"{UUID_A}.json").write_text(
        json.dumps({"conversation_id": UUID_A, "slot": "lane-a", "level": "L2", "status": "active"}),
        encoding="utf-8",
    )
    # Active card B (will raise)
    (active_dir / f"{UUID_B}.json").write_text(
        json.dumps({"conversation_id": UUID_B, "slot": "lane-b", "level": "L3", "status": "active"}),
        encoding="utf-8",
    )
    # Retired card C (must be skipped)
    (active_dir / f"{UUID_C}.json").write_text(
        json.dumps({"conversation_id": UUID_C, "slot": "lane-c", "retired": True}),
        encoding="utf-8",
    )
    # Staleness sidecar (must be ignored)
    (active_dir / f"{UUID_A}.staleness.json").write_text(
        json.dumps({"conversation_id": UUID_C, "stale": True}),
        encoding="utf-8",
    )

    sent: list[str] = []

    def _send(cid: str, _text: str) -> dict[str, Any]:
        if cid == UUID_B:
            raise RuntimeError("HTTP 500 wake failed")
        sent.append(cid)
        return {"sent": True, "conversation_id": cid}

    fake_ob = SimpleNamespace(send_conversation_message=_send)
    res = wake.wake_active_conversations(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        org_bus_mod=fake_ob,
    )
    assert res["ok"] is False
    assert sent == [UUID_A]
    assert res["woken_count"] == 1
    assert res["errors"] == [{"conversation_id": UUID_B, "error": "HTTP 500 wake failed"}]

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    wake.register_wake_commands(sub)
    parsed = parser.parse_args(["wake", "--all-active", "--dry-run"])
    assert parsed.all_active is True
    assert parsed.dry_run is True
