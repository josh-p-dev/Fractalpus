"""BH-14C (#9539) behavioral tests for `fractalpus.strangler_cells.supervisor_cards_helpers`
and its Strangler-Fig re-export/delegation through `fractalpus.supervisor.cards`.
"""
from __future__ import annotations

import json
import pathlib

from fractalpus import supervisor
from fractalpus.strangler_cells import supervisor_cards_helpers as helpers
from fractalpus.supervisor import cards


def _write_json(path: pathlib.Path, payload: dict) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def test_cards_reexports_all_extracted_helpers_identically() -> None:
    expected_names = (
        "_DEAD_CONV_STATES",
        "_SHIFT_CARD_LOOKUP_SUBDIRS",
        "_build_manifest_entry_from_card",
        "_build_predecessor_to_successor_index",
        "_card_cid",
        "_card_parent_cid",
        "_card_recency_key",
        "_collect_deduped_card_paths",
        "_direct_shift_card_candidates",
        "_discover_active_card_paths",
        "_discover_active_manifest_paths",
        "_discover_card_paths_for_cid",
        "_extract_predecessor_cids",
        "_format_rebind_notice",
        "_is_card_inactive",
        "_is_ephemeral_staging_path",
        "_is_excluded_card_sidecar",
        "_is_l0_record",
        "_is_live_conv_state",
        "_is_successor_of_cid",
        "_linked_card_has_parent",
        "_lookup_successor_cid",
        "_norm_dedup_path_key",
        "_read_shift_index_card",
        "_resolve_all_shifts_dirs_for_manifest",
        "_resolve_retirement_paths",
        "_resolve_rotated_successor_cid",
        "_resolve_shifts_dir_for_manifest",
    )
    for name in expected_names:
        assert getattr(cards, name) is getattr(helpers, name), f"Mismatch for {name}"


def test_card_identity_and_staging_helpers() -> None:
    assert helpers._card_cid({"conversation_id": "cid-1", "cid": "legacy"}) == "cid-1"
    assert helpers._card_cid({"cid": " legacy-2 "}) == "legacy-2"
    assert helpers._card_cid(None) == ""

    assert helpers._card_parent_cid({"parent_conversation_id": "p-1"}) == "p-1"
    assert helpers._card_parent_cid({"parent_cid": "p-legacy"}) == "p-legacy"
    assert helpers._card_parent_cid({}) == ""

    assert helpers._is_ephemeral_staging_path("/tmp/fractalpus_rebind_stage_abc/card.json")
    assert not helpers._is_ephemeral_staging_path("/repo/.ops/shifts/active/card.json")

    assert helpers._is_live_conv_state("RUNNING")
    assert not helpers._is_live_conv_state("ARCHIVED")
    assert not helpers._is_live_conv_state("RUN_STATE_ERROR_TIMEOUT")


def test_build_manifest_entry_and_l0_detection(tmp_path: pathlib.Path) -> None:
    durable_card = tmp_path / "shifts" / "active" / "cid-child.json"
    entry = helpers._build_manifest_entry_from_card(
        {
            "slot": "bh14c",
            "parent_cid": "p-old",
            "pcp_level": "L2",
            "extra_noise": "ignored",
        },
        "cid-child",
        durable_card,
    )
    assert entry["conversation_id"] == "cid-child"
    assert entry["parent_conversation_id"] == "p-old"
    assert entry["pcp_card_path"] == str(durable_card)
    assert "extra_noise" not in entry

    staged_card = tmp_path / "fractalpus_rebind_stage_123" / "cid-child.json"
    staged_entry = helpers._build_manifest_entry_from_card({}, "cid-child", staged_card)
    assert "pcp_card_path" not in staged_entry

    assert helpers._is_l0_record({"pcp_level": "L0"})
    assert not helpers._is_l0_record({"pcp_level": "L2"}, {"level": "L3"})


def test_format_rebind_notice_variants(tmp_path: pathlib.Path) -> None:
    mp = tmp_path / "manifest.json"
    msg = helpers._format_rebind_notice(
        slot="lane-a",
        old_parent_cid="old-cid",
        new_parent_cid="new-cid",
        manifest_path=mp,
    )
    assert "[L0 REBIND — DO NOT REPLY]" in msg
    assert "`lane-a`" in msg
    assert "`old-cid`" in msg
    assert "`new-cid`" in msg
    assert str(mp) in msg

    auto_msg = helpers._format_rebind_notice(
        slot="",
        old_parent_cid="",
        new_parent_cid="new-cid-2",
        manifest_path=None,
    )
    assert "(unset)" in auto_msg
    assert "auto-discovered" in auto_msg


def test_discover_active_cards_and_manifests_filters_sidecars(tmp_path: pathlib.Path) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    c1 = _write_json(shifts / "active" / "cid-1.json", {"conversation_id": "cid-1"})
    c2 = _write_json(shifts / "cid-2.json", {"conversation_id": "cid-2"})
    c3 = _write_json(shifts / "run_sub" / "pcp_card.json", {"conversation_id": "cid-3"})
    c4 = _write_json(tmp_path / ".ops" / "runs" / "r1" / "pcp_card.json", {"conversation_id": "cid-4"})
    _write_json(shifts / "active" / "manifest.json", {"conversations": []})
    _write_json(shifts / "team_manifest.json", {"conversations": []})
    _write_json(shifts / "cid-1.staleness.json", {"stale": True})

    found_cards = helpers._discover_active_card_paths(shifts)
    assert {p.resolve() for p in found_cards} == {
        c1.resolve(),
        c2.resolve(),
        c3.resolve(),
        c4.resolve(),
    }

    found_manifests = helpers._discover_active_manifest_paths(shifts)
    assert len(found_manifests) == 2
    assert {p.name for p in found_manifests} == {"manifest.json", "team_manifest.json"}


def test_collect_deduped_card_paths_prefers_explicit_flag(tmp_path: pathlib.Path) -> None:
    shifts = tmp_path / "shifts"
    active_card = shifts / "active" / "cid-x.json"
    _write_json(active_card, {"conversation_id": "cid-x"})
    deduped = helpers._collect_deduped_card_paths(
        {"pcp_card_path": str(active_card), "pcp_card_indices": [str(active_card)]},
        "cid-x",
        shifts,
    )
    matches = [item for item in deduped if item[0] == active_card.resolve()]
    assert matches == [(active_card.resolve(), True)]


def test_discover_card_paths_for_cid_and_retirement_paths(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    shifts = repo / ".ops" / "shifts"
    card_main = _write_json(
        shifts / "active" / "cid-r.json",
        {"conversation_id": "cid-r", "output_dir": str(repo / ".ops" / "runs" / "r")},
    )
    card_run = _write_json(
        repo / ".ops" / "runs" / "r" / "pcp_card.json",
        {"conversation_id": "cid-r"},
    )
    manifest = _write_json(
        shifts / "manifest.json",
        {"conversations": [{"conversation_id": "cid-r", "pcp_card_path": str(card_main)}]},
    )

    found = helpers._discover_card_paths_for_cid(
        "cid-r",
        shifts_dir=str(shifts),
        repo_root=str(repo),
        manifest_path=str(manifest),
    )
    assert {p.resolve() for p, _ in found} == {card_main.resolve(), card_run.resolve()}

    root, resolved_shifts = helpers._resolve_retirement_paths(
        str(manifest),
        repo_root="",
        shifts_dir=".ops/shifts",
    )
    assert pathlib.Path(root).resolve() == repo.resolve()
    assert resolved_shifts == shifts.resolve()


def test_predecessor_successor_chain_and_branch_selection(tmp_path: pathlib.Path) -> None:
    shifts = tmp_path / "shifts"
    _write_json(
        shifts / "active" / "c1.json",
        {"conversation_id": "c1", "status": "retired", "retired": True, "successor_cid": "c2"},
    )
    _write_json(
        shifts / "active" / "c2.json",
        {"conversation_id": "c2", "status": "retired", "retired": True, "predecessor_cid": "c1"},
    )
    _write_json(
        shifts / "active" / "c3-stale.json",
        {
            "conversation_id": "c3-stale",
            "status": "retired",
            "retired": True,
            "predecessor_cid": "c2",
            "updated_utc": "2027-01-01T00:00:00Z",
        },
    )
    _write_json(
        shifts / "active" / "c3-live.json",
        {
            "conversation_id": "c3-live",
            "status": "active",
            "predecessor_cid": "c2",
            "updated_utc": "2027-01-01T01:00:00Z",
        },
    )

    assert helpers._lookup_successor_cid("c1", [shifts]) == "c2"
    rev_index = helpers._build_predecessor_to_successor_index([shifts])
    assert set(rev_index["c2"]) == {"c3-live", "c3-stale"}

    c3_live_card = helpers._read_shift_index_card("c3-live", [shifts])
    assert c3_live_card is not None
    assert helpers._is_successor_of_cid("c3-live", "c1", c3_live_card, [shifts])
    assert helpers._card_recency_key(c3_live_card) == "2027-01-01T01:00:00Z"

    effective, superseded = helpers._resolve_rotated_successor_cid(
        {"conversation_id": "c1"},
        "c1",
        [shifts],
        predecessor_index=rev_index,
    )
    assert effective == "c3-live"
    assert superseded == {"c1", "c2"}


def test_linked_card_has_parent_detects_interrupted_rebind(tmp_path: pathlib.Path) -> None:
    shifts = tmp_path / "shifts"
    nested = _write_json(
        shifts / "nested" / "pcp_card.json",
        {"conversation_id": "cid-link", "parent_conversation_id": "old-parent"},
    )
    index_path = _write_json(
        shifts / "active" / "cid-link.json",
        {
            "conversation_id": "cid-link",
            "parent_conversation_id": "new-parent",
            "pcp_card_path": str(nested),
        },
    )
    index_card = json.loads(index_path.read_text(encoding="utf-8"))
    assert helpers._linked_card_has_parent(index_card, "cid-link", "old-parent", index_path)
    assert not helpers._linked_card_has_parent(index_card, "cid-link", "other-parent", index_path)


def test_live_supervisor_entrypoint_stamps_and_prunes_shift_cards(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    shifts = repo / ".ops" / "shifts"
    active_card = _write_json(
        shifts / "active" / "cid-live.json",
        {
            "conversation_id": "cid-live",
            "parent_conversation_id": "p-old",
            "slot": "bh14c-live",
            "status": "active",
            "output_dir": str(repo / ".ops" / "runs" / "live"),
        },
    )
    run_card = _write_json(
        repo / ".ops" / "runs" / "live" / "pcp_card.json",
        {
            "conversation_id": "cid-live",
            "parent_conversation_id": "p-old",
            "status": "active",
        },
    )
    manifest = _write_json(
        shifts / "manifest.json",
        {"conversations": [{"conversation_id": "cid-live", "pcp_card_path": str(active_card)}]},
    )

    stamped = supervisor._stamp_retired_shift_cards(
        "cid-live",
        archived=True,
        shifts_dir=str(shifts),
        repo_root=str(repo),
        manifest_path=str(manifest),
        now_utc="2027-01-01T03:00:00Z",
        retire_reason="bh14c_test",
    )
    assert {pathlib.Path(p).resolve() for p in stamped} == {
        active_card.resolve(),
        run_card.resolve(),
    }
    for card_path in (active_card, run_card):
        data = json.loads(card_path.read_text(encoding="utf-8"))
        assert data["status"] == "retired"
        assert data["retired"] is True
        assert data["active"] is False
        assert data["archived"] is True
        assert data["retire_reason"] == "bh14c_test"

    stale_archived = _write_json(
        shifts / "cid-archived.json",
        {"conversation_id": "cid-archived", "archived": True, "status": "active"},
    )
    prune_report = supervisor.prune_shift_cards(
        shifts_dir=str(shifts),
        repo_root=str(repo),
        now_utc="2027-01-01T04:00:00Z",
    )
    assert prune_report["pruned_count"] == 1
    assert pathlib.Path(prune_report["pruned"][0]).resolve() == stale_archived.resolve()
    pruned_data = json.loads(stale_archived.read_text(encoding="utf-8"))
    assert pruned_data["retired"] is True
    assert pruned_data["active"] is False
    assert pruned_data["status"] == "retired"


def test_live_supervisor_rebind_children_reaches_cards_helpers(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    shifts = repo / ".ops" / "shifts"
    child_card = _write_json(
        shifts / "active" / "cid-child-rb.json",
        {
            "conversation_id": "cid-child-rb",
            "parent_conversation_id": "p-old",
            "slot": "lane-rb",
            "pcp_level": "L2",
            "status": "active",
        },
    )
    manifest = _write_json(
        shifts / "manifest.json",
        {
            "parent_conversation_id": "p-old",
            "conversations": [
                {
                    "conversation_id": "cid-child-rb",
                    "parent_conversation_id": "p-old",
                    "slot": "lane-rb",
                    "pcp_level": "L2",
                    "pcp_card_path": str(child_card),
                }
            ],
        },
    )

    report, rc = cards.rebind_children(
        manifest_path=manifest,
        new_parent_cid="p-new",
        from_parent_cid="p-old",
        shifts_dir=str(shifts),
        repo_root=str(repo),
        no_notify=True,
    )
    assert rc == 0
    assert report["new_parent_cid"] == "p-new"
    assert len(report["rebound"]) == 1
    assert report["rebound"][0]["conversation_id"] == "cid-child-rb"

    updated_card = json.loads(child_card.read_text(encoding="utf-8"))
    assert updated_card["parent_conversation_id"] == "p-new"
    updated_manifest = json.loads(manifest.read_text(encoding="utf-8"))
    assert updated_manifest["conversations"][0]["parent_conversation_id"] == "p-new"
