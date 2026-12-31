"""Behavioral hardening tests for fractalpus.bus.wake and fractalpus.bus.tidy."""

from __future__ import annotations

import json
import pathlib
from types import SimpleNamespace
from typing import Any

from fractalpus.bus.tidy import run_shift_hygiene, tidy_bus_sidebar
from fractalpus.bus.wake import wake_active_conversations


def _write_json(path: pathlib.Path, payload: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_wake_reports_malformed_cards_and_wakes_valid_active_card(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    valid_cid = "11111111-1111-4111-8111-111111111111"
    _write_json(
        active_dir / f"{valid_cid}.json",
        {"conversation_id": valid_cid, "level": "L2", "title": "Active L2", "status": "active"},
    )
    (active_dir / "corrupt.json").write_text("{not valid json", encoding="utf-8")
    _write_json(active_dir / "not_a_dict.json", ["unexpected", "list"])

    sent: list[tuple[str, str]] = []

    def _send(cid: str, msg: str) -> dict[str, Any]:
        sent.append((cid, msg))
        return {"ok": True, "sent": True}

    org_bus = SimpleNamespace(send_conversation_message=_send)
    res = wake_active_conversations(repo_root=str(tmp_path), shifts_dir=str(shifts_dir), org_bus_mod=org_bus)

    assert res["ok"] is True
    assert res["woken_count"] == 1
    assert sent[0][0] == valid_cid
    assert len(res["discovery_errors"]) == 2


def test_wake_fails_closed_when_receipt_ok_is_false(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    cid = "22222222-2222-4222-8222-222222222222"
    _write_json(
        shifts_dir / "active" / f"{cid}.json",
        {"conversation_id": cid, "level": "L3", "title": "Active L3", "status": "active"},
    )
    org_bus = SimpleNamespace(
        send_conversation_message=lambda _cid, _msg: {"ok": False, "error": "rpc_unavailable"}
    )
    res = wake_active_conversations(repo_root=str(tmp_path), shifts_dir=str(shifts_dir), org_bus_mod=org_bus)

    assert res["ok"] is False
    assert res["woken_count"] == 0
    assert res["errors"] == [{"conversation_id": cid, "error": "rpc_unavailable"}]


def test_tidy_bus_sidebar_returns_ok_false_on_rpc_error(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)

    def _boom(_method: str, _payload: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("conversation service down")

    org_bus = SimpleNamespace(call_cs=_boom)
    res = tidy_bus_sidebar(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        reap_untitled=False,
        reap_retired_orphans=False,
        org_bus_mod=org_bus,
    )

    assert res["ok"] is False
    assert res["errors"]
    assert "conversation service down" in res["errors"][0]["error"]


def test_shift_hygiene_preserves_sidecars_for_unparseable_active_card(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    active_dir.mkdir(parents=True)

    bad_card = active_dir / "active_lane.json"
    bad_card.write_text("{truncated", encoding="utf-8")
    sidecar = active_dir / "active_lane.staleness.json"
    _write_json(sidecar, {"stale": False})

    res = run_shift_hygiene(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        live_cids=set(),
        org_bus_mod=SimpleNamespace(),
    )

    assert res["ok"] is False
    assert bad_card.is_file()
    assert sidecar.is_file()
    assert res["pruned_sidecars_count"] == 0


def test_shift_hygiene_protects_unknown_level_root_card_when_live_cids_unknown(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    cid = "33333333-3333-4333-8333-333333333333"
    root_card = _write_json(
        shifts_dir / f"{cid}.json",
        {"conversation_id": cid, "title": "Ambiguous root card"},
    )

    # No call_cs -> live_cids_known is False, so non-retired card must NOT be archived.
    res = run_shift_hygiene(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        live_cids=None,
        org_bus_mod=SimpleNamespace(),
    )

    assert res["ok"] is True
    assert root_card.is_file()
    assert res["archived_root_count"] == 0


def test_shift_hygiene_is_idempotent_on_repeated_runs(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    live_cid = "44444444-4444-4444-8444-444444444444"
    retired_cid = "55555555-5555-4555-8555-555555555555"

    live_card = _write_json(
        shifts_dir / "active" / f"{live_cid}.json",
        {"conversation_id": live_cid, "level": "L1", "status": "active"},
    )
    retired_card = _write_json(
        shifts_dir / "active" / f"{retired_cid}.json",
        {"conversation_id": retired_cid, "level": "L3", "status": "retired"},
    )

    first = run_shift_hygiene(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        live_cids={live_cid},
        org_bus_mod=SimpleNamespace(),
    )
    second = run_shift_hygiene(
        repo_root=str(tmp_path),
        shifts_dir=str(shifts_dir),
        live_cids={live_cid},
        org_bus_mod=SimpleNamespace(),
    )

    assert first["ok"] is True
    assert first["pruned_active_count"] == 1
    assert not retired_card.exists()
    assert live_card.is_file()
    assert second["ok"] is True
    assert second["pruned_active_count"] == 0
    assert second["archived_root_count"] == 0
    assert second["pruned_sidecars_count"] == 0
