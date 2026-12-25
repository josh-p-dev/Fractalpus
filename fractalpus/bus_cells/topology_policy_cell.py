"""Reservation conflict validation and Brooks's Law topology policy cell extracted verbatim from scripts/org_bus.py."""
from __future__ import annotations

from datetime import datetime
import pathlib
from typing import Any

from ._shared import get_org_bus


def _validate_reservation_conflicts(
    existing_entries: list[dict[str, Any]],
    candidate_entries: list[dict[str, Any]],
    *,
    allow_overlap: bool = False,
    reject_same_slot: bool = True,
    now: datetime | None = None,
) -> None:
    """Validate slot, ticket_issue, and owned_globs conflicts against active + non-expired reserving entries."""
    ob = get_org_bus()
    active_existing: list[dict[str, Any]] = []
    for e in ob._prune_expired_reservations(existing_entries, now=now):
        status = str(e.get("status") or "").strip().lower()
        if status in ob.TERMINAL_SHIFT_STATUSES:
            continue
        if status != "reserving" and ob._entry_has_settled_done(e):
            continue
        if status != "reserving" and not e.get("conversation_id") and status not in ("launched", "running", "active"):
            continue
        active_existing.append(ob._expand_entry_ownership_for_conflict(e))

    seen_slots: dict[str, str] = {}
    seen_tickets: dict[str, list[dict[str, Any]]] = {}
    for e in active_existing:
        slot = str(e.get("slot") or "<unnamed>").strip()
        status = str(e.get("status") or "").strip().lower()
        seen_slots[slot] = status
        tk = str(e.get("ticket_issue") or "").strip().lstrip("#").strip()
        if tk:
            seen_tickets.setdefault(tk, []).append(e)

    cand_slots: set[str] = set()
    for c in candidate_entries:
        slot = str(c.get("slot") or "<unnamed>").strip()
        if slot in cand_slots:
            raise ValueError(f"Duplicate target slot {slot!r} in launch request.")
        cand_slots.add(slot)
        if slot in seen_slots:
            ex_status = seen_slots[slot]
            if ex_status == "reserving":
                raise ValueError(
                    f"Slot {slot!r} already has an active pending reservation."
                )
            if reject_same_slot:
                raise ValueError(
                    f"Slot {slot!r} is already active (status={ex_status or 'launched'!r})."
                )
        tk = str(c.get("ticket_issue") or "").strip().lstrip("#").strip()
        if tk:
            for holder_entry in seen_tickets.get(tk, []):
                h_slot = str(holder_entry.get("slot") or "<unnamed>").strip()
                if h_slot != slot and not ob._can_share_l3_parent_ticket(holder_entry, c):
                    raise ValueError(
                        f"Ticket issue #{tk} is already bound to active/reserving slot {h_slot!r} "
                        f"(cannot also bind slot {slot!r})."
                    )
            seen_tickets.setdefault(tk, []).append(c)

    ob.assert_no_owned_glob_overlaps(
        active_existing + list(candidate_entries),
        allow_overlap=allow_overlap,
    )


def find_owned_glob_overlaps(
    entries: list[dict[str, Any]],
    *,
    repo_root: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Compare all active entries declaring non-empty `owned_globs`. Returns conflicting pairs."""
    ob = get_org_bus()
    active: list[tuple[str, list[str]]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        status = str(e.get("status") or "").strip().lower()
        if status in ob.TERMINAL_SHIFT_STATUSES:
            continue
        e_exp = ob._expand_entry_ownership_for_conflict(e)
        raw_globs = e_exp.get("owned_globs")
        if not isinstance(raw_globs, list) or not raw_globs:
            continue
        norm_globs = [ob.normalize_owned_glob(str(g)) for g in raw_globs if str(g).strip()]
        if not norm_globs:
            continue
        active.append((str(e.get("slot") or "<unnamed>"), norm_globs))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(active)):
        slot_a, globs_a = active[i]
        for j in range(i + 1, len(active)):
            slot_b, globs_b = active[j]
            if slot_a == slot_b:
                continue
            for ga in globs_a:
                for gb in globs_b:
                    if ob.globs_may_overlap(ga, gb, repo_root=repo_root):
                        overlaps.append({
                            "slot_a": slot_a,
                            "slot_b": slot_b,
                            "glob_a": ga,
                            "glob_b": gb,
                        })
    return overlaps


def assert_no_owned_glob_overlaps(
    entries: list[dict[str, Any]],
    *,
    allow_overlap: bool = False,
    repo_root: str | pathlib.Path | None = None,
) -> None:
    """Raise ValueError naming conflicting slots and globs unless allow_overlap=True."""
    ob = get_org_bus()
    if allow_overlap:
        return
    overlaps = ob.find_owned_glob_overlaps(entries, repo_root=repo_root)
    if overlaps:
        details = "; ".join(
            f"{ov['slot_a']}:{ov['glob_a']} <-> {ov['slot_b']}:{ov['glob_b']}"
            for ov in overlaps
        )
        raise ValueError(
            f"Refusing to launch overlapping owned_globs ({details}). "
            "Partition disjoint files or pass `--allow-glob-overlap` explicitly."
        )


def _is_read_only_entry(entry: dict[str, Any]) -> bool:
    """Return True when a manifest slot or card is explicitly marked read-only."""
    return (
        entry.get("read_only") is True
        or str(entry.get("mode") or "").strip().lower() == "read_only"
    )


def evaluate_manifest_topology(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect redundant or unscoped overlapping slots in a launch manifest (Brooks's Law check).

    Checks active entries (excluding TERMINAL_SHIFT_STATUSES) for:
      1. Multiple active slots sharing the same (role, issue) without disjoint owned_globs.
      2. More than one active builder slot with empty owned_globs on the same epic or manifest.
      3. Multiple active slots sharing the same (role, epic) with no issue and non-disjoint owned_globs.
    """
    ob = get_org_bus()
    if not isinstance(manifest, dict):
        return []
    raw_entries = manifest.get("conversations")
    if not isinstance(raw_entries, list):
        return []

    def _pair_disjoint(globs_a: list[str], globs_b: list[str]) -> bool:
        if not globs_a or not globs_b:
            return False
        for ga in globs_a:
            for gb in globs_b:
                if ob.globs_may_overlap(ga, gb):
                    return False
        return True

    active_items: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in ob.TERMINAL_SHIFT_STATUSES:
            continue
        slot = str(entry.get("slot") or "<unnamed>").strip() or "<unnamed>"
        tags = list(entry.get("tags") or [])
        inferred_lvl, inferred_role = ob.pcp_engine.infer_level_and_role(
            slot=slot,
            tags=tags,
            title=str(entry.get("title") or ""),
        )
        role = ob.normalize_composable_role(str(entry.get("role") or inferred_role))
        epic = str(
            entry.get("epic_issue")
            or manifest.get("epic_issue")
            or entry.get("parent_issue")
            or manifest.get("parent_issue")
            or ""
        ).strip()
        issue = str(entry.get("ticket_issue") or "").strip()
        raw_globs = [str(g) for g in (entry.get("owned_globs") or []) if str(g).strip()]
        if entry.get("sniper") and entry.get("sniper_files"):
            raw_globs.extend(str(g) for g in entry["sniper_files"] if str(g).strip())
        norm_globs: list[str] = []
        for rg in raw_globs:
            try:
                norm_globs.append(ob.normalize_owned_glob(rg))
            except ValueError:
                continue
        active_items.append({
            "slot": slot,
            "level": str(entry.get("level") or inferred_lvl),
            "role": role,
            "epic": epic,
            "issue": issue,
            "owned_globs": list(dict.fromkeys(norm_globs)),
            "read_only": entry.get("read_only") is True,
            "mode": str(entry.get("mode") or "").strip(),
        })

    warnings: list[dict[str, Any]] = []

    by_role_issue: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in active_items:
        if item["issue"]:
            by_role_issue.setdefault((item["role"], item["issue"]), []).append(item)
    for (role, issue), grp in by_role_issue.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if a["slot"] == b["slot"]:
                    continue
                if not _pair_disjoint(a["owned_globs"], b["owned_globs"]):
                    warnings.append({
                        "code": "duplicate_role_issue",
                        "role": role,
                        "issue": issue,
                        "epic": a["epic"] or b["epic"],
                        "slots": [a["slot"], b["slot"]],
                        "message": (
                            f"Brooks's Law warning: multiple active {role!r} slots "
                            f"({a['slot']}, {b['slot']}) share issue #{issue} without disjoint owned_globs."
                        ),
                    })

    unscoped_builders_by_epic: dict[str, list[dict[str, Any]]] = {}
    for item in active_items:
        if item["role"] == "builder" and not item["owned_globs"]:
            epic_key = item["epic"] or "<manifest>"
            unscoped_builders_by_epic.setdefault(epic_key, []).append(item)
    flagged_unscoped_builder_epics: set[str] = set()
    for epic_key, grp in unscoped_builders_by_epic.items():
        if len(grp) > 1:
            flagged_unscoped_builder_epics.add(epic_key)
            slot_names = [x["slot"] for x in grp]
            scope_desc = f"epic #{epic_key}" if epic_key != "<manifest>" else "this manifest"
            warnings.append({
                "code": "unscoped_parallel_builders",
                "role": "builder",
                "epic": "" if epic_key == "<manifest>" else epic_key,
                "slots": slot_names,
                "message": (
                    f"Brooks's Law warning: {len(grp)} active builder slots "
                    f"({', '.join(slot_names)}) on {scope_desc} have empty owned_globs."
                ),
            })

    by_role_epic: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in active_items:
        if ob._is_read_only_entry(item):
            continue
        if item["epic"] and not item["issue"]:
            by_role_epic.setdefault((item["role"], item["epic"]), []).append(item)
    for (role, epic), grp in by_role_epic.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if a["slot"] == b["slot"]:
                    continue
                if (
                    role == "builder"
                    and epic in flagged_unscoped_builder_epics
                    and not a["owned_globs"]
                    and not b["owned_globs"]
                ):
                    continue
                if not _pair_disjoint(a["owned_globs"], b["owned_globs"]):
                    warnings.append({
                        "code": "duplicate_role_epic",
                        "role": role,
                        "issue": "",
                        "epic": epic,
                        "slots": [a["slot"], b["slot"]],
                        "message": (
                            f"Brooks's Law warning: multiple active {role!r} slots "
                            f"({a['slot']}, {b['slot']}) share epic #{epic} without disjoint owned_globs."
                        ),
                    })

    return warnings
