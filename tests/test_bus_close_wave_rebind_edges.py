"""Behavioral edge tests for fractalpus.bus.close_wave and fractalpus.bus.rebind."""
from __future__ import annotations

import argparse
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import patch

from fractalpus.bus import close_wave, rebind

_OLD_PARENT = "11111111-1111-1111-1111-111111111111"
_NEW_PARENT = "22222222-2222-2222-2222-222222222222"
_CHILD_CID = "33333333-3333-3333-3333-333333333333"


def test_close_wave_rejects_empty_wave(capsys) -> None:
    args = argparse.Namespace(wave="   ", dry_run=True, no_retire=True)
    rc = close_wave.cmd_close_wave(args)
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["ok"] is False
    assert "wave" in err["error"].lower()


def test_run_post_wave_consolidation_sanitizes_non_finite_budget(tmp_path: pathlib.Path) -> None:
    seen_budgets: list[float] = []

    def _fake_sleep(repo, *, ops_dir, wave_id, budget_seconds, dry_run):
        seen_budgets.append(budget_seconds)
        return {"ok": True, "status": "ok", "all_stages_ok": True, "dry_run": dry_run, "wave_id": wave_id}

    for bad_budget in (float("nan"), float("inf"), float("-inf"), -5.0, 0.0, "not-a-number"):
        args = argparse.Namespace(
            wave="w-budget",
            repo_root=str(tmp_path),
            ops_dir=str(tmp_path / ".ops"),
            dry_run=True,
            no_sleep=False,
            sleep_budget_seconds=bad_budget,
        )
        with patch("fractalpus.consolidation.sleep_engine.run_post_wave_consolidation", side_effect=_fake_sleep):
            res = close_wave.run_post_wave_consolidation(args, _force=True)
        assert res["ok"] is True

    assert seen_budgets == [55.0] * 6


def test_teardown_wave_leases_filters_blank_cids(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    res = close_wave.teardown_wave_leases(ops_dir, cids=["", "   "], dry_run=True)
    assert res["ok"] is True
    assert res["targets"] == []
    assert res["released"] == []


def test_close_wave_surfaces_lease_teardown_error(tmp_path: pathlib.Path, capsys) -> None:
    ops_dir = tmp_path / ".ops"
    (ops_dir / "leases").mkdir(parents=True)
    args = argparse.Namespace(
        wave="w-lease-err",
        repo_root=str(tmp_path),
        ops_dir=str(ops_dir),
        shifts_dir="",
        dry_run=False,
        no_retire=False,
        no_sleep=True,
        archive=True,
    )
    fake_ob = SimpleNamespace(cmd_close_wave=lambda _a: (print(json.dumps({"ok": True, "wave": "w-lease-err"})), 0)[1])
    with (
        patch.object(close_wave, "resolve_org_bus", return_value=fake_ob),
        patch.object(close_wave, "teardown_wave_leases", side_effect=RuntimeError("lease boom")),
        patch.object(close_wave, "_record_wave_scorecard", return_value={"ok": True}),
        patch.object(close_wave, "_run_wave_frontier_inquisition", return_value={"ok": True}),
    ):
        rc = close_wave.cmd_close_wave(args)
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lease_teardown"]["ok"] is False
    assert "lease boom" in payload["lease_teardown"]["error"]


def test_rewrite_parent_references_fails_closed_on_empty_new_cid(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    shifts_dir.mkdir(parents=True)
    card = shifts_dir / f"{_CHILD_CID}.json"
    card.write_text(
        json.dumps({"conversation_id": _CHILD_CID, "parent_conversation_id": _OLD_PARENT, "parent_cid": _OLD_PARENT}),
        encoding="utf-8",
    )
    res = rebind.rewrite_parent_references(
        from_cid=_OLD_PARENT,
        new_cid="   ",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
    )
    assert res["ok"] is False
    assert res["rewritten_count"] == 0
    unchanged = json.loads(card.read_text(encoding="utf-8"))
    assert unchanged["parent_conversation_id"] == _OLD_PARENT


def test_rewrite_parent_references_updates_children_and_clears_l0(tmp_path: pathlib.Path) -> None:
    active_dir = tmp_path / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True)
    child_card = active_dir / f"{_CHILD_CID}.json"
    child_card.write_text(
        json.dumps({"conversation_id": _CHILD_CID, "parent_conversation_id": _OLD_PARENT, "parent_cid": _OLD_PARENT}),
        encoding="utf-8",
    )
    new_l0_card = active_dir / f"{_NEW_PARENT}.json"
    new_l0_card.write_text(
        json.dumps({"conversation_id": _NEW_PARENT, "parent_conversation_id": _OLD_PARENT, "parent_cid": _OLD_PARENT}),
        encoding="utf-8",
    )
    res = rebind.rewrite_parent_references(
        from_cid=_OLD_PARENT,
        new_cid=_NEW_PARENT,
        role_key="@l0",
        shifts_dir=str(tmp_path / ".ops" / "shifts"),
        repo_root=str(tmp_path),
    )
    assert res["ok"] is True
    assert res["rewritten_count"] == 1
    assert len(res["cleared_new_l0_cards"]) == 1
    updated_child = json.loads(child_card.read_text(encoding="utf-8"))
    assert updated_child["parent_conversation_id"] == _NEW_PARENT
    assert updated_child["parent_cid"] == _NEW_PARENT
    updated_l0 = json.loads(new_l0_card.read_text(encoding="utf-8"))
    assert updated_l0["parent_conversation_id"] == ""
    assert updated_l0["parent_cid"] == ""


def test_rebind_children_rejects_empty_new_parent_cid() -> None:
    res, rc = rebind.rebind_children(new_parent_cid="   ", from_parent_cid=_OLD_PARENT)
    assert rc == 2
    assert "new_parent_cid" in res["error"]


def test_rebind_children_rejects_missing_and_malformed_manifests(tmp_path: pathlib.Path) -> None:
    missing_path = tmp_path / "missing_manifest.json"
    res_missing, rc_missing = rebind.rebind_children(manifest_path=missing_path, new_parent_cid=_NEW_PARENT)
    assert rc_missing == 2
    assert "not found" in res_missing["error"].lower()

    bad_json = tmp_path / "bad_manifest.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    res_bad, rc_bad = rebind.rebind_children(manifest_path=bad_json, new_parent_cid=_NEW_PARENT)
    assert rc_bad == 2
    assert "failed to read manifest" in res_bad["error"].lower()

    wrong_schema = tmp_path / "wrong_schema_manifest.json"
    wrong_schema.write_text(json.dumps({"not_conversations": []}), encoding="utf-8")
    res_schema, rc_schema = rebind.rebind_children(manifest_path=wrong_schema, new_parent_cid=_NEW_PARENT)
    assert rc_schema == 2
    assert "conversations" in res_schema["error"].lower()


def test_is_valid_shift_card_file_and_quarantine_collision(tmp_path: pathlib.Path) -> None:
    manifest = tmp_path / "wave_manifest.json"
    manifest.write_text(json.dumps({"conversations": []}), encoding="utf-8")
    assert rebind._is_valid_shift_card_file(manifest) == (False, "manifest_filename")

    sidecar = tmp_path / f"{_CHILD_CID}.staleness.json"
    sidecar.write_text("{}", encoding="utf-8")
    assert rebind._is_valid_shift_card_file(sidecar) == (False, "staleness_sidecar")

    bad_uuid = tmp_path / "bad_uuid.json"
    bad_uuid.write_text(json.dumps({"conversation_id": "not-a-uuid"}), encoding="utf-8")
    assert rebind._is_valid_shift_card_file(bad_uuid) == (False, "invalid_uuid")

    valid_card = tmp_path / f"{_CHILD_CID}.json"
    valid_card.write_text(json.dumps({"conversation_id": _CHILD_CID}), encoding="utf-8")
    assert rebind._is_valid_shift_card_file(valid_card) == (True, "ok")

    corrupt_1 = tmp_path / "corrupt.json"
    corrupt_1.write_text("{bad1", encoding="utf-8")
    dest_1 = rebind._quarantine_corrupt_card(corrupt_1)
    assert dest_1.is_file() and dest_1.parent.name == ".corrupt"

    corrupt_2 = tmp_path / "corrupt.json"
    corrupt_2.write_text("{bad2", encoding="utf-8")
    dest_2 = rebind._quarantine_corrupt_card(corrupt_2)
    assert dest_2.is_file() and dest_2 != dest_1
