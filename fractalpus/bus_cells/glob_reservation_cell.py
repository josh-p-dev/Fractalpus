"""Glob normalization, overlap heuristic, and reservation lease cell extracted verbatim from scripts/org_bus.py."""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import json
import os
import pathlib
import re
from typing import Any
import uuid

from ._shared import get_org_bus

_RESERVATION_ONLY_KEYS: frozenset[str] = frozenset({
    "reservation_token",
    "reserve_utc",
    "reserve_expires_utc",
    "_reserved_previous_entry",
})


def _emit_cell_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus_cells.glob_reservation_cell"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus_cells:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def normalize_owned_glob(pattern: str) -> str:
    """Delegate canonical glob normalization to `gh_board.normalize_owned_glob`."""
    ob = get_org_bus()
    return ob.gh_board.normalize_owned_glob(pattern)


def check_diff_scope(
    changed_paths: list[str] | tuple[str, ...],
    owned_globs: list[str] | tuple[str, ...],
    forbidden_globs: list[str] | tuple[str, ...] | None = None,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Verify changed paths stay within owned_globs via Pure-Blood S0 bridge (with fallback)."""
    from .native_diff_scope_bridge import check_scope as _bridge_check_scope

    return _bridge_check_scope(
        changed_paths,
        owned_globs,
        forbidden_globs,
        prefer_native=prefer_native,
    )


def globs_may_overlap(
    pat_a: str,
    pat_b: str,
    *,
    repo_root: str | pathlib.Path | None = None,
) -> bool:
    """Return True if two owned glob patterns may overlap.

    Delegates normalization and the conservative baseline check to `gh_board`.
    When `repo_root` is provided and both patterns match at least one existing
    file on disk, returns the exact case-insensitive intersection check. If
    either matches zero files (e.g. new files not yet created) or `repo_root`
    is omitted, applies an anchor-token heuristic for single-segment wildcard
    patterns in the same literal parent directory (no `**`):
      - Strips a shared literal extension (e.g. `.py`) and shared literal
        prefix (before the first wildcard, e.g. `test_`).
      - Requires both sides to retain at least one non-empty literal anchor
        token after splitting on `*` and `?` (catch-alls like `*.py` or `*`,
        and empty remainders like `test_guard*` vs `test_guard_v2*`, remain
        conservatively overlapping).
      - Treats the patterns as disjoint only when no anchor pair matches
        exactly, contains the other as a substring (`*guard*` vs `*guard_v2*`
        still overlaps), or shares a `[_.-]`-delimited token of length >= 2.
    """
    ob = get_org_bus()
    norm_a = ob.normalize_owned_glob(pat_a).lower()
    norm_b = ob.normalize_owned_glob(pat_b).lower()
    if norm_a == norm_b:
        return True
    if not ob.gh_board.globs_may_overlap(pat_a, pat_b):
        return False

    if repo_root is not None:
        root = pathlib.Path(repo_root)
        try:
            files_a = {
                str(p.relative_to(root)).replace("\\", "/").lower()
                for p in root.glob(norm_a)
                if p.is_file()
            }
            files_b = {
                str(p.relative_to(root)).replace("\\", "/").lower()
                for p in root.glob(norm_b)
                if p.is_file()
            }
        except (OSError, ValueError):
            files_a, files_b = set(), set()
        if files_a and files_b:
            return bool(files_a & files_b)

    if "**" not in norm_a and "**" not in norm_b:
        parent_a, _, name_a = norm_a.rpartition("/")
        parent_b, _, name_b = norm_b.rpartition("/")
        if (
            parent_a == parent_b
            and not any(ch in parent_a for ch in ("*", "?", "["))
            and ("*" in name_a or "?" in name_a)
            and ("*" in name_b or "?" in name_b)
        ):
            _, dot_a, ext_a = name_a.rpartition(".")
            _, dot_b, ext_b = name_b.rpartition(".")
            if (
                dot_a
                and dot_b
                and ext_a == ext_b
                and not any(ch in ext_a for ch in ("*", "?", "["))
            ):
                stem_a = name_a[: -(len(ext_a) + 1)]
                stem_b = name_b[: -(len(ext_b) + 1)]
            else:
                stem_a, stem_b = name_a, name_b

            prefix_len = 0
            for ch_a, ch_b in zip(stem_a, stem_b):
                if ch_a != ch_b or ch_a in ("*", "?", "["):
                    break
                prefix_len += 1
            if prefix_len:
                stem_a = stem_a[prefix_len:]
                stem_b = stem_b[prefix_len:]

            anchors_a = [t for t in re.split(r"[*?]+", stem_a) if t]
            anchors_b = [t for t in re.split(r"[*?]+", stem_b) if t]
            if not anchors_a or not anchors_b:
                return True

            # A strictly prefix-anchored pattern (`foo*`) and a strictly suffix-anchored
            # pattern (`*bar`) can both match `foo_bar` in the same directory.
            wild_start_a, wild_end_a = stem_a[0] in ("*", "?"), stem_a[-1] in ("*", "?")
            wild_start_b, wild_end_b = stem_b[0] in ("*", "?"), stem_b[-1] in ("*", "?")
            if (
                (not wild_start_a and wild_end_a and wild_start_b and not wild_end_b)
                or (wild_start_a and not wild_end_a and not wild_start_b and wild_end_b)
            ):
                return True

            for ta in anchors_a:
                toks_a = {tok for tok in re.split(r"[_.\-]+", ta) if len(tok) >= 2}
                for tb in anchors_b:
                    if ta == tb or ta in tb or tb in ta:
                        return True
                    toks_b = {tok for tok in re.split(r"[_.\-]+", tb) if len(tok) >= 2}
                    if toks_a & toks_b:
                        return True
            return False

    return True


def resolve_polyglot_cache_env(worktree_root: str | pathlib.Path) -> dict[str, str]:
    """Return lock-safe shared cache env vars rooted under `<worktree_root>/.shared-caches`."""
    root = pathlib.Path(worktree_root).resolve()
    caches = root / ".shared-caches"
    return {
        "UV_CACHE_DIR": str(caches / "uv"),
        "PNPM_STORE_DIR": str(caches / "pnpm"),
        "GOMODCACHE": str(caches / "gomodcache"),
        "SCCACHE_DIR": str(caches / "sccache"),
    }


def _parse_reservation_utc(raw: Any) -> datetime | None:
    """Safely parse a UTC ISO timestamp (`%Y-%m-%dT%H:%M:%SZ` or `Z` -> `+00:00`)."""
    ob = get_org_bus()
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        dt = datetime.strptime(val, "%Y-%m-%dT%H:%M:%SZ")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    parsed = ob._parse_iso_utc(val)
    if parsed is None:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _is_reservation_expired(entry: dict[str, Any], now: datetime | None = None) -> bool:
    """Return True when `entry` is a `reserving` record past its TTL or missing valid timestamps."""
    ob = get_org_bus()
    if not isinstance(entry, dict):
        return False
    if str(entry.get("status") or "").strip().lower() != "reserving":
        return False
    ref_now = datetime.now(timezone.utc) if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    exp_dt = ob._parse_reservation_utc(entry.get("reserve_expires_utc"))
    if exp_dt is not None:
        return ref_now >= exp_dt
    res_dt = ob._parse_reservation_utc(entry.get("reserve_utc"))
    if res_dt is not None:
        return ref_now >= (res_dt + timedelta(seconds=ob.RESERVATION_TTL_SECONDS))
    return True


def _strip_reservation_metadata(rec: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of `rec` without internal reservation lease fields."""
    return {k: v for k, v in rec.items() if k not in _RESERVATION_ONLY_KEYS}


def _expand_entry_ownership_for_conflict(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy with `sniper_files` merged into `owned_globs` for conflict checks."""
    ob = get_org_bus()
    out = dict(entry)
    raw_globs = [str(g) for g in (out.get("owned_globs") or []) if str(g).strip()]
    if out.get("sniper"):
        sfiles = [str(f) for f in (out.get("sniper_files") or []) if str(f).strip()]
        merged: list[str] = []
        seen: set[str] = set()
        for g in raw_globs + sfiles:
            ng = ob.normalize_owned_glob(g)
            key = ng.lower()
            if key not in seen:
                seen.add(key)
                merged.append(ng)
        if merged:
            out["owned_globs"] = merged
    return out


def _prune_expired_reservations(
    entries: list[dict[str, Any]],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Drop expired `reserving` entries (or restore `_reserved_previous_entry` when present)."""
    ob = get_org_bus()
    ref_now = datetime.now(timezone.utc) if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    kept: list[dict[str, Any]] = []
    pruned_count = 0
    for e in entries:
        if not isinstance(e, dict):
            continue
        if ob._is_reservation_expired(e, now=ref_now):
            pruned_count += 1
            prev = e.get("_reserved_previous_entry")
            if isinstance(prev, dict):
                kept.append(ob._strip_reservation_metadata(copy.deepcopy(prev)))
            continue
        kept.append(e)
    if pruned_count > 0:
        _emit_cell_decision_effect(
            action="prune_expired_reservations",
            effective=True,
            consumer_id="org_bus.disjoint_ownership_consumer",
            activation_mechanism="scripts/org_bus.py:_prune_expired_reservations",
            before=f"stale_entries:{len(entries)}",
            after=f"pruned:{pruned_count}",
            receipt_id=f"prune:{pruned_count}",
        )
    return kept


def _make_reservation_record(
    *,
    slot: str,
    owned_globs: list[str],
    ticket_issue: str = "",
    level: str = "",
    parent_conversation_id: str = "",
    parent_issue: str = "",
    output_dir: str = "",
    done_sentinel: str = "",
    now: datetime | None = None,
    base_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a pending `reserving` manifest record with a TTL and unique reservation token.

    When `base_entry` is provided (planned or `--force-relaunch` entry), preserves its
    non-reservation fields (`branch`, `worktree_path`, `brief_path`, etc.) on the active
    reservation record and snapshots it under `_reserved_previous_entry` for restoration
    on RPC failure or lease expiry.
    """
    ob = get_org_bus()
    ref_now = datetime.now(timezone.utc) if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    exp_dt = ref_now + timedelta(seconds=ob.RESERVATION_TTL_SECONDS)
    if isinstance(base_entry, dict):
        snapshot = ob._strip_reservation_metadata(copy.deepcopy(base_entry))
        rec = copy.deepcopy(snapshot)
        rec["_reserved_previous_entry"] = snapshot
    else:
        rec = {}
    rec.update({
        "status": "reserving",
        "slot": slot,
        "owned_globs": list(owned_globs),
        "ticket_issue": str(ticket_issue or "").strip(),
        "reserve_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reserve_expires_utc": exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reservation_token": uuid.uuid4().hex,
    })
    for k, v in (
        ("level", level),
        ("parent_conversation_id", parent_conversation_id),
        ("parent_issue", parent_issue),
        ("output_dir", output_dir),
        ("done_sentinel", done_sentinel),
    ):
        sv = str(v or "").strip()
        if sv:
            rec[k] = sv
    _emit_cell_decision_effect(
        action="make_reservation_record",
        effective=True,
        consumer_id="org_bus.disjoint_ownership_consumer",
        activation_mechanism="scripts/org_bus.py:_make_reservation_record",
        before="unreserved_slot",
        after=f"reserving:{slot}",
        receipt_id=str(rec["reservation_token"]),
    )
    return rec


def _remove_reservation_by_token_locked(reg_path: pathlib.Path, reservation_token: str) -> None:
    """Release ONLY the pending `reserving` entry matching `reservation_token` under manifest lock.

    If the reservation carries `_reserved_previous_entry`, restore that original entry in-place
    instead of deleting the slot.
    """
    ob = get_org_bus()
    tok = str(reservation_token or "").strip()
    if not tok:
        return
    with ob._manifest_file_lock(reg_path):
        if not reg_path.is_file():
            return
        loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            return
        convs = ob._safe_list(loaded.get("conversations"))
        filtered: list[Any] = []
        changed = False
        for c in convs:
            if (
                isinstance(c, dict)
                and str(c.get("status") or "").strip().lower() == "reserving"
                and str(c.get("reservation_token") or "").strip() == tok
            ):
                changed = True
                prev = c.get("_reserved_previous_entry")
                if isinstance(prev, dict):
                    filtered.append(ob._strip_reservation_metadata(copy.deepcopy(prev)))
                continue
            filtered.append(c)
        if changed:
            loaded["conversations"] = filtered
            ob._atomic_write_json(reg_path, loaded)
            _emit_cell_decision_effect(
                action="remove_reservation_by_token_locked",
                effective=True,
                consumer_id="org_bus.disjoint_ownership_consumer",
                activation_mechanism="scripts/org_bus.py:_remove_reservation_by_token_locked",
                before=f"reserving:{tok}",
                after="released",
                receipt_id=tok,
            )


def _entry_has_settled_done(entry: dict[str, Any]) -> bool:
    """Return True when an entry's DONE.json exists on disk with a valid terminal status matching its identity."""
    ob = get_org_bus()
    if not isinstance(entry, dict):
        return False
    raw_done = str(entry.get("done_sentinel") or "").strip()
    if raw_done:
        done_path: pathlib.Path | None = pathlib.Path(raw_done)
    else:
        raw_out = str(entry.get("output_dir") or "").strip()
        done_path = (pathlib.Path(raw_out) / "DONE.json") if raw_out else None
    if done_path is None or not done_path.is_file():
        return False
    done_data = ob._read_json_dict_quiet(done_path)
    if not done_data:
        return False
    status = str(done_data.get("status") or "").strip().lower()
    if status not in ob.VALID_DONE_STATUSES:
        return False
    entry_cid = str(entry.get("conversation_id") or "").strip()
    if entry_cid:
        return str(done_data.get("conversation_id") or "").strip() == entry_cid
    entry_slot = str(entry.get("slot") or "").strip()
    if entry_slot:
        return str(done_data.get("slot") or "").strip() == entry_slot
    return True


def _can_share_l3_parent_ticket(
    existing_entry: dict[str, Any],
    candidate_entry: dict[str, Any],
) -> bool:
    """Return True only when two explicit L3 entries may share a parent ticket in the same registry."""
    if not isinstance(existing_entry, dict) or not isinstance(candidate_entry, dict):
        return False
    ex_lvl = str(existing_entry.get("level") or existing_entry.get("pcp_level") or "").strip().lower()
    ca_lvl = str(candidate_entry.get("level") or candidate_entry.get("pcp_level") or "").strip().lower()
    if ex_lvl != "l3" or ca_lvl != "l3":
        return False
    ex_pcid = str(existing_entry.get("parent_conversation_id") or existing_entry.get("parent_cid") or "").strip()
    ca_pcid = str(candidate_entry.get("parent_conversation_id") or candidate_entry.get("parent_cid") or "").strip()
    if ex_pcid and ca_pcid:
        return ex_pcid == ca_pcid
    ex_pissue = str(existing_entry.get("parent_issue") or "").strip().lstrip("#").strip()
    ca_pissue = str(candidate_entry.get("parent_issue") or "").strip().lstrip("#").strip()
    if ex_pissue and ca_pissue:
        return ex_pissue == ca_pissue
    return True


def verify_glob_conflict_fencing(
    *,
    overlapping_contenders: int = 8,
    disjoint_contenders: int = 8,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Delegate distributed glob-reservation conflict fencing verification (HD-2)."""
    from .glob_conflict_fencing_verifier import (
        verify_glob_conflict_fencing as _verify_glob_conflict_fencing,
    )

    return _verify_glob_conflict_fencing(
        overlapping_contenders=overlapping_contenders,
        disjoint_contenders=disjoint_contenders,
        now=now,
    )
