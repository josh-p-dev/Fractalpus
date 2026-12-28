"""Regression tests for `bus directory rebind` persisting --slot and --parent-cid."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from fractalpus.comms.directory import (
    get_rotation_journal,
    list_inbox,
    load_directory,
    rebind_logical_role,
    register_entry,
    spool_to_inbox,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_bus(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", "bus", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_rebind_logical_role_updates_slot_and_parent_cid(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    register_entry(
        "@l0",
        "cid-shift6",
        slot="l0_shift6_gen2",
        role="l0_orchestrator",
        level="L0",
        parent_cid="parent-old",
        ops_dir=ops_dir,
    )

    rebound = rebind_logical_role(
        "@l0",
        "cid-shift9",
        old_cid="cid-shift6",
        slot="l0_shift9_gen2",
        parent_cid="parent-new",
        ops_dir=ops_dir,
    )

    assert rebound["conversation_id"] == "cid-shift9"
    assert rebound["slot"] == "l0_shift9_gen2"
    assert rebound["parent_cid"] == "parent-new"
    assert rebound["previous_cids"] == ["cid-shift6"]

    stored = load_directory(ops_dir=ops_dir)["entries"]["@l0"]
    assert stored["slot"] == "l0_shift9_gen2"
    assert stored["parent_cid"] == "parent-new"
    assert stored["role"] == "l0_orchestrator"
    assert stored["level"] == "L0"

    journal = get_rotation_journal(ops_dir=ops_dir, role_key="@l0")
    assert len(journal) == 1
    assert journal[0]["old_cid"] == "cid-shift6"
    assert journal[0]["new_cid"] == "cid-shift9"
    assert journal[0]["slot"] == "l0_shift9_gen2"
    assert journal[0]["parent_cid"] == "parent-new"


def test_rebind_logical_role_preserves_slot_and_parent_when_omitted(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    register_entry(
        "@cos",
        "cid-cos-1",
        slot="cos_slot_1",
        role="chief_of_staff",
        level="L1",
        parent_cid="l0-cid-1",
        ops_dir=ops_dir,
    )

    rebound = rebind_logical_role("@cos", "cid-cos-2", old_cid="cid-cos-1", ops_dir=ops_dir)
    assert rebound["slot"] == "cos_slot_1"
    assert rebound["parent_cid"] == "l0-cid-1"

    # Whitespace-only overrides must also preserve existing values.
    rebound_ws = rebind_logical_role(
        "@cos",
        "cid-cos-3",
        old_cid="cid-cos-2",
        slot="   ",
        parent_cid="",
        ops_dir=ops_dir,
    )
    assert rebound_ws["slot"] == "cos_slot_1"
    assert rebound_ws["parent_cid"] == "l0-cid-1"

    # Partial update only overwrites the supplied field.
    rebound_partial = rebind_logical_role(
        "@cos",
        "cid-cos-4",
        old_cid="cid-cos-3",
        slot="cos_slot_4",
        ops_dir=ops_dir,
    )
    assert rebound_partial["slot"] == "cos_slot_4"
    assert rebound_partial["parent_cid"] == "l0-cid-1"


def test_rebind_logical_role_redacts_secrets_and_migrates_envelopes(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    old_cid = "cid-old-secret"
    new_cid = "cid-new-secret"
    fake_token = "sk" + "-proj-" + "1234567890abcdefghijklmnop"

    register_entry(
        "@l0",
        old_cid,
        slot="l0_initial",
        parent_cid="parent-initial",
        ops_dir=ops_dir,
    )
    spool_to_inbox(
        old_cid,
        {
            "to": "@l0",
            "idempotency_key": "idem-migrate-1",
            "kind": "PR_READY",
            "message": "pending handoff",
        },
        ops_dir=ops_dir,
    )

    rebound = rebind_logical_role(
        "@l0",
        new_cid,
        old_cid=old_cid,
        slot=f"l0_shift9 {fake_token}",
        parent_cid=f"parent {fake_token}",
        ops_dir=ops_dir,
    )

    assert fake_token not in rebound["slot"]
    assert fake_token not in rebound["parent_cid"]
    assert rebound["migrated_count"] == 1

    stored = load_directory(ops_dir=ops_dir)["entries"]["@l0"]
    assert fake_token not in stored["slot"]
    assert fake_token not in stored["parent_cid"]

    journal = get_rotation_journal(ops_dir=ops_dir, role_key="@l0")
    assert len(journal) == 1
    assert fake_token not in journal[0]["slot"]
    assert fake_token not in journal[0]["parent_cid"]

    migrated = list_inbox([new_cid], ops_dir=ops_dir)
    assert len(migrated) == 1
    assert migrated[0]["idempotency_key"] == "idem-migrate-1"
    assert migrated[0]["recipient_key"] == new_cid
    assert migrated[0]["logical_key"] == "@l0"
    assert migrated[0]["envelope"]["message"] == "pending handoff"


def test_rebind_logical_role_new_entry_sets_slot_and_parent(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    rebound = rebind_logical_role(
        "@lane:fresh",
        "cid-fresh-2",
        old_cid="cid-fresh-1",
        slot="fresh_slot",
        parent_cid="parent-fresh",
        ops_dir=ops_dir,
    )
    assert rebound["slot"] == "fresh_slot"
    assert rebound["parent_cid"] == "parent-fresh"
    assert rebound["previous_cids"] == ["cid-fresh-1"]


def test_cli_directory_rebind_persists_slot_and_parent_cid(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    p_reg = _run_bus(
        "directory",
        "register",
        "--role-key",
        "@l0",
        "--cid",
        "cid-s6",
        "--slot",
        "l0_shift6_gen2",
        "--parent-cid",
        "parent-s6",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert p_reg.returncode == 0, p_reg.stderr

    p_reb = _run_bus(
        "directory",
        "rebind",
        "--role-key",
        "@l0",
        "--old-cid",
        "cid-s6",
        "--new-cid",
        "cid-s9",
        "--slot",
        "l0_shift9_gen2",
        "--parent-cid",
        "parent-s9",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert p_reb.returncode == 0, p_reb.stderr
    payload = json.loads(p_reb.stdout)
    assert payload["ok"] is True
    assert payload["result"]["conversation_id"] == "cid-s9"
    assert payload["result"]["slot"] == "l0_shift9_gen2"
    assert payload["result"]["parent_cid"] == "parent-s9"

    stored = load_directory(ops_dir=ops_dir)["entries"]["@l0"]
    assert stored["slot"] == "l0_shift9_gen2"
    assert stored["parent_cid"] == "parent-s9"

    # Rebinding again without --slot / --parent-cid must preserve the existing values.
    p_keep = _run_bus(
        "directory",
        "rebind",
        "--role-key",
        "@l0",
        "--old-cid",
        "cid-s9",
        "--new-cid",
        "cid-s10",
        "--ops-dir",
        str(ops_dir),
        "--json",
    )
    assert p_keep.returncode == 0, p_keep.stderr
    keep_payload = json.loads(p_keep.stdout)
    assert keep_payload["result"]["slot"] == "l0_shift9_gen2"
    assert keep_payload["result"]["parent_cid"] == "parent-s9"

    journal = get_rotation_journal(ops_dir=ops_dir, role_key="@l0")
    assert len(journal) == 2
    assert journal[0]["slot"] == "l0_shift9_gen2"
    assert journal[0]["parent_cid"] == "parent-s9"
    assert journal[1]["slot"] == "l0_shift9_gen2"
    assert journal[1]["parent_cid"] == "parent-s9"


def test_rebind_logical_role_migrates_uniquely_owned_previous_slot_queue(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    # Unique previous slot handoff migrates across slot rename.
    spool_to_inbox(
        "@lane:s6",
        {
            "to": "@lane:s6",
            "idempotency_key": "idem-slot-s6",
            "kind": "PR_READY",
            "message": "lane handoff s6",
        },
        ops_dir=ops_dir,
    )
    register_entry("@l0", "cid-a", slot="s6", ops_dir=ops_dir)
    rebound = rebind_logical_role("@l0", "cid-b", old_cid="cid-a", slot="s9", ops_dir=ops_dir)
    assert rebound["migrated_count"] == 1
    assert [m["idempotency_key"] for m in list_inbox(["cid-b"], ops_dir=ops_dir)] == ["idem-slot-s6"]
    assert list_inbox(["@lane:s6"], ops_dir=ops_dir) == []

    # Case-only slot rename also migrates the prior-case lane queue.
    spool_to_inbox(
        "@lane:s9",
        {
            "to": "@lane:s9",
            "idempotency_key": "idem-slot-case",
            "kind": "PR_READY",
            "message": "case handoff",
        },
        ops_dir=ops_dir,
    )
    rebind_case = rebind_logical_role("@l0", "cid-c", old_cid="cid-b", slot="S9", ops_dir=ops_dir)
    assert rebind_case["migrated_count"] == 2
    migrated_idems = {m["idempotency_key"] for m in list_inbox(["cid-c"], ops_dir=ops_dir)}
    assert {"idem-slot-s6", "idem-slot-case"} <= migrated_idems

    # Shared slot queue owned by another entry must NOT be consumed.
    register_entry("@lane:one", "cid-one", slot="shared_s", ops_dir=ops_dir)
    register_entry("@lane:two", "cid-two", slot="shared_s", ops_dir=ops_dir)
    spool_to_inbox(
        "@lane:shared_s",
        {
            "to": "@lane:shared_s",
            "idempotency_key": "idem-shared",
            "kind": "PR_READY",
            "message": "shared queue",
        },
        ops_dir=ops_dir,
    )
    rebind_shared = rebind_logical_role(
        "@lane:one",
        "cid-one-new",
        old_cid="cid-one",
        slot="private_s",
        ops_dir=ops_dir,
    )
    assert rebind_shared["migrated_count"] == 0
    assert [m["idempotency_key"] for m in list_inbox(["@lane:shared_s"], ops_dir=ops_dir)] == [
        "idem-shared"
    ]


def test_rebind_rotation_journal_survives_unicode_line_separator(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    register_entry("@l0", "cid-u0", slot="init", ops_dir=ops_dir)
    rebind_logical_role("@l0", "cid-u1", old_cid="cid-u0", slot="shift\u20289", ops_dir=ops_dir)
    rebind_logical_role("@l0", "cid-u2", old_cid="cid-u1", slot="safe", ops_dir=ops_dir)

    journal = get_rotation_journal(ops_dir=ops_dir, role_key="@l0")
    assert len(journal) == 2
    assert [r["rotation_seq"] for r in journal] == [1, 2]
    assert journal[0]["slot"] == "shift\u20289"
    assert journal[1]["slot"] == "safe"


def test_rebind_slot_migration_safety_edge_cases(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"

    # 1. Direct logical-key ownership (`@lane:direct` registered without `slot`) must not be stolen.
    register_entry("@lane:direct", "cid-direct-owner", ops_dir=ops_dir)
    register_entry("@l0", "cid-l0-a", slot="direct", ops_dir=ops_dir)
    spool_to_inbox(
        "@lane:direct",
        {"to": "@lane:direct", "idempotency_key": "idem-direct", "kind": "PR_READY", "message": "keep"},
        ops_dir=ops_dir,
    )
    reb_direct = rebind_logical_role("@l0", "cid-l0-b", old_cid="cid-l0-a", slot="new_slot", ops_dir=ops_dir)
    assert reb_direct["migrated_count"] == 0
    assert [m["idempotency_key"] for m in list_inbox(["@lane:direct"], ops_dir=ops_dir)] == ["idem-direct"]

    # 2. Prefixed slot (`@lane:s6`) must NOT consume `@lane:s6` owned by plain slot `s6`.
    register_entry("@worker", "cid-worker", slot="pref", ops_dir=ops_dir)
    register_entry("@mgr", "cid-mgr-a", slot="@lane:pref", ops_dir=ops_dir)
    spool_to_inbox(
        "@lane:pref",
        {"to": "@lane:pref", "idempotency_key": "idem-worker-pref", "kind": "PR_READY", "message": "worker"},
        ops_dir=ops_dir,
    )
    reb_pref = rebind_logical_role("@mgr", "cid-mgr-b", old_cid="cid-mgr-a", slot="mgr_next", ops_dir=ops_dir)
    assert reb_pref["migrated_count"] == 0
    assert [m["idempotency_key"] for m in list_inbox(["@lane:pref"], ops_dir=ops_dir)] == ["idem-worker-pref"]

    # 3. Filename collision: destination CID `lane_coll` maps to same file as `@lane:coll`.
    #    Rebind must never unlink the destination inbox file.
    register_entry("@coll", "cid-coll-old", slot="coll", ops_dir=ops_dir)
    spool_to_inbox(
        "@lane:coll",
        {"to": "@lane:coll", "idempotency_key": "idem-coll", "kind": "PR_READY", "message": "survive"},
        ops_dir=ops_dir,
    )
    rebind_logical_role("@coll", "lane_coll", old_cid="cid-coll-old", slot="coll_new", ops_dir=ops_dir)
    assert [m["idempotency_key"] for m in list_inbox(["lane_coll"], ops_dir=ops_dir)] == ["idem-coll"]

    # 4. Failed migration retry recovers pending slot migration once destination becomes writable.
    import builtins
    import pytest

    register_entry("@retry", "cid-retry-a", slot="r_old", ops_dir=ops_dir)
    spool_to_inbox(
        "@lane:r_old",
        {"to": "@lane:r_old", "idempotency_key": "idem-retry", "kind": "PR_READY", "message": "retry me"},
        ops_dir=ops_dir,
    )
    real_open = builtins.open

    def _fail_dst_open(file, *args, **kwargs):
        if "cid-retry-b" in str(file) and args and "a" in str(args[0]):
            raise OSError("simulated disk error")
        return real_open(file, *args, **kwargs)

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(builtins, "open", _fail_dst_open)
        with pytest.raises(OSError, match="simulated disk error"):
            rebind_logical_role("@retry", "cid-retry-b", old_cid="cid-retry-a", slot="r_new", ops_dir=ops_dir)
    finally:
        monkeypatch.undo()

    reb_retry = rebind_logical_role("@retry", "cid-retry-b", old_cid="cid-retry-a", slot="r_new", ops_dir=ops_dir)
    assert reb_retry["migrated_count"] == 1
    assert [m["idempotency_key"] for m in list_inbox(["cid-retry-b"], ops_dir=ops_dir)] == ["idem-retry"]
    assert "pending_migration_slots" not in load_directory(ops_dir=ops_dir)["entries"]["@retry"]
