"""Real-behavior E2E tests for DH-4 (#5628):
- One-command lossless `fractalpus shift rotate` and `fractalpus shift hygiene` (`prune`)
- `bus rebind --all-active` depth discovery (`shifts/active/*.json`, `runs/*/pcp_card.json`)
- Unified `bus status` vs `bus status --summary` (zero split-brain, staleness exclusion,
  archive deduplication, UTF-8 BOM `DONE.json` tolerance).
"""

from __future__ import annotations

import argparse
import io
import json
import pathlib
import uuid
from contextlib import redirect_stdout
from typing import Any

import pytest

import fractalpus.cli
from fractalpus.bus import resolve_org_bus
from fractalpus.bus import tidy as bus_tidy
from fractalpus.bus.status import cmd_status
from fractalpus.bus_cells.done_honesty_cell import validate_done_sentinel
from fractalpus.comms.directory import load_directory, rebind_logical_role
from fractalpus.supervisor.cards import rebind_children as supervisor_rebind_children


def _resolve_role_cid(role_key: str, *, ops_dir: pathlib.Path) -> str:
    directory = load_directory(ops_dir=ops_dir)
    entries = directory.get("entries") if isinstance(directory, dict) else {}
    if not isinstance(entries, dict):
        return ""
    entry = entries.get(role_key)
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("conversation_id") or "").strip()


def _mk_uuid(seed: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"dh4-shift-rotate-{seed}"))


def _write_json(path: pathlib.Path, data: dict[str, Any], *, bom: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    enc = "utf-8-sig" if bom else "utf-8"
    path.write_text(json.dumps(data, indent=2) + "\n", encoding=enc)


def _build_production_ops_fixture(tmp_path: pathlib.Path) -> dict[str, Any]:
    """Build a 100+-card production `.ops/` directory matching the DH-4 failure modes."""
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    shifts_dir = ops_dir / "shifts"
    active_dir = shifts_dir / "active"
    archive_dir = shifts_dir / "archive"
    runs_dir = ops_dir / "runs"
    for d in (shifts_dir, active_dir, archive_dir, runs_dir):
        d.mkdir(parents=True, exist_ok=True)

    old_l0_cid = _mk_uuid(1)
    new_l0_cid = _mk_uuid(2)
    cos1_cid = _mk_uuid(3)
    cos2_cid = _mk_uuid(4)
    live_active_child_cid = _mk_uuid(5)
    live_root_child_cid = _mk_uuid(6)
    live_run_child_cid = _mk_uuid(7)
    archived_slot_cid = _mk_uuid(8)
    bom_done_cid = _mk_uuid(9)

    # Seed live @role bus directory entries (@l0, @cos-1, @cos-2)
    rebind_logical_role("@l0", old_l0_cid, ops_dir=ops_dir)
    rebind_logical_role("@cos-1", cos1_cid, ops_dir=ops_dir)
    rebind_logical_role("@cos-2", cos2_cid, ops_dir=ops_dir)

    # New L0 card initially carrying stale parent_conversation_id / parent_cid
    _write_json(
        active_dir / f"{new_l0_cid}.json",
        {
            "conversation_id": new_l0_cid,
            "slot": "l0-new",
            "level": "L0",
            "role": "coordinator",
            "status": "RUNNING",
            "active": True,
            "parent_conversation_id": old_l0_cid,
            "parent_cid": old_l0_cid,
        },
    )

    # Live @cos-1 and @cos-2 cards in shifts/active/
    for cid, slot in ((cos1_cid, "cos-1"), (cos2_cid, "cos-2")):
        _write_json(
            active_dir / f"{cid}.json",
            {
                "conversation_id": cid,
                "slot": slot,
                "level": "L1",
                "role": "chief_of_staff",
                "status": "RUNNING",
                "active": True,
                "parent_conversation_id": old_l0_cid,
                "parent_cid": old_l0_cid,
            },
        )

    # Live child in shifts/active/*.json
    _write_json(
        active_dir / f"{live_active_child_cid}.json",
        {
            "conversation_id": live_active_child_cid,
            "slot": "l1-active-child",
            "level": "L1",
            "role": "builder",
            "status": "RUNNING",
            "active": True,
            "parent_conversation_id": old_l0_cid,
            "parent_cid": old_l0_cid,
        },
    )

    # Live child in legacy root shifts/*.json
    _write_json(
        shifts_dir / f"{live_root_child_cid}.json",
        {
            "conversation_id": live_root_child_cid,
            "slot": "l1-root-child",
            "level": "L1",
            "role": "builder",
            "status": "RUNNING",
            "active": True,
            "parent_conversation_id": old_l0_cid,
            "parent_cid": old_l0_cid,
        },
    )

    # Live child in runs/<slot>/pcp_card.json
    _write_json(
        runs_dir / "l2-run-child" / "pcp_card.json",
        {
            "conversation_id": live_run_child_cid,
            "slot": "l2-run-child",
            "level": "L2",
            "role": "builder",
            "status": "RUNNING",
            "active": True,
            "parent_conversation_id": old_l0_cid,
            "parent_cid": old_l0_cid,
        },
    )

    # UTF-8 BOM-encoded DONE.json + active card referencing it
    bom_done_path = runs_dir / "l3-bom-done" / "DONE.json"
    _write_json(
        bom_done_path,
        {
            "schema_version": "1.0",
            "slot": "l3-bom-done",
            "conversation_id": bom_done_cid,
            "level": "L3",
            "role": "builder",
            "status": "completed",
            "deliverable_path": str(runs_dir / "l3-bom-done" / "deliverable.md"),
            "completed_utc": "2026-12-30T20:00:00Z",
        },
        bom=True,
    )
    (runs_dir / "l3-bom-done" / "deliverable.md").write_text("# Done\n", encoding="utf-8")
    _write_json(
        active_dir / f"{bom_done_cid}.json",
        {
            "conversation_id": bom_done_cid,
            "slot": "l3-bom-done",
            "level": "L3",
            "role": "builder",
            "active": True,
            "done_sentinel": str(bom_done_path),
            "parent_conversation_id": old_l0_cid,
            "parent_cid": old_l0_cid,
        },
    )

    # Archived slot in shifts/archive/ whose runs/<slot>/pcp_card.json still exists
    _write_json(
        archive_dir / f"{archived_slot_cid}.json",
        {
            "conversation_id": archived_slot_cid,
            "slot": "l2-archived-slot",
            "level": "L2",
            "status": "archived",
            "archived": True,
            "active": False,
        },
    )
    _write_json(
        runs_dir / "l2-archived-slot" / "pcp_card.json",
        {
            "conversation_id": archived_slot_cid,
            "slot": "l2-archived-slot",
            "level": "L2",
            "status": "RUNNING",
            "active": True,
        },
    )

    # 85 level=unknown and retired legacy root JSONs in shifts/
    unknown_root_cids: list[str] = []
    for i in range(100, 185):
        cid = _mk_uuid(i)
        unknown_root_cids.append(cid)
        is_unknown = i < 160
        _write_json(
            shifts_dir / f"{cid}.json",
            {
                "conversation_id": cid,
                "slot": f"legacy-{i}",
                "level": "unknown" if is_unknown else "L2",
                "status": "unknown" if is_unknown else "retired",
                "retired": not is_unknown,
                "active": False,
            },
        )

    # 22 stale zombies + *.staleness / *.staleness.json sidecars in shifts/active/
    zombie_active_cids: list[str] = []
    for i in range(200, 222):
        cid = _mk_uuid(i)
        zombie_active_cids.append(cid)
        _write_json(
            active_dir / f"{cid}.json",
            {
                "conversation_id": cid,
                "slot": f"zombie-{i}",
                "level": "L2",
                "status": "retired",
                "retired": True,
                "active": False,
            },
        )
        _write_json(
            active_dir / f"{cid}.staleness.json",
            {"conversation_id": cid, "stale": True, "score": 99},
        )
        (active_dir / f"{cid}.staleness").write_text("stale\n", encoding="utf-8")

    return {
        "repo_root": repo_root,
        "ops_dir": ops_dir,
        "shifts_dir": shifts_dir,
        "active_dir": active_dir,
        "archive_dir": archive_dir,
        "runs_dir": runs_dir,
        "old_l0_cid": old_l0_cid,
        "new_l0_cid": new_l0_cid,
        "cos1_cid": cos1_cid,
        "cos2_cid": cos2_cid,
        "live_active_child_cid": live_active_child_cid,
        "live_root_child_cid": live_root_child_cid,
        "live_run_child_cid": live_run_child_cid,
        "archived_slot_cid": archived_slot_cid,
        "bom_done_cid": bom_done_cid,
        "bom_done_path": bom_done_path,
        "unknown_root_cids": unknown_root_cids,
        "zombie_active_cids": zombie_active_cids,
    }


def test_shift_rotate_end_to_end_lossless_and_bounded_hygiene(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = _build_production_ops_fixture(tmp_path)
    repo_root: pathlib.Path = fx["repo_root"]
    ops_dir: pathlib.Path = fx["ops_dir"]
    shifts_dir: pathlib.Path = fx["shifts_dir"]
    active_dir: pathlib.Path = fx["active_dir"]
    archive_dir: pathlib.Path = fx["archive_dir"]
    runs_dir: pathlib.Path = fx["runs_dir"]

    live_set = [
        fx["new_l0_cid"],
        fx["cos1_cid"],
        fx["cos2_cid"],
        fx["live_active_child_cid"],
        fx["live_root_child_cid"],
        fx["live_run_child_cid"],
    ]

    class _FakeBus:
        def call_cs(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
            if method == "ListConversations":
                return {"conversations": [{"conversationId": c, "archived": False} for c in live_set]}
            return {}

    monkeypatch.setattr(bus_tidy, "resolve_org_bus", lambda _mod=None: _FakeBus())

    # 1. Dry-run first via live CLI entrypoint: zero mutations
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc_dry = fractalpus.cli.main(
            [
                "shift",
                "rotate",
                "--role-key",
                "@l0",
                "--from-cid",
                fx["old_l0_cid"],
                "--new-cid",
                fx["new_l0_cid"],
                "--repo-root",
                str(repo_root),
                "--shifts-dir",
                str(shifts_dir),
                "--no-notify",
                "--no-retire",
                "--dry-run",
                "--json",
            ]
        )
    assert rc_dry == 0
    dry_payload = json.loads(buf.getvalue())
    assert dry_payload.get("dry_run") is True
    # Directory still points to old L0 after dry-run
    assert _resolve_role_cid("@l0", ops_dir=ops_dir) == fx["old_l0_cid"]

    # 2. Live atomic shift rotate via live CLI entrypoint
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc_live = fractalpus.cli.main(
            [
                "shift",
                "rotate",
                "--role-key",
                "@l0",
                "--from-cid",
                fx["old_l0_cid"],
                "--new-cid",
                fx["new_l0_cid"],
                "--repo-root",
                str(repo_root),
                "--shifts-dir",
                str(shifts_dir),
                "--no-notify",
                "--no-retire",
                "--json",
            ]
        )
    assert rc_live == 0
    live_payload = json.loads(buf.getvalue())
    assert live_payload.get("ok") is True

    # (a) @l0 rebound to new_l0_cid; @cos-1 and @cos-2 preserved
    assert _resolve_role_cid("@l0", ops_dir=ops_dir) == fx["new_l0_cid"]
    assert _resolve_role_cid("@cos-1", ops_dir=ops_dir) == fx["cos1_cid"]
    assert _resolve_role_cid("@cos-2", ops_dir=ops_dir) == fx["cos2_cid"]

    # (b) New L0 card has BOTH parent_conversation_id & parent_cid cleared
    new_l0_card = json.loads((active_dir / f"{fx['new_l0_cid']}.json").read_text(encoding="utf-8-sig"))
    assert not new_l0_card.get("parent_conversation_id")
    assert not new_l0_card.get("parent_cid")

    # (c) Live children across shifts/active/*.json, shifts/*.json, and runs/*/pcp_card.json
    #     have BOTH parent_conversation_id AND parent_cid rewritten to new_l0_cid
    for card_path in (
        active_dir / f"{fx['cos1_cid']}.json",
        active_dir / f"{fx['cos2_cid']}.json",
        active_dir / f"{fx['live_active_child_cid']}.json",
        shifts_dir / f"{fx['live_root_child_cid']}.json",
        runs_dir / "l2-run-child" / "pcp_card.json",
    ):
        assert card_path.is_file(), f"Expected preserved live card: {card_path}"
        card = json.loads(card_path.read_text(encoding="utf-8-sig"))
        assert card["parent_conversation_id"] == fx["new_l0_cid"]
        assert card["parent_cid"] == fx["new_l0_cid"]

    # (d) Stale zombies + staleness sidecars archived out of shifts/active/
    for zcid in fx["zombie_active_cids"]:
        assert not (active_dir / f"{zcid}.json").exists()
        assert not (active_dir / f"{zcid}.staleness.json").exists()
        assert not (active_dir / f"{zcid}.staleness").exists()
        assert (archive_dir / f"{zcid}.json").is_file()

    # (e) Legacy level=unknown & retired root cards compacted into shifts/archive/
    for ucid in fx["unknown_root_cids"]:
        assert not (shifts_dir / f"{ucid}.json").exists()
        assert (archive_dir / f"{ucid}.json").is_file()


def test_rebind_all_active_depth_discovery(tmp_path: pathlib.Path) -> None:
    fx = _build_production_ops_fixture(tmp_path)
    result, rc = supervisor_rebind_children(
        manifest_path="",
        new_parent_cid=fx["new_l0_cid"],
        from_parent_cid=fx["old_l0_cid"],
        shifts_dir=str(fx["shifts_dir"]),
        repo_root=str(fx["repo_root"]),
        dry_run=False,
        no_notify=True,
        only_live=False,
    )
    assert rc == 0
    assert result["discovered_count"] >= 4
    # Verify runs/*/pcp_card.json and shifts/active/*.json both updated
    run_card = json.loads((fx["runs_dir"] / "l2-run-child" / "pcp_card.json").read_text(encoding="utf-8-sig"))
    assert run_card["parent_conversation_id"] == fx["new_l0_cid"]
    assert run_card["parent_cid"] == fx["new_l0_cid"]
    active_card = json.loads(
        (fx["active_dir"] / f"{fx['live_active_child_cid']}.json").read_text(encoding="utf-8-sig")
    )
    assert active_card["parent_conversation_id"] == fx["new_l0_cid"]
    assert active_card["parent_cid"] == fx["new_l0_cid"]


def test_unified_bus_status_and_bom_done_json(tmp_path: pathlib.Path) -> None:
    fx = _build_production_ops_fixture(tmp_path)
    resolve_org_bus()

    # 1. UTF-8 BOM DONE.json validates cleanly via done_honesty_cell
    val_res = validate_done_sentinel(
        fx["bom_done_path"],
        expected_cid=fx["bom_done_cid"],
        expected_slot="l3-bom-done",
    )
    assert val_res.get("valid") is True, f"BOM DONE.json failed validation: {val_res}"

    # 2. Unified `bus status` vs `bus status --summary` agree 100%
    base_kwargs = {
        "manifest": "",
        "all_active": True,
        "tree": False,
        "ascii": False,
        "json": True,
        "format": "json",
        "shifts_dir": str(fx["shifts_dir"]),
        "repo_root": str(fx["repo_root"]),
        "max_age_hours": 0.0,
        "include_retired": False,
        "only_active": True,
        "all": False,
    }

    buf_full = io.StringIO()
    with redirect_stdout(buf_full):
        rc_full = cmd_status(argparse.Namespace(summary=False, **base_kwargs))
    assert rc_full == 0
    rows = json.loads(buf_full.getvalue())

    buf_sum = io.StringIO()
    with redirect_stdout(buf_sum):
        rc_sum = cmd_status(argparse.Namespace(summary=True, **base_kwargs))
    assert rc_sum == 0
    summary = json.loads(buf_sum.getvalue())

    assert summary["total"] == len(rows)
    row_cids = {r["conversation_id"] for r in rows}
    # Staleness sidecars never appear as rows
    assert not any(".staleness" in str(r.get("slot") or "") for r in rows)
    # Archived slot whose runs/<slot>/pcp_card.json still exists is NOT double-counted as live
    assert fx["archived_slot_cid"] not in row_cids
    # BOM DONE.json card is recognized as DONE
    bom_rows = [r for r in rows if r["conversation_id"] == fx["bom_done_cid"]]
    assert len(bom_rows) == 1
    assert bom_rows[0]["has_done"] is True
    assert bom_rows[0]["status"] == "DONE"
    assert summary["done"] >= 1


def test_shift_hygiene_standalone(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fx = _build_production_ops_fixture(tmp_path)
    live_set = [
        fx["new_l0_cid"],
        fx["cos1_cid"],
        fx["cos2_cid"],
        fx["live_active_child_cid"],
        fx["live_root_child_cid"],
        fx["live_run_child_cid"],
    ]

    class _FakeBus:
        def call_cs(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
            if method == "ListConversations":
                return {"conversations": [{"conversationId": c, "archived": False} for c in live_set]}
            return {}

    monkeypatch.setattr(bus_tidy, "resolve_org_bus", lambda _mod=None: _FakeBus())
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = fractalpus.cli.main(
            [
                "shift",
                "hygiene",
                "--repo-root",
                str(fx["repo_root"]),
                "--shifts-dir",
                str(fx["shifts_dir"]),
                "--json",
            ]
        )
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload.get("ok") is True
    # Live @role CIDs and live active cards preserved
    assert (fx["active_dir"] / f"{fx['cos1_cid']}.json").is_file()
    assert (fx["active_dir"] / f"{fx['cos2_cid']}.json").is_file()
    assert (fx["active_dir"] / f"{fx['live_active_child_cid']}.json").is_file()
    # Zombies and legacy unknown root cards archived
    assert not (fx["active_dir"] / f"{fx['zombie_active_cids'][0]}.json").exists()
    assert not (fx["shifts_dir"] / f"{fx['unknown_root_cids'][0]}.json").exists()
