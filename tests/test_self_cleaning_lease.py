"""Behavioral proofs for depot://org/self-cleaning-lease & thin retire.py hook."""
from __future__ import annotations

import json
from pathlib import Path
import pytest

from fractalpus.bus.retire import _archive_retired_card_files
from fractalpus.bus.self_cleaning_lease import (
    LeaseManager,
    active_shift_card_path,
    archive_shift_card_path,
    is_shift_card_payload,
    list_active_shift_cards,
    reject_non_shift_in_active_dir,
    resolve_manifest_path,
    sweep_non_shift_manifests,
    transition_shift_card_to_archive,
    write_active_shift_card,
)


def _card(cid: str, parent_cid: str | None = None, level: str = "L3") -> dict[str, object]:
    payload: dict[str, object] = {
        "conversation_id": cid,
        "level": level,
        "status": "active",
    }
    if parent_cid is not None:
        payload["parent_conversation_id"] = parent_cid
    return payload


def test_lease_scope_normal_and_exception_cleanup(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    cleaned_worktrees: list[str] = []
    closed_issues: list[tuple[int, str]] = []
    retired_cids: list[str] = []

    mgr = LeaseManager(
        ops_dir,
        shifts_dir=shifts_dir,
        worktree_cleanup_fn=lambda wt: cleaned_worktrees.append(wt),
        issue_close_fn=lambda num, cid: closed_issues.append((num, cid)),
        retire_callback=lambda cid: retired_cids.append(cid),
    )

    # 1. Normal exit cleans up parent + child.
    write_active_shift_card(shifts_dir, "cid-normal", _card("cid-normal", level="L2"))
    with mgr.lease_scope("cid-normal", issue_number=101, worktree_path="/wt/normal"):
        write_active_shift_card(shifts_dir, "cid-normal-child", _card("cid-normal-child", "cid-normal"))
        mgr.acquire_lease("cid-normal-child", parent_cid="cid-normal", issue_number=102, worktree_path="/wt/child")

    assert retired_cids == ["cid-normal-child", "cid-normal"]
    assert cleaned_worktrees == ["/wt/child", "/wt/normal"]
    assert closed_issues == [(102, "cid-normal-child"), (101, "cid-normal")]
    assert mgr.list_active_leases() == []
    assert list_active_shift_cards(shifts_dir) == []
    assert archive_shift_card_path(shifts_dir, "cid-normal").is_file()
    assert archive_shift_card_path(shifts_dir, "cid-normal-child").is_file()

    # 2. Unhandled RuntimeError still fires full cleanup AND propagates the exception.
    cleaned_worktrees.clear()
    closed_issues.clear()
    retired_cids.clear()
    write_active_shift_card(shifts_dir, "cid-boom", _card("cid-boom", level="L2"))

    with pytest.raises(RuntimeError, match="simulated crash"):
        with mgr.lease_scope("cid-boom", issue_number=202, worktree_path="/wt/boom"):
            write_active_shift_card(shifts_dir, "cid-boom-child", _card("cid-boom-child", "cid-boom"))
            mgr.acquire_lease("cid-boom-child", parent_cid="cid-boom", issue_number=203)
            raise RuntimeError("simulated crash")

    assert retired_cids == ["cid-boom-child", "cid-boom"]
    assert cleaned_worktrees == ["/wt/boom"]
    assert closed_issues == [(203, "cid-boom-child"), (202, "cid-boom")]
    assert mgr.list_active_leases() == []
    assert list_active_shift_cards(shifts_dir) == []
    archived_boom = json.loads(archive_shift_card_path(shifts_dir, "cid-boom").read_text(encoding="utf-8"))
    assert archived_boom["status"] == "retired"
    assert archived_boom["retired_utc"]


def test_deep_3_level_post_order_cascade_retirement(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    retire_order: list[str] = []

    mgr = LeaseManager(
        ops_dir,
        shifts_dir=shifts_dir,
        worktree_cleanup_fn=lambda _wt: None,
        issue_close_fn=lambda _num, _cid: None,
        retire_callback=lambda cid: retire_order.append(cid),
    )

    chain = [
        ("cid-l1", None, "L1"),
        ("cid-l2", "cid-l1", "L2"),
        ("cid-l3", "cid-l2", "L3"),
        ("cid-leaf", "cid-l3", "leaf"),
    ]
    for cid, parent_cid, level in chain:
        write_active_shift_card(shifts_dir, cid, _card(cid, parent_cid, level))
        mgr.acquire_lease(cid, parent_cid=parent_cid)

    receipt = mgr.release_lease("cid-l1", cascade=True)

    assert retire_order == ["cid-leaf", "cid-l3", "cid-l2", "cid-l1"]
    assert receipt["retired_order"] == ["cid-leaf", "cid-l3", "cid-l2", "cid-l1"]
    assert mgr.list_active_leases() == []
    assert list_active_shift_cards(shifts_dir) == []
    assert list((ops_dir / "leases").glob("*.json")) == []

    for cid, _, _ in chain:
        archived_path = archive_shift_card_path(shifts_dir, cid)
        assert archived_path.is_file()
        data = json.loads(archived_path.read_text(encoding="utf-8"))
        assert data["status"] == "retired"
        assert data["retired_utc"]
        assert (ops_dir / "leases" / "archive" / f"{cid}.json").is_file()


def test_atomic_rebind_preserves_rebound_subtree_on_old_parent_retire(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    mgr = LeaseManager(
        ops_dir,
        shifts_dir=shifts_dir,
        worktree_cleanup_fn=lambda _wt: None,
        issue_close_fn=lambda _num, _cid: None,
    )

    for cid, parent in [
        ("parent-a", None),
        ("parent-b", None),
        ("child-1", "parent-a"),
        ("grandchild-1a", "child-1"),
        ("child-2", "parent-a"),
    ]:
        write_active_shift_card(shifts_dir, cid, _card(cid, parent))
        mgr.acquire_lease(cid, parent_cid=parent)

    rebound = mgr.atomic_rebind("child-1", "parent-b")
    assert rebound.parent_cid == "parent-b"
    assert rebound.rebound_from_cid == "parent-a"

    receipt = mgr.release_lease("parent-a", cascade=True)

    assert receipt["retired_order"] == ["child-2", "parent-a"]
    assert archive_shift_card_path(shifts_dir, "parent-a").is_file()
    assert archive_shift_card_path(shifts_dir, "child-2").is_file()

    # Rebound subtree remains 100% active under Parent B.
    active_ids = {r.cid for r in mgr.list_active_leases()}
    assert active_ids == {"parent-b", "child-1", "grandchild-1a"}
    assert active_shift_card_path(shifts_dir, "child-1").is_file()
    assert active_shift_card_path(shifts_dir, "grandchild-1a").is_file()

    child_card = json.loads(active_shift_card_path(shifts_dir, "child-1").read_text(encoding="utf-8"))
    assert child_card["parent_conversation_id"] == "parent-b"


def test_legacy_migration_and_strict_manifest_separation(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    manifests_dir = ops_dir / "manifests"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    # Legacy root card transitions cleanly to shifts/archive/.
    legacy_card = shifts_dir / "cid-legacy.json"
    legacy_card.write_text(json.dumps(_card("cid-legacy")), encoding="utf-8")
    archived = transition_shift_card_to_archive(shifts_dir, "cid-legacy")
    assert archived == archive_shift_card_path(shifts_dir, "cid-legacy")
    assert not legacy_card.exists()
    assert json.loads(archived.read_text(encoding="utf-8"))["status"] == "retired"

    # Strict manifest routing and rejection.
    manifest_payload = {"conversations": [{"cid": "a"}], "wave": "w1"}
    assert not is_shift_card_payload(manifest_payload)
    assert resolve_manifest_path(ops_dir, "wave_manifest.json") == manifests_dir / "wave_manifest.json"
    with pytest.raises(ValueError):
        resolve_manifest_path(ops_dir, "../escape.json")
    with pytest.raises(ValueError):
        write_active_shift_card(shifts_dir, "cid-bad", manifest_payload)
    with pytest.raises(ValueError):
        reject_non_shift_in_active_dir(shifts_dir / "active" / "wave_manifest.json", _card("cid-ok"))

    # Plant non-shift manifests in shifts/ and shifts/active/ + one valid shift card.
    write_active_shift_card(shifts_dir, "cid-valid", _card("cid-valid"))
    (shifts_dir / "wave_manifest.json").write_text(json.dumps(manifest_payload), encoding="utf-8")
    (shifts_dir / "active" / "registry.json").write_text(json.dumps({"items": []}), encoding="utf-8")

    active_cards = list_active_shift_cards(shifts_dir)
    assert [c["conversation_id"] for c in active_cards] == ["cid-valid"]

    moved = sweep_non_shift_manifests(shifts_dir, manifests_dir)
    assert len(moved) == 2
    assert (manifests_dir / "wave_manifest.json").is_file()
    assert (manifests_dir / "registry.json").is_file()
    assert active_shift_card_path(shifts_dir, "cid-valid").is_file()


def test_retire_py_thin_hook_archives_and_cascades_leases(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    shifts_dir = ops_dir / "shifts"
    mgr = LeaseManager(
        ops_dir,
        shifts_dir=shifts_dir,
        worktree_cleanup_fn=lambda _wt: None,
        issue_close_fn=lambda _num, _cid: None,
    )

    write_active_shift_card(shifts_dir, "cid-parent", _card("cid-parent", level="L2"))
    write_active_shift_card(shifts_dir, "cid-child", _card("cid-child", "cid-parent", level="L3"))
    mgr.acquire_lease("cid-parent")
    mgr.acquire_lease("cid-child", parent_cid="cid-parent")

    moved = _archive_retired_card_files(shifts_dir, ["cid-parent"])

    assert str(archive_shift_card_path(shifts_dir, "cid-child")) in moved
    assert str(archive_shift_card_path(shifts_dir, "cid-parent")) in moved
    assert mgr.list_active_leases() == []
    assert list_active_shift_cards(shifts_dir) == []
