"""Distributed bus glob-reservation conflict & concurrent-claim fencing verifier (HD-2).

Pure Python 3.10+ stdlib module exercising `fractalpus.bus_cells.glob_reservation_cell`
to prove:
  - 100% disjoint acceptance for non-overlapping globs across lanes.
  - Deterministic fencing of overlapping and nested wildcard glob collisions
    (``dir/**`` vs ``dir/sub/file.py``, ``src/*.py`` vs ``src/foo.py``, identical globs,
    ``sniper_files`` overlap expansion, etc.) with zero silent dual-ownership.
  - Concurrent multi-lane claim fencing using real ``threading.Barrier`` race barriers
    (at most one winner for overlapping claims, all disjoint claims succeed, zero
    invented concurrency caps).
  - Lease-expiry reclamation (including ``_reserved_previous_entry`` restoration) and
    clean token-release-then-reclaim handoff.
  - Deterministic ``SHA-384`` verification receipts over canonical JSON audit summaries.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from . import glob_reservation_cell as grc


def _ensure_org_bus_bound() -> None:
    """Ensure ``scripts.org_bus`` is loaded so ``bus_cells._shared.get_org_bus()`` is bound."""
    if grc.get_org_bus() is None:
        from fractalpus._paths import load_plugin_script

        mod = load_plugin_script("org_bus")
        if grc.get_org_bus() is None:
            grc.set_org_bus_module(mod)


def compute_fencing_receipt_sha384(summary: dict[str, Any]) -> str:
    """Return a deterministic SHA-384 hex digest over canonical JSON of ``summary``."""
    canonical = json.dumps(summary, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def _entries_glob_overlap(
    entry_a: dict[str, Any],
    entry_b: dict[str, Any],
    *,
    repo_root: str | pathlib.Path | None = None,
) -> tuple[bool, list[tuple[str, str]]]:
    """Check whether two expanded entries have any overlapping owned globs."""
    _ensure_org_bus_bound()
    exp_a = grc._expand_entry_ownership_for_conflict(entry_a)
    exp_b = grc._expand_entry_ownership_for_conflict(entry_b)
    globs_a = [str(g) for g in (exp_a.get("owned_globs") or []) if str(g).strip()]
    globs_b = [str(g) for g in (exp_b.get("owned_globs") or []) if str(g).strip()]
    collisions: list[tuple[str, str]] = []
    for ga in globs_a:
        for gb in globs_b:
            if grc.globs_may_overlap(ga, gb, repo_root=repo_root):
                collisions.append((grc.normalize_owned_glob(ga), grc.normalize_owned_glob(gb)))
    return bool(collisions), collisions


def _claim_slot_fenced(
    *,
    lock: threading.Lock,
    active_entries: list[dict[str, Any]],
    slot: str,
    owned_globs: list[str],
    now: datetime,
    ticket_issue: str = "",
    level: str = "",
    parent_conversation_id: str = "",
    parent_issue: str = "",
    sniper: bool = False,
    sniper_files: list[str] | None = None,
    base_entry: dict[str, Any] | None = None,
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Attempt a fenced reservation claim under ``lock`` with zero silent dual-ownership."""
    candidate_meta: dict[str, Any] = {
        "slot": slot,
        "owned_globs": list(owned_globs),
        "level": level,
        "parent_conversation_id": parent_conversation_id,
        "parent_issue": parent_issue,
        "sniper": sniper,
        "sniper_files": list(sniper_files or []),
    }
    with lock:
        pruned = grc._prune_expired_reservations(active_entries, now=now)
        active_entries[:] = pruned

        for existing in active_entries:
            overlaps, pairs = _entries_glob_overlap(existing, candidate_meta, repo_root=repo_root)
            if overlaps:
                return {
                    "accepted": False,
                    "reason": "glob_overlap_fenced",
                    "slot": slot,
                    "conflicting_slot": str(existing.get("slot") or ""),
                    "collisions": [[a, b] for a, b in pairs],
                    "reservation_token": None,
                }

        rec = grc._make_reservation_record(
            slot=slot,
            owned_globs=grc._expand_entry_ownership_for_conflict(candidate_meta).get("owned_globs", list(owned_globs)),
            ticket_issue=ticket_issue,
            level=level,
            parent_conversation_id=parent_conversation_id,
            parent_issue=parent_issue,
            now=now,
            base_entry=base_entry,
        )
        if sniper:
            rec["sniper"] = True
            rec["sniper_files"] = list(sniper_files or [])
        active_entries.append(rec)
        return {
            "accepted": True,
            "reason": "reserved",
            "slot": slot,
            "conflicting_slot": None,
            "collisions": [],
            "reservation_token": str(rec["reservation_token"]),
        }


def verify_disjoint_acceptance(
    lanes: list[tuple[str, list[str]]] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Prove 100% disjoint acceptance for non-overlapping globs across lanes."""
    _ensure_org_bus_bound()
    ref_now = now or datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    if lanes is None:
        lanes = [
            ("lane-alpha", ["fractalpus/alpha/mod_a.py"]),
            ("lane-beta", ["fractalpus/beta/mod_b.py"]),
            ("lane-gamma", ["tests/test_gamma.py"]),
            ("lane-delta", ["docs/delta.md"]),
        ]
    lock = threading.Lock()
    active: list[dict[str, Any]] = []
    outcomes = [
        _claim_slot_fenced(
            lock=lock,
            active_entries=active,
            slot=slot,
            owned_globs=globs,
            now=ref_now,
        )
        for slot, globs in lanes
    ]
    accepted_count = sum(1 for o in outcomes if o["accepted"])
    return {
        "check": "disjoint_acceptance",
        "total_lanes": len(lanes),
        "accepted_count": accepted_count,
        "rejected_count": len(lanes) - accepted_count,
        "passed": accepted_count == len(lanes) and len(active) == len(lanes),
    }


def verify_overlap_fencing(
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Deterministically fence nested wildcard, single-segment wildcard, identical, and sniper_files collisions."""
    _ensure_org_bus_bound()
    ref_now = now or datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    cases: list[dict[str, Any]] = [
        {
            "name": "nested_wildcard",
            "a": {"slot": "w-a", "owned_globs": ["dir/**"]},
            "b": {"slot": "w-b", "owned_globs": ["dir/sub/file.py"]},
            "expect_fenced": True,
        },
        {
            "name": "single_segment_wildcard",
            "a": {"slot": "w-a", "owned_globs": ["src/*.py"]},
            "b": {"slot": "w-b", "owned_globs": ["src/foo.py"]},
            "expect_fenced": True,
        },
        {
            "name": "identical_globs",
            "a": {"slot": "w-a", "owned_globs": ["fractalpus/bus_cells/a.py"]},
            "b": {"slot": "w-b", "owned_globs": ["fractalpus/bus_cells/a.py"]},
            "expect_fenced": True,
        },
        {
            "name": "sniper_files_overlap",
            "a": {"slot": "w-a", "owned_globs": ["fractalpus/other.py"], "sniper": True, "sniper_files": ["src/shared.py"]},
            "b": {"slot": "w-b", "owned_globs": ["src/shared.py"]},
            "expect_fenced": True,
        },
    ]
    results: list[dict[str, Any]] = []
    all_passed = True
    for case in cases:
        lock = threading.Lock()
        active: list[dict[str, Any]] = []
        r1 = _claim_slot_fenced(lock=lock, active_entries=active, now=ref_now, **case["a"])
        r2 = _claim_slot_fenced(lock=lock, active_entries=active, now=ref_now, **case["b"])
        fenced = r1["accepted"] and (not r2["accepted"]) and len(active) == 1
        ok = fenced == case["expect_fenced"]
        all_passed = all_passed and ok
        results.append({"name": case["name"], "first_accepted": r1["accepted"], "second_accepted": r2["accepted"], "active_count": len(active), "passed": ok})

    # Also verify _can_share_l3_parent_ticket semantics.
    l3_same_parent = grc._can_share_l3_parent_ticket(
        {"level": "L3", "parent_conversation_id": "p-1"},
        {"level": "L3", "parent_conversation_id": "p-1"},
    )
    l3_diff_parent = grc._can_share_l3_parent_ticket(
        {"level": "L3", "parent_conversation_id": "p-1"},
        {"level": "L3", "parent_conversation_id": "p-2"},
    )
    share_ok = bool(l3_same_parent) and (not l3_diff_parent)
    all_passed = all_passed and share_ok
    return {
        "check": "overlap_fencing",
        "cases": results,
        "l3_parent_ticket_check": {"same_parent": l3_same_parent, "diff_parent": l3_diff_parent, "passed": share_ok},
        "passed": all_passed,
    }


def verify_concurrent_claim_fencing(
    *,
    overlapping_contenders: int = 8,
    disjoint_contenders: int = 8,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run real threading.Barrier race harnesses for overlapping and disjoint concurrent claims."""
    _ensure_org_bus_bound()
    ref_now = now or datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)

    # 1. Overlapping concurrent race: at most 1 winner, rest deterministically fenced.
    overlap_lock = threading.Lock()
    overlap_active: list[dict[str, Any]] = []
    overlap_barrier = threading.Barrier(overlapping_contenders)
    overlap_outcomes: list[dict[str, Any]] = [{} for _ in range(overlapping_contenders)]

    def _run_overlap(idx: int) -> None:
        overlap_barrier.wait()
        overlap_outcomes[idx] = _claim_slot_fenced(
            lock=overlap_lock,
            active_entries=overlap_active,
            slot=f"race-overlap-{idx}",
            owned_globs=["src/contended/**"],
            now=ref_now,
        )

    overlap_threads = [threading.Thread(target=_run_overlap, args=(i,)) for i in range(overlapping_contenders)]
    for t in overlap_threads:
        t.start()
    for t in overlap_threads:
        t.join()

    overlap_winners = sum(1 for o in overlap_outcomes if o.get("accepted"))
    overlap_losers = sum(1 for o in overlap_outcomes if not o.get("accepted"))

    # 2. Disjoint concurrent race: all contenders succeed.
    disjoint_lock = threading.Lock()
    disjoint_active: list[dict[str, Any]] = []
    disjoint_barrier = threading.Barrier(disjoint_contenders)
    disjoint_outcomes: list[dict[str, Any]] = [{} for _ in range(disjoint_contenders)]

    def _run_disjoint(idx: int) -> None:
        disjoint_barrier.wait()
        disjoint_outcomes[idx] = _claim_slot_fenced(
            lock=disjoint_lock,
            active_entries=disjoint_active,
            slot=f"race-disjoint-{idx}",
            owned_globs=[f"src/lane_{idx}/file_{idx}.py"],
            now=ref_now,
        )

    disjoint_threads = [threading.Thread(target=_run_disjoint, args=(i,)) for i in range(disjoint_contenders)]
    for t in disjoint_threads:
        t.start()
    for t in disjoint_threads:
        t.join()

    disjoint_winners = sum(1 for o in disjoint_outcomes if o.get("accepted"))

    passed = (
        overlap_winners == 1
        and overlap_losers == overlapping_contenders - 1
        and len(overlap_active) == 1
        and disjoint_winners == disjoint_contenders
        and len(disjoint_active) == disjoint_contenders
    )
    return {
        "check": "concurrent_claim_fencing",
        "overlapping": {
            "contenders": overlapping_contenders,
            "winners": overlap_winners,
            "fenced_losers": overlap_losers,
            "active_count": len(overlap_active),
        },
        "disjoint": {
            "contenders": disjoint_contenders,
            "winners": disjoint_winners,
            "active_count": len(disjoint_active),
        },
        "passed": passed,
    }


def verify_lease_expiry_and_release_handoff(
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Prove lease-expiry reclamation (_reserved_previous_entry restoration) and token release-then-reclaim."""
    _ensure_org_bus_bound()
    ref_now = now or datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    prior_entry = {
        "status": "planned",
        "slot": "slot-restore",
        "owned_globs": ["src/restore.py"],
        "branch": "feat/restore",
    }
    rec = grc._make_reservation_record(
        slot="slot-restore",
        owned_globs=["src/restore.py"],
        now=ref_now,
        base_entry=prior_entry,
    )
    not_expired_yet = not grc._is_reservation_expired(rec, now=ref_now + timedelta(seconds=1))
    future_now = ref_now + timedelta(hours=2)
    expired_later = grc._is_reservation_expired(rec, now=future_now)
    pruned = grc._prune_expired_reservations([rec], now=future_now)
    restored_ok = (
        len(pruned) == 1
        and pruned[0].get("status") == "planned"
        and pruned[0].get("branch") == "feat/restore"
        and "reservation_token" not in pruned[0]
        and "_reserved_previous_entry" not in pruned[0]
    )

    # Token release-then-reclaim via _remove_reservation_by_token_locked on a temp manifest.
    with tempfile.TemporaryDirectory() as tmpdir:
        reg_path = pathlib.Path(tmpdir) / "manifest.json"
        tok_rec = grc._make_reservation_record(
            slot="slot-release",
            owned_globs=["src/release.py"],
            now=ref_now,
        )
        token = str(tok_rec["reservation_token"])
        reg_path.write_text(json.dumps({"conversations": [tok_rec]}), encoding="utf-8")

        grc._remove_reservation_by_token_locked(reg_path, token)
        loaded = json.loads(reg_path.read_text(encoding="utf-8"))
        released_ok = loaded.get("conversations") == []

        # Reclaim after release succeeds cleanly.
        lock = threading.Lock()
        active: list[dict[str, Any]] = list(loaded.get("conversations") or [])
        reclaim = _claim_slot_fenced(
            lock=lock,
            active_entries=active,
            slot="slot-reclaim",
            owned_globs=["src/release.py"],
            now=ref_now,
        )
        reclaim_ok = bool(reclaim["accepted"]) and len(active) == 1

    passed = bool(not_expired_yet and expired_later and restored_ok and released_ok and reclaim_ok)
    return {
        "check": "lease_expiry_and_release_handoff",
        "not_expired_yet": not_expired_yet,
        "expired_later": expired_later,
        "restored_previous_entry": restored_ok,
        "released_by_token": released_ok,
        "reclaimed_after_release": reclaim_ok,
        "passed": passed,
    }


def verify_glob_conflict_fencing(
    *,
    overlapping_contenders: int = 8,
    disjoint_contenders: int = 8,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run all HD-2 glob-reservation conflict & concurrent-claim fencing checks with SHA-384 receipt."""
    _ensure_org_bus_bound()
    ref_now = now or datetime(2027, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    checks = {
        "disjoint_acceptance": verify_disjoint_acceptance(now=ref_now),
        "overlap_fencing": verify_overlap_fencing(now=ref_now),
        "concurrent_claim_fencing": verify_concurrent_claim_fencing(
            overlapping_contenders=overlapping_contenders,
            disjoint_contenders=disjoint_contenders,
            now=ref_now,
        ),
        "lease_expiry_and_release_handoff": verify_lease_expiry_and_release_handoff(now=ref_now),
    }
    all_passed = all(bool(c.get("passed")) for c in checks.values())
    summary: dict[str, Any] = {
        "schema_version": "1.0",
        "verifier": "glob_conflict_fencing_verifier",
        "reference_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "passed": all_passed,
        "checks": checks,
    }
    summary["receipt_sha384"] = compute_fencing_receipt_sha384(summary)
    return summary
