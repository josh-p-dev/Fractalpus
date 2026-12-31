"""Pathology detection and finding classification cell for RSI proposal generation.

Pure Python 3.10+ standard library, zero external dependencies.
Extracted verbatim from scripts/rsi_propose.py.
"""
from __future__ import annotations

import collections
import datetime as _dt
import math
from typing import Any

from ._common import (
    DETECTOR_CATEGORIES,
    MAST_CODES,
    _ANTI_SERIAL_CATEGORY,
    _ANTI_SERIAL_MAST_CODE,
    _HIGH_TURN_LIMIT,
    _PAPERWORK_SIGNATURES,
    _STEPS_REASON_RE,
    _STEP_LIMIT_L0,
    _STEP_LIMIT_L1,
    _VALID_DONE_STATUSES,
    _is_num,
    _norm_level,
    _safe_float,
    _short_text,
)
from .ops_miner import (
    _extract_cid,
    _extract_explicit_child_count,
    _extract_l3_subagents_count,
    _extract_launch_ts,
    _extract_parent_cid,
    _extract_record_level,
    _extract_record_steps,
    _extract_touched_files_count,
    _extract_wall_sec_wasted_churn,
    _is_coordinator_role_or_slot,
    _is_sniper_record,
    _new_event,
)


def _build_parent_children_graph(
    records: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    by_cid: dict[str, dict[str, Any]] = {}
    children_by_parent: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for rec in records:
        if not isinstance(rec, dict):
            continue
        cid = _extract_cid(rec)
        if cid and cid not in by_cid:
            by_cid[cid] = rec
        pcid = _extract_parent_cid(rec)
        if pcid:
            children_by_parent[pcid].append(rec)
    return by_cid, children_by_parent


def _has_nested_hollow_chain(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    lvl = _extract_record_level(node)
    children = node.get("children")
    if lvl == "L1" and isinstance(children, list) and len(children) == 1:
        child = children[0]
        if isinstance(child, dict) and _extract_record_level(child) == "L2":
            grandchildren = child.get("children")
            if isinstance(grandchildren, list) and len(grandchildren) == 1:
                grand = grandchildren[0]
                if isinstance(grand, dict) and _extract_record_level(grand) == "L3":
                    return True
    if isinstance(children, list):
        for ch in children:
            if _has_nested_hollow_chain(ch):
                return True
    return False


def _detect_hollow_chains(
    records: list[dict[str, Any]],
    children_by_parent: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    hits: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        explicit_flag = rec.get("hollow_chain") is True or str(rec.get("chain_shape") or "").strip() == "1->1->1"
        nested_hit = _has_nested_hollow_chain(rec)
        graph_hit = False
        cid = _extract_cid(rec)
        lvl = _extract_record_level(rec)
        if cid and lvl == "L1":
            l1_children = children_by_parent.get(cid) or []
            if len(l1_children) == 1:
                c2 = l1_children[0]
                if _extract_record_level(c2) == "L2":
                    cid2 = _extract_cid(c2)
                    l2_children = children_by_parent.get(cid2) or [] if cid2 else []
                    if len(l2_children) == 1 and _extract_record_level(l2_children[0]) == "L3":
                        graph_hit = True
        if explicit_flag or nested_hit or graph_hit:
            dedup = cid or str(rec.get("slot") or rec.get("name") or id(rec))
            if dedup in seen_cids:
                continue
            seen_cids.add(dedup)
            wasted = _safe_float(rec.get("wall_sec_wasted"))
            if wasted is not None and not math.isfinite(wasted):
                wasted = None
            hits.append({
                "slot": str(rec.get("slot") or rec.get("name") or cid or "unknown"),
                "cid": cid,
                "reason": (
                    "explicit hollow_chain/1->1->1"
                    if explicit_flag
                    else "nested 1->1->1 children tree"
                    if nested_hit
                    else "parent_cid 1->1->1 chain (L1->1 L2->1 L3)"
                ),
                "wall_sec_wasted": round(wasted, 3) if wasted is not None and wasted > 0.0 else 180.0,
            })
    return hits


_ANTISERIAL_SOURCE_PRIORITY: dict[str, int] = {
    "done": 4,
    "pcp_card": 3,
    "manifest_telemetry": 2,
    "manifest_shift": 2,
    "registry_entry": 1,
}


def _merge_antiserial_entry(
    base: dict[str, Any],
    overlay: dict[str, Any],
    base_prio: int,
    overlay_prio: int,
) -> dict[str, Any]:
    """Merge two telemetry dicts for the same (wave, cid), preferring higher-priority source."""
    if overlay_prio < base_prio:
        low, high = overlay, base
    else:
        low, high = base, overlay
    merged: dict[str, Any] = dict(low)
    for k, v in high.items():
        if v is None or v == "":
            if k not in merged:
                merged[k] = v
            continue
        merged[k] = v
    # Avoid stale lower-priority touch fields shadowing an explicit higher-priority report.
    explicit_touch_keys = (
        "touched_files",
        "files_touched",
        "files_changed",
        "touched_files_count",
        "files_count",
    )
    if any(k in high and high[k] is not None for k in explicit_touch_keys):
        for tk in explicit_touch_keys:
            if tk not in high or high[tk] is None:
                merged.pop(tk, None)
    # Take the maximum observed numeric step count across merged records.
    low_steps = _extract_record_steps(low)
    high_steps = _extract_record_steps(high)
    if low_steps is not None and high_steps is not None:
        max_steps = max(low_steps, high_steps)
        merged["steps"] = max_steps
        if "step_count" in merged:
            merged["step_count"] = max_steps
    # Keep the earliest valid launch timestamp so a single CID never inflates spread.
    ts_keys = ("launch_utc", "started_utc", "created_utc")
    low_ts = _extract_launch_ts(low)
    high_ts = _extract_launch_ts(high)
    if low_ts is not None and high_ts is not None:
        earliest_src = low if low_ts <= high_ts else high
        for tk in ts_keys:
            raw_ts = earliest_src.get(tk)
            if isinstance(raw_ts, str) and raw_ts.strip():
                merged["launch_utc"] = raw_ts
                break
    return merged


def _deduplicate_antiserial_records(
    record_tuples: list[tuple[dict[str, Any], str, str, str]],
) -> list[tuple[dict[str, Any], str, str, str]]:
    """Merge/deduplicate records sharing the same (wave/group, cid)."""
    out: list[tuple[dict[str, Any], str, str, str]] = []
    idx_by_key: dict[tuple[str, str], int] = {}
    for entry, rel, grp, source_kind in record_tuples:
        if not isinstance(entry, dict):
            continue
        cid = _extract_cid(entry)
        if not cid:
            out.append((entry, rel, grp, source_kind))
            continue
        key = (grp, cid)
        existing_idx = idx_by_key.get(key)
        if existing_idx is None:
            idx_by_key[key] = len(out)
            out.append((entry, rel, grp, source_kind))
            continue
        prev_entry, prev_rel, prev_grp, prev_kind = out[existing_idx]
        prev_prio = _ANTISERIAL_SOURCE_PRIORITY.get(prev_kind, 0)
        cur_prio = _ANTISERIAL_SOURCE_PRIORITY.get(source_kind, 0)
        merged_entry = _merge_antiserial_entry(prev_entry, entry, prev_prio, cur_prio)
        if cur_prio >= prev_prio:
            chosen_rel, chosen_kind = rel, source_kind
        else:
            chosen_rel, chosen_kind = prev_rel, prev_kind
        out[existing_idx] = (merged_entry, chosen_rel, prev_grp, chosen_kind)
    return out


def _check_antiserial_pathologies(
    record_tuples: list[tuple[dict[str, Any], str, str, str]],
    container_tuples: list[tuple[dict[str, Any], str, str]],
    events: list[dict[str, Any]],
) -> None:
    """Harvest MAST-TOPO-SERIAL pathologies across an ops directory."""
    if not record_tuples and not container_tuples:
        return

    record_tuples = _deduplicate_antiserial_records(record_tuples)
    all_records = [r for r, _rel, _grp, _kind in record_tuples]
    _by_cid, children_by_parent = _build_parent_children_graph(all_records)

    # 1. serial_coordinator_churn
    for entry, rel, _grp, source_kind in record_tuples:
        level = _extract_record_level(entry)
        if level not in ("L0", "L1", "L2"):
            continue
        if _is_sniper_record(entry):
            continue
        steps = _extract_record_steps(entry)
        if steps is None or steps <= 30:
            continue
        explicit_children = _extract_explicit_child_count(entry)
        cid = _extract_cid(entry)
        inferred_children = len(children_by_parent[cid]) if cid and cid in children_by_parent else None
        is_coord = _is_coordinator_role_or_slot(entry) if source_kind != "manifest_shift" else False
        if explicit_children is not None:
            child_count = explicit_children
            eligible = True
        elif inferred_children is not None:
            child_count = inferred_children
            eligible = True
        elif is_coord:
            child_count = 0
            eligible = True
        else:
            eligible = False
            child_count = 0
        if eligible and child_count <= 1:
            wasted = _extract_wall_sec_wasted_churn(entry, steps)
            slot = str(entry.get("slot") or entry.get("name") or cid or "unknown")
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature=f"serial_coordinator_churn:{level}",
                    title=f"Serial coordinator churn at {level} ({slot}: {steps} steps, {child_count} child)",
                    receipt=f"{rel} slot={slot} level={level} steps={steps} child_count={child_count}",
                    source_file=rel,
                    severity="P0",
                    wall_sec_wasted=wasted,
                )
            )

    # 2. hollow_single_child_chain
    hollow_emitted_sources: set[str] = set()
    for data, rel, _grp in container_tuples:
        if data.get("hollow_chain") is True or str(data.get("chain_shape") or "").strip() == "1->1->1":
            wasted = _safe_float(data.get("wall_sec_wasted"))
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature="hollow_single_child_chain",
                    title="Hollow width-1 multi-tier chain (L1->1 L2->1 L3)",
                    receipt=f"{rel} hollow_chain/1->1->1",
                    source_file=rel,
                    severity="P0",
                    wall_sec_wasted=wasted if wasted is not None and wasted > 0.0 else 180.0,
                )
            )
            hollow_emitted_sources.add(rel)

    record_src_by_id: dict[int, str] = {id(r): rel for r, rel, _grp, _kind in record_tuples}
    for rec in all_records:
        rec_rel = record_src_by_id.get(id(rec), "ops")
        if rec_rel in hollow_emitted_sources:
            continue
        explicit_flag = rec.get("hollow_chain") is True or str(rec.get("chain_shape") or "").strip() == "1->1->1"
        nested_hit = _has_nested_hollow_chain(rec)
        graph_hit = False
        cid = _extract_cid(rec)
        if cid and _extract_record_level(rec) == "L1":
            l1_children = children_by_parent.get(cid) or []
            if len(l1_children) == 1 and _extract_record_level(l1_children[0]) == "L2":
                cid2 = _extract_cid(l1_children[0])
                l2_children = children_by_parent.get(cid2) or [] if cid2 else []
                if len(l2_children) == 1 and _extract_record_level(l2_children[0]) == "L3":
                    graph_hit = True
        if explicit_flag or nested_hit or graph_hit:
            wasted = _safe_float(rec.get("wall_sec_wasted"))
            if wasted is not None and not math.isfinite(wasted):
                wasted = None
            slot = str(rec.get("slot") or rec.get("name") or cid or "unknown")
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature="hollow_single_child_chain",
                    title=f"Hollow width-1 multi-tier chain starting at {slot}",
                    receipt=f"{rec_rel} slot={slot} shape=1->1->1",
                    source_file=rec_rel,
                    severity="P0",
                    wall_sec_wasted=wasted if wasted is not None and wasted > 0.0 else 180.0,
                )
            )
            hollow_emitted_sources.add(rec_rel)

    # 3. sequential_launch_stagger
    stagger_emitted_groups: set[str] = set()
    for data, rel, grp in container_tuples:
        for key in ("launch_spread_sec", "launch_stagger_sec"):
            val = _safe_float(data.get(key))
            if val is not None and val > 120.0:
                if grp not in stagger_emitted_groups:
                    stagger_emitted_groups.add(grp)
                    events.append(
                        _new_event(
                            category=_ANTI_SERIAL_CATEGORY,
                            mast_code=_ANTI_SERIAL_MAST_CODE,
                            signature="sequential_launch_stagger",
                            title=f"Sequential launch stagger ({round(val, 1)}s > 120s)",
                            receipt=f"{rel} {key}={round(val, 3)}",
                            source_file=rel,
                            severity="P0",
                            wall_sec_wasted=round(val, 3),
                        )
                    )
                break

    ts_by_group: dict[str, list[tuple[_dt.datetime, str]]] = collections.defaultdict(list)
    for entry, rel, grp, _kind in record_tuples:
        if _is_sniper_record(entry):
            continue
        for key in ("launch_spread_sec", "launch_stagger_sec"):
            val = _safe_float(entry.get(key))
            if val is not None and val > 120.0 and grp not in stagger_emitted_groups:
                stagger_emitted_groups.add(grp)
                events.append(
                    _new_event(
                        category=_ANTI_SERIAL_CATEGORY,
                        mast_code=_ANTI_SERIAL_MAST_CODE,
                        signature="sequential_launch_stagger",
                        title=f"Sequential launch stagger ({round(val, 1)}s > 120s)",
                        receipt=f"{rel} {key}={round(val, 3)}",
                        source_file=rel,
                        severity="P0",
                        wall_sec_wasted=round(val, 3),
                    )
                )
        ts = _extract_launch_ts(entry)
        if ts is not None:
            ts_by_group[grp].append((ts, rel))

    for grp, pairs in sorted(ts_by_group.items()):
        if grp in stagger_emitted_groups or len(pairs) < 2:
            continue
        times = [t for t, _ in pairs]
        spread = (max(times) - min(times)).total_seconds()
        if spread > 120.0:
            stagger_emitted_groups.add(grp)
            first_rel = pairs[0][1]
            events.append(
                _new_event(
                    category=_ANTI_SERIAL_CATEGORY,
                    mast_code=_ANTI_SERIAL_MAST_CODE,
                    signature="sequential_launch_stagger",
                    title=f"Sequential launch stagger across {len(pairs)} lanes ({round(spread, 1)}s > 120s)",
                    receipt=f"{first_rel} lanes={len(pairs)} launch_spread_sec={round(spread, 3)}",
                    source_file=first_rel,
                    severity="P0",
                    wall_sec_wasted=round(spread, 3),
                )
            )

    # 4. l3_zero_subagent_fanout
    for entry, rel, _grp, source_kind in record_tuples:
        if _extract_record_level(entry) != "L3":
            continue
        if _is_sniper_record(entry):
            continue
        sub_cnt = _extract_l3_subagents_count(entry)
        if sub_cnt != 0:
            continue
        status_raw = str(entry.get("status") or "").strip().lower()
        if status_raw and status_raw not in _VALID_DONE_STATUSES:
            continue
        if not status_raw and source_kind not in ("pcp_card", "manifest_telemetry", "manifest_shift", "registry_entry", "done"):
            continue
        touched = _extract_touched_files_count(entry)
        if touched < 3:
            continue
        explicit_wasted = _safe_float(entry.get("wall_sec_wasted"))
        wasted = round(explicit_wasted, 3) if explicit_wasted is not None and explicit_wasted > 0.0 else round(float(touched) * 45.0, 3)
        slot = str(entry.get("slot") or entry.get("name") or _extract_cid(entry) or "unknown")
        events.append(
            _new_event(
                category=_ANTI_SERIAL_CATEGORY,
                mast_code=_ANTI_SERIAL_MAST_CODE,
                signature="l3_zero_subagent_fanout",
                title=f"L3 zero subagent fan-out ({slot}: {touched} files, 0 subagents)",
                receipt=f"{rel} slot={slot} touched_files_count={touched} l3_subagents_count=0",
                source_file=rel,
                severity="P0",
                wall_sec_wasted=wasted,
            )
        )


def _finding_rank_key(finding: dict[str, Any]) -> tuple[int, float, int, str]:
    """Throughput-first priority ranking: MAST-TOPO-SERIAL strictly precedes paperwork lints."""
    if not isinstance(finding, dict):
        return (3, 0.0, 0, "")
    mc = str(finding.get("mast_code") or "").strip().upper()
    cat = str(finding.get("category") or "").strip().upper()
    sig = str(finding.get("signature") or "").strip()
    sev = str(finding.get("severity") or "P1").strip().upper()
    try:
        wall = float(finding.get("wall_sec_wasted") or 0.0)
        if not math.isfinite(wall):
            wall = 0.0
    except (TypeError, ValueError):
        wall = 0.0
    try:
        freq = int(finding.get("frequency") or 1)
    except (TypeError, ValueError):
        freq = 1

    sig_low = sig.lower()
    is_antiserial = mc == _ANTI_SERIAL_MAST_CODE or cat == _ANTI_SERIAL_CATEGORY
    is_paperwork = (
        sig in _PAPERWORK_SIGNATURES
        or sig_low in _PAPERWORK_SIGNATURES
        or cat == "MISSING_METADATA"
        or sig_low.startswith("missing_meta:")
        or sig_low.startswith("done:missing_required_keys")
        or sig_low == "done:gh_issue_not_updated"
    )
    if is_antiserial:
        tier = 0
    elif is_paperwork:
        tier = 4
    elif sev == "P0":
        tier = 1
    elif sev == "P1":
        tier = 2
    else:
        tier = 3
    return (tier, -wall, -freq, sig)


def _check_missing_metadata(
    data: dict[str, Any],
    rel: str,
    kind: str,
    events: list[dict[str, Any]],
) -> None:
    if not isinstance(data, dict):
        return
    missing: list[str] = []
    cid = str(data.get("conversation_id") or "").strip()
    if not cid:
        missing.append("conversation_id")
    if kind in ("registry_entry", "pcp_card"):
        model = str(data.get("effective_model_arg") or data.get("model") or data.get("requested_model") or "").strip()
        if not model:
            missing.append("model")
        role = str(data.get("pcp_role") or data.get("role") or data.get("composable_role") or "").strip()
        if not role:
            missing.append("role")
        level = str(data.get("pcp_level") or data.get("level") or "").strip()
        if not level:
            missing.append("level")
    if missing:
        for field in missing:
            events.append(
                _new_event(
                    category="MISSING_METADATA",
                    mast_code="FM-2.4",
                    signature=f"missing_meta:{kind}:{field}",
                    title=f"Missing '{field}' metadata in {kind}",
                    receipt=f"{rel} missing {field}",
                    source_file=rel,
                    severity="P1",
                )
            )


def _check_step_blowup(
    data: dict[str, Any],
    rel: str,
    events: list[dict[str, Any]],
) -> None:
    if not isinstance(data, dict):
        return
    level = _norm_level(data.get("pcp_level") or data.get("level") or data.get("role_level"))
    steps_val: int | None = None
    if _is_num(data.get("steps")) and math.isfinite(float(data["steps"])):
        steps_val = int(data["steps"])
    turns_val: int | None = None
    if _is_num(data.get("turns")) and math.isfinite(float(data["turns"])):
        turns_val = int(data["turns"])
    elif _is_num(data.get("turn_count")) and math.isfinite(float(data["turn_count"])):
        turns_val = int(data["turn_count"])

    reasons = data.get("trigger_reasons")
    if isinstance(reasons, list):
        for r in reasons:
            r_text = str(r)
            m = _STEPS_REASON_RE.search(r_text)
            if m:
                parsed = int(m.group(1))
                if steps_val is None or parsed > steps_val:
                    steps_val = parsed
            if "step" in r_text.lower() or "budget" in r_text.lower() or "blowup" in r_text.lower():
                events.append(
                    _new_event(
                        category="STEP_BUDGET_BLOWUP",
                        mast_code="FM-1.3",
                        signature=f"step_trigger:{level or 'UNKNOWN'}",
                        title=f"Shift handoff triggered by step budget at {level or 'UNKNOWN'}",
                        receipt=f"{rel}: {_short_text(r_text, 120)}",
                        source_file=rel,
                        severity="P1",
                    )
                )

    if steps_val is not None:
        if level == "L0" and steps_val > _STEP_LIMIT_L0:
            events.append(
                _new_event(
                    category="STEP_BUDGET_BLOWUP",
                    mast_code="FM-1.3",
                    signature="step_blowup:L0",
                    title=f"L0 step budget exceeded (>{_STEP_LIMIT_L0} steps)",
                    receipt=f"{rel} steps={steps_val} > {_STEP_LIMIT_L0}",
                    source_file=rel,
                    severity="P1",
                )
            )
        elif level == "L1" and steps_val > _STEP_LIMIT_L1:
            events.append(
                _new_event(
                    category="STEP_BUDGET_BLOWUP",
                    mast_code="FM-1.3",
                    signature="step_blowup:L1",
                    title=f"L1 step budget exceeded (>{_STEP_LIMIT_L1} steps)",
                    receipt=f"{rel} steps={steps_val} > {_STEP_LIMIT_L1}",
                    source_file=rel,
                    severity="P1",
                )
            )
        elif not level and steps_val > _STEP_LIMIT_L0:
            events.append(
                _new_event(
                    category="STEP_BUDGET_BLOWUP",
                    mast_code="FM-1.3",
                    signature="step_blowup:UNKNOWN_HIGH",
                    title=f"High step count exceeded (>{_STEP_LIMIT_L0} steps)",
                    receipt=f"{rel} steps={steps_val} > {_STEP_LIMIT_L0}",
                    source_file=rel,
                    severity="P1",
                )
            )

    if turns_val is not None and turns_val > _HIGH_TURN_LIMIT:
        events.append(
            _new_event(
                category="STEP_BUDGET_BLOWUP",
                mast_code="FM-1.3",
                signature=f"turn_blowup:{level or 'UNKNOWN'}",
                title=f"High turn count exceeded (>{_HIGH_TURN_LIMIT} turns)",
                receipt=f"{rel} turns={turns_val} > {_HIGH_TURN_LIMIT}",
                source_file=rel,
                severity="P1",
            )
        )


def classify_findings(mined: dict[str, Any], *, min_frequency: int = 1) -> dict[str, Any]:
    """Group raw mined events by signature, compute MAST/category breakdowns, and filter."""
    try:
        min_freq_raw = float(min_frequency) if not isinstance(min_frequency, bool) else 1.0
        min_freq = max(1, int(min_freq_raw)) if math.isfinite(min_freq_raw) else 1
    except (TypeError, ValueError):
        min_freq = 1
    raw_events = mined.get("events") if isinstance(mined, dict) else None
    events: list[dict[str, Any]] = [ev for ev in raw_events if isinstance(ev, dict)] if isinstance(raw_events, (list, tuple)) else []

    grouped: dict[str, dict[str, Any]] = {}
    raw_mast: dict[str, int] = {code: 0 for code in MAST_CODES}
    raw_cat: dict[str, int] = {cat: 0 for cat in DETECTOR_CATEGORIES}

    for ev in events:
        cat = str(ev.get("category") or "STALL_OR_REPEATED_ERROR")
        mc = str(ev.get("mast_code") or "FM-1.1")
        if mc not in MAST_CODES:
            mc = "FM-1.1"
        raw_mast[mc] = raw_mast.get(mc, 0) + 1
        raw_cat[cat] = raw_cat.get(cat, 0) + 1

        sig = str(ev.get("signature") or f"{cat}:{mc}")
        if sig not in grouped:
            grouped[sig] = {
                "signature": sig,
                "category": cat,
                "mast_code": mc,
                "mast_label": MAST_CODES[mc],
                "severity": str(ev.get("severity") or "P1"),
                "title": str(ev.get("title") or sig),
                "frequency": 0,
                "wall_sec_wasted": 0.0,
                "receipts": [],
                "sources": [],
            }
        g = grouped[sig]
        g["frequency"] += 1
        ev_wasted = _safe_float(ev.get("wall_sec_wasted"))
        if ev_wasted is None or not math.isfinite(ev_wasted) or ev_wasted < 0.0:
            ev_wasted = 0.0
        g["wall_sec_wasted"] = round(float(g["wall_sec_wasted"]) + ev_wasted, 3)
        if str(ev.get("severity") or "P1") == "P0":
            g["severity"] = "P0"
        receipt = str(ev.get("receipt") or "").strip()
        if receipt and receipt not in g["receipts"] and len(g["receipts"]) < 5:
            g["receipts"].append(receipt)
        src = str(ev.get("source_file") or "").strip()
        if src and src not in g["sources"] and len(g["sources"]) < 5:
            g["sources"].append(src)

    all_findings = sorted(
        grouped.values(),
        key=_finding_rank_key,
    )
    filtered = [f for f in all_findings if int(f["frequency"]) >= min_freq]

    filtered_mast: dict[str, int] = {code: 0 for code in MAST_CODES}
    filtered_cat: dict[str, int] = {cat: 0 for cat in DETECTOR_CATEGORIES}
    for f in filtered:
        filtered_mast[f["mast_code"]] = filtered_mast.get(f["mast_code"], 0) + int(f["frequency"])
        filtered_cat[f["category"]] = filtered_cat.get(f["category"], 0) + int(f["frequency"])

    return {
        "min_frequency": min_freq,
        "total_raw_events": len(events),
        "total_raw_findings": len(all_findings),
        "total_filtered_findings": len(filtered),
        "raw_mast_breakdown": raw_mast,
        "raw_category_breakdown": raw_cat,
        "mast_breakdown": filtered_mast,
        "category_breakdown": filtered_cat,
        "all_findings": all_findings,
        "findings": filtered,
    }


__all__ = [
    "_ANTISERIAL_SOURCE_PRIORITY", "_build_parent_children_graph",
    "_check_antiserial_pathologies", "_check_missing_metadata",
    "_check_step_blowup", "_deduplicate_antiserial_records",
    "_detect_hollow_chains", "_finding_rank_key", "_has_nested_hollow_chain",
    "_merge_antiserial_entry", "classify_findings",
]
