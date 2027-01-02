# wiring-exempt: reason=statically_imported_by_scripts_rsi_metrics_loaded_dynamically_by_profile_cmd expiry=2027-06-30
"""Pure-stdlib helper cells extracted from scripts/rsi_metrics.py (HYP-7B, #9609).

Contains wave sorting, Levenshtein/parent-CID anomaly detection, wave delta
calculation, cycle-safe ASCII hierarchy tree rendering, and text/markdown/summary
report formatters.

Zero circular imports: does NOT import scripts.rsi_metrics or fractalpus.
Pure Python 3.10+ standard library.
"""
from __future__ import annotations

import json
import re
from typing import Any

DEFAULT_MIN_SAMPLES: int = 3
LEVEL_BASE_DEPTH: dict[str, int] = {
    "L0": 0,
    "L1": 1,
    "L2": 2,
    "L3": 3,
    "WORKER": 3,
}

__all__ = [
    "DEFAULT_MIN_SAMPLES",
    "LEVEL_BASE_DEPTH",
    "_build_tree_structure",
    "_fmt_duration",
    "_fmt_optional_metric",
    "_format_compact_summary",
    "_format_tree_node_label",
    "_is_number",
    "_natural_wave_key",
    "_norm_level",
    "_norm_role",
    "_normalize_tree_records",
    "_strip_internal_fields",
    "_tree_node_sort_key",
    "compute_wave_deltas",
    "detect_parent_cid_anomalies",
    "levenshtein_distance",
    "render_ascii_tree",
    "render_markdown",
    "render_text",
]


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _norm_level(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    s = raw.strip().upper()
    if s in {"L0", "L1", "L2", "L3"}:
        return s
    if s == "WORKER":
        return "WORKER"
    return s


def _norm_role(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    return raw.strip().lower().replace("-", "_").replace(" ", "_")


def _natural_wave_key(name: str) -> tuple[tuple[int, int | str], ...]:
    """Sort wave names naturally so wave2 precedes wave10."""
    parts = re.split(r"(\d+)", str(name).lower())
    return tuple((0, int(tok)) if tok.isdigit() else (1, tok) for tok in parts if tok)


def levenshtein_distance(a: str, b: str, *, max_dist: int | None = None) -> int:
    """Compute Levenshtein edit distance with optional early-exit cutoff."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if max_dist is not None and abs(la - lb) > max_dist:
        return max_dist + 1
    if la == 0:
        return lb
    if lb == 0:
        return la
    if la > lb:
        a, b = b, a
        la, lb = lb, la
    prev = list(range(la + 1))
    for j in range(1, lb + 1):
        bj = b[j - 1]
        cur = [j] + [0] * la
        row_min = cur[0]
        for i in range(1, la + 1):
            cost = 0 if a[i - 1] == bj else 1
            val = min(prev[i] + 1, cur[i - 1] + 1, prev[i - 1] + cost)
            cur[i] = val
            row_min = min(row_min, val)
        if max_dist is not None and row_min > max_dist:
            return max_dist + 1
        prev = cur
    return prev[la]


def detect_parent_cid_anomalies(
    records_map: dict[str, dict[str, Any]],
    *,
    max_typo_distance: int = 3,
) -> list[dict[str, Any]]:
    """Detect missing or near-miss typo parent_conversation_id references.

    Excludes root L0 cards (whose parent may be null/empty or an external root label).
    """
    real_cids = sorted(cid for cid in records_map if not cid.startswith("unlinked:"))
    known_cids = set(records_map.keys())
    anomalies: list[dict[str, Any]] = []

    for cid in sorted(records_map):
        rec = records_map[cid]
        parent = str(rec.get("parent_conversation_id") or "").strip()
        if not parent or parent in known_cids:
            continue
        if _norm_level(rec.get("level")) == "L0":
            continue

        best_cid: str | None = None
        best_dist: int | None = None
        for cand in real_cids:
            if cand == cid:
                continue
            dist = levenshtein_distance(parent, cand, max_dist=max_typo_distance)
            if (
                0 < dist <= max_typo_distance
                and (best_dist is None or dist < best_dist or (dist == best_dist and cand < (best_cid or "")))
            ):
                best_dist = dist
                best_cid = cand

        if best_cid is not None and best_dist is not None:
            anomalies.append({
                "conversation_id": cid,
                "slot": rec.get("slot") or None,
                "wave": rec.get("wave") or "root",
                "level": rec.get("level") or None,
                "parent_conversation_id": parent,
                "kind": "near_miss_typo",
                "suggested_parent_cid": best_cid,
                "edit_distance": best_dist,
            })
        else:
            anomalies.append({
                "conversation_id": cid,
                "slot": rec.get("slot") or None,
                "wave": rec.get("wave") or "root",
                "level": rec.get("level") or None,
                "parent_conversation_id": parent,
                "kind": "unknown_parent",
                "suggested_parent_cid": None,
                "edit_distance": None,
            })

    return anomalies


def compute_wave_deltas(waves_metrics: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Compute deterministic consecutive wave-over-wave RSI velocity and ROI deltas."""
    ordered = sorted(waves_metrics.keys(), key=_natural_wave_key)
    deltas: list[dict[str, Any]] = []

    def _sub_float(a: Any, b: Any, ndigits: int) -> float | None:
        if _is_number(a) and _is_number(b):
            return round(float(b) - float(a), ndigits)
        return None

    for idx in range(len(ordered) - 1):
        from_w = ordered[idx]
        to_w = ordered[idx + 1]
        fm = waves_metrics[from_w]
        tm = waves_metrics[to_w]
        fdt = fm.get("depth_telemetry") or {}
        tdt = tm.get("depth_telemetry") or {}
        deltas.append({
            "from_wave": from_w,
            "to_wave": to_w,
            "delta_l3_utilization_pct": _sub_float(fdt.get("l3_utilization_pct"), tdt.get("l3_utilization_pct"), 1),
            "delta_verifier_separation_rate": _sub_float(
                fdt.get("verifier_separation_rate"),
                tdt.get("verifier_separation_rate"),
                1,
            ),
            "delta_cost_per_verified_slice": _sub_float(
                fdt.get("cost_per_verified_slice"),
                tdt.get("cost_per_verified_slice"),
                4,
            ),
            "delta_conversations_total": int(tm.get("conversations_total") or 0) - int(fm.get("conversations_total") or 0),
            "delta_max_tree_depth": int(tdt.get("max_tree_depth") or 0) - int(fdt.get("max_tree_depth") or 0),
        })
    return deltas


def _normalize_tree_records(
    records: dict[str, dict[str, Any]] | list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    by_cid: dict[str, dict[str, Any]] = {}
    items = records.values() if isinstance(records, dict) else records
    for rec in items:
        if not isinstance(rec, dict):
            continue
        cid = str(rec.get("conversation_id") or "").strip()
        if cid:
            by_cid[cid] = rec
    return by_cid


def _tree_node_sort_key(rec: dict[str, Any]) -> tuple[int, tuple[tuple[int, int | str], ...], str, str, str]:
    lvl = _norm_level(rec.get("level"))
    lvl_rank = LEVEL_BASE_DEPTH.get(lvl, 9)
    wave_key = _natural_wave_key(str(rec.get("wave") or "root"))
    ts = str(rec.get("launch_utc") or rec.get("created_utc") or "")
    slot = str(rec.get("slot") or "")
    cid = str(rec.get("conversation_id") or "")
    return (lvl_rank, wave_key, ts, slot, cid)


def _format_tree_node_label(rec: dict[str, Any]) -> str:
    cid = str(rec.get("conversation_id") or "")
    name = str(rec.get("slot") or "").strip() or (cid[:8] if cid else "unknown")
    lvl = _norm_level(rec.get("level")) or "?"
    role = _norm_role(rec.get("composable_role")) or _norm_role(rec.get("role")) or "?"
    model = str(rec.get("model") or "").strip() or "unrecorded"
    status = str(rec.get("status") or "").strip().lower() or (
        "handed_off" if rec.get("has_handoff") else "in_progress"
    )
    return f"{name} [{lvl}/{role} | {model} | {status}]"


def _build_tree_structure(
    records: dict[str, dict[str, Any]] | list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]], list[str]]:
    by_cid = _normalize_tree_records(records)
    children: dict[str, list[str]] = {}
    roots: list[str] = []

    for cid, rec in by_cid.items():
        parent = str(rec.get("parent_conversation_id") or "").strip()
        if not parent or parent not in by_cid or parent == cid:
            roots.append(cid)
        else:
            children.setdefault(parent, []).append(cid)

    roots.sort(key=lambda c: _tree_node_sort_key(by_cid[c]))
    for kids in children.values():
        kids.sort(key=lambda c: _tree_node_sort_key(by_cid[c]))

    # Ensure pure cycle components (no external root) are still attached deterministically.
    reachable: set[str] = set()
    stack = list(roots)
    while stack:
        cur = stack.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        stack.extend(children.get(cur, ()))
    remaining = sorted((c for c in by_cid if c not in reachable), key=lambda c: _tree_node_sort_key(by_cid[c]))
    for cid in remaining:
        if cid in reachable:
            continue
        roots.append(cid)
        stack = [cid]
        while stack:
            cur = stack.pop()
            if cur in reachable:
                continue
            reachable.add(cur)
            stack.extend(children.get(cur, ()))

    return by_cid, children, roots


def render_ascii_tree(records: dict[str, dict[str, Any]] | list[dict[str, Any]]) -> str:
    """Render a cycle-safe pure-ASCII L0 -> L1 -> L2 -> L3 hierarchy tree."""
    by_cid, children, roots = _build_tree_structure(records)
    if not by_cid:
        return "(no conversations)"

    lines: list[str] = []
    expanded: set[str] = set()

    def _walk(cid: str, prefix: str, is_last: bool, is_root: bool, ancestors: set[str]) -> None:
        label = _format_tree_node_label(by_cid[cid])
        connector = "" if is_root else ("\\-- " if is_last else "|-- ")
        if cid in ancestors:
            lines.append(f"{prefix}{connector}{label} [CYCLE]")
            return
        if cid in expanded:
            lines.append(f"{prefix}{connector}{label} [REF]")
            return
        lines.append(f"{prefix}{connector}{label}")
        expanded.add(cid)
        next_prefix = "" if is_root else (prefix + ("    " if is_last else "|   "))
        kids = children.get(cid, [])
        next_anc = ancestors | {cid}
        for idx, kid in enumerate(kids):
            _walk(kid, next_prefix, idx == len(kids) - 1, False, next_anc)

    for idx, root_cid in enumerate(roots):
        if root_cid in expanded:
            continue
        _walk(root_cid, "", idx == len(roots) - 1, True, set())
    return "\n".join(lines)


def _strip_internal_fields(metrics: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metrics.items() if not k.startswith("_")}


def _fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    if seconds < 60:
        return f"{seconds:.1f}s"
    mins, rem = divmod(seconds, 60)
    if mins < 60:
        return f"{int(mins)}m {int(rem)}s ({seconds:.0f}s)"
    hrs, mins = divmod(mins, 60)
    return f"{int(hrs)}h {int(mins)}m ({seconds:.0f}s)"


def _fmt_optional_metric(val: Any, recorded: int, total: int, suffix: str = "") -> str:
    if recorded == 0 or val is None:
        return f"N/A (not recorded, {recorded}/{total})"
    return f"{val}{suffix} ({recorded}/{total})"


def render_markdown(report: dict[str, Any]) -> str:
    """Render structured RSI telemetry report as readable Markdown."""
    disc = report["discovery"]
    ov = report["overall"]
    root = report["root"]
    waves = report["waves"]

    ci_info = ov["ci_catch_rate"]
    ci_val_str = f"{ci_info['value'] * 100:.1f}%" if ci_info["value"] is not None else None
    st_info = ov["l0_l1_step_efficiency"]
    st_total_str = str(st_info["l0_l1_steps_total"]) if st_info["l0_l1_steps_total"] is not None else None

    lines: list[str] = [
        f"# Fractalpus RSI Telemetry Report (`{report['ops_dir_name']}`)",
        "",
        f"- **Generated (UTC):** `{report['generated_utc']}`",
        (
            f"- **Artifacts Scanned:** `{disc['registries_scanned']}` registries/manifests, "
            f"`{disc['done_files_scanned']}` DONE files, `{disc['handoff_files_scanned']}` handoffs, "
            f"`{disc['pcp_cards_deduped_count']}` unique PCP cards "
            f"(`{disc['pcp_cards_raw_files']}` raw files, `{disc['pcp_duplicates_removed']}` duplicates removed)"
        ),
        f"- **Unique Conversations:** `{disc['unique_conversations']}` | **Warnings:** `{len(disc['warnings'])}`",
        (
            f"- **Transcript Backfill Coverage:** `{disc.get('backfill_coverage_pct', 0.0):.1f}%` "
            f"(`{disc.get('transcript_found_count', 0)}/{disc['unique_conversations']}` found, "
            f"`{disc.get('transcript_backfilled_count', 0)}` backfilled) | "
            f"**Telemetry Coverage:** `{disc.get('telemetry_coverage_pct', 0.0):.1f}%`"
        ),
        "",
        "## Overall Summary (All Unique Conversations)",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Unique conversations | {ov['conversations_total']} |",
        f"| Completed DONE sentinels | {ov['completed_done_count']} (explicit issue IDs: {ov['completed_issue_ids_count']}) |",
        f"| Sum of wave wall-clock windows | {_fmt_duration(ov.get('sum_wave_wall_clock_seconds'))} *(L0/root excluded)* |",
        f"| Model recorded coverage | {ov['model_tier_mix']['coverage']['recorded']}/{ov['model_tier_mix']['coverage']['total']} |",
        f"| Shift handoffs / rotation rate | {ov['rotation']['shift_handoffs_count']} / {ov['rotation']['rotation_rate'] if ov['rotation']['rotation_rate'] is not None else 'N/A'} |",
        f"| Avg compactions / shift | {_fmt_optional_metric(ov['compactions']['avg_per_shift'], ov['compactions']['recorded_count'], ov['compactions']['total_count'])} |",
        (
            f"| CI catch rate | "
            f"{_fmt_optional_metric(ci_val_str, ci_info['reported_count'], ci_info['total_count'])}"
            f" *(text CI-failure mentions: {ci_info['text_failure_mentions']})* |"
        ),
        (
            f"| L0/L1 step efficiency (done/step) | "
            f"{_fmt_optional_metric(st_info['value'], st_info['l0_l1_steps_recorded_count'], st_info['l0_l1_total_count'])}"
            f" *(total L0/L1 steps: {st_total_str if st_total_str is not None else 'N/A'})* |"
        ),
    ]

    o2s = ov["ops_to_strategy_ratio"]
    if o2s["method"] == "explicit_steps":
        o2s_txt = _fmt_optional_metric(o2s["value"], o2s["recorded_count"], o2s["total_count"], " [explicit_steps]")
    else:
        val_txt = f"{o2s['value']:.2f}" if o2s["value"] is not None else "N/A"
        o2s_txt = (
            f"{val_txt} [conversation_proxy: {o2s['ops_conversations']} ops / "
            f"{o2s['strategy_conversations']} strategy, {o2s['unclassified_conversations']} unclassified; "
            f"explicit steps 0/{o2s['total_count']}]"
        )
    lines.append(f"| Ops-to-strategy ratio | {o2s_txt} |")

    lines.extend([
        "",
        "## Per-Wave Breakdown *(Root/L0 Excluded from Wave Timing)*",
        "",
        "| Wave | Convs | Done | Wall-Clock | Parallelism | Peak Conc. | Paired Dur. Coverage | Steps (L0/L1) |",
        "| --- | ---: | ---: | --- | ---: | ---: | ---: | --- |",
    ])
    if waves:
        for wname in sorted(waves, key=_natural_wave_key):
            wm = waves[wname]
            pf = f"{wm['parallelism_factor']:.2f}x" if wm["parallelism_factor"] is not None else "N/A"
            pk = str(wm["max_concurrent_shifts"]) if wm["max_concurrent_shifts"] is not None else "N/A"
            cov = f"{wm['paired_duration_coverage']['recorded']}/{wm['paired_duration_coverage']['total']}"
            st_eff = wm["l0_l1_step_efficiency"]
            st_txt = _fmt_optional_metric(
                st_eff["l0_l1_steps_total"],
                st_eff["l0_l1_steps_recorded_count"],
                st_eff["l0_l1_total_count"],
            )
            lines.append(
                f"| `{wname}` | {wm['conversations_total']} | {wm['completed_done_count']} | "
                f"{_fmt_duration(wm['wall_clock_seconds'])} | {pf} | {pk} | {cov} | {st_txt} |"
            )
    else:
        lines.append("| *(no wave directories detected)* | 0 | 0 | N/A | N/A | N/A | 0/0 | N/A |")

    # Depth & L3 Delegation Telemetry.
    ov_dt = ov.get("depth_telemetry") or {}
    lines.extend([
        "",
        "## Depth & L3 Delegation Telemetry",
        "",
        "| Scope | Max Depth | L3 Convs | L3 Util | Verifier Sep | Cost/Slice | Delegation Modes | Tier Esc. | Role Override |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: |",
    ])

    def _dt_row(label: str, dt: dict[str, Any]) -> str:
        cpvs = f"{dt['cost_per_verified_slice']:.2f}" if dt.get("cost_per_verified_slice") is not None else "N/A"
        modes = json.dumps(dt.get("delegation_modes") or {}, sort_keys=True)
        esc = f"{dt['tier_escalation_rate'] * 100:.1f}%" if dt.get("tier_escalation_rate") is not None else "N/A"
        ovr = f"{dt['role_override_rate'] * 100:.1f}%" if dt.get("role_override_rate") is not None else "N/A"
        return (
            f"| `{label}` | {dt.get('max_tree_depth', 0)} | {dt.get('l3_conversations_count', 0)} | "
            f"{dt.get('l3_utilization_pct', 0.0):.1f}% | {dt.get('verifier_separation_rate', 0.0):.1f}% | "
            f"{cpvs} | `{modes}` | {esc} | {ovr} |"
        )

    lines.append(_dt_row("overall", ov_dt))
    for wname in sorted(waves, key=_natural_wave_key):
        wm = waves[wname]
        lines.append(_dt_row(wname, wm.get("depth_telemetry") or {}))
    if ov_dt.get("mast_failure_buckets"):
        lines.append("")
        lines.append(f"- **MAST Failure Buckets (Overall):** `{json.dumps(ov_dt['mast_failure_buckets'], sort_keys=True)}`")

    # Wave-over-Wave Deltas.
    wave_deltas = report.get("wave_deltas") or []
    lines.extend([
        "",
        "## Wave-over-Wave Delta",
        "",
        "| Transition | d L3 Util (pp) | d Verifier Sep (pp) | d Cost/Slice | d Convs | d Max Depth |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
    ])

    def _fmt_signed(val: Any, fmt: str) -> str:
        if not _is_number(val):
            return "N/A"
        fval = float(val)
        return f"{fval:+{fmt}}"

    if wave_deltas:
        for wd in wave_deltas:
            lines.append(
                f"| `{wd['from_wave']} -> {wd['to_wave']}` | "
                f"{_fmt_signed(wd.get('delta_l3_utilization_pct'), '.1f')} | "
                f"{_fmt_signed(wd.get('delta_verifier_separation_rate'), '.1f')} | "
                f"{_fmt_signed(wd.get('delta_cost_per_verified_slice'), '.4f')} | "
                f"{wd['delta_conversations_total']:+d} | "
                f"{wd['delta_max_tree_depth']:+d} |"
            )
    else:
        lines.append("| *(fewer than 2 waves)* | N/A | N/A | N/A | N/A | N/A |")

    # Root / L0 section.
    root_st = root["l0_l1_step_efficiency"]
    root_src = ", ".join(f"{k}:{v}" for k, v in root_st["step_sources"].items()) or "none"
    lines.extend([
        "",
        "## Root / L0 Shifts",
        "",
        f"- **Conversations:** `{root['conversations_total']}` | **Handoffs:** `{root['rotation']['shift_handoffs_count']}` | **Trigger Levels:** `{root['rotation']['trigger_levels'] or {}}`",
        f"- **L0/L1 Steps Recorded:** {_fmt_optional_metric(root_st['l0_l1_steps_total'], root_st['l0_l1_steps_recorded_count'], root_st['l0_l1_total_count'])} *(sources: {root_src})*",
        f"- **Wall-Clock (root-only):** {_fmt_duration(root['wall_clock_seconds'])} *(paired: {root['paired_duration_coverage']['recorded']}/{root['paired_duration_coverage']['total']})*",
    ])

    # Model-tier cost mix.
    lines.extend([
        "",
        "## Model-Tier Cost Mix (Overall)",
        "",
        "| Tier | Count | Share |",
        "| --- | ---: | ---: |",
    ])
    for tier, info in sorted(ov["model_tier_mix"]["by_tier"].items()):
        lines.append(f"| `{tier}` | {info['count']} | {info['pct']:.1f}% |")

    lines.extend([
        "",
        "| Model | Count | Share |",
        "| --- | ---: | ---: |",
    ])
    for model, info in sorted(ov["model_tier_mix"]["by_model"].items()):
        lines.append(f"| `{model}` | {info['count']} | {info['pct']:.1f}% |")

    # Per-Role Scorecards.
    scorecards = report.get("role_scorecards") or {}
    rec_overrides = report.get("recommended_role_overrides") or {}
    lines.extend([
        "",
        "## Per-Role Scorecards",
        "",
        "| Role | N (Term) | Success | Dur (Med / P90) | Steps (Mean) | Comp. (Mean) | Cost (Total / Mean) | Tokens (Total) | Conf. | Rec. Tier |",
        "| --- | ---: | ---: | --- | ---: | ---: | --- | ---: | --- | --- |",
    ])
    if scorecards:
        for rname, sc in sorted(scorecards.items()):
            sr = f"{sc['success_rate'] * 100:.1f}%" if sc.get("success_rate") is not None else "N/A"
            dur = sc.get("duration_seconds") or {}
            if dur.get("recorded", 0) > 0:
                dur_txt = f"{_fmt_duration(dur.get('median'))} / {_fmt_duration(dur.get('p90'))}"
            else:
                dur_txt = "N/A"
            st = sc.get("steps") or {}
            st_txt = f"{st['mean']:.1f}" if st.get("recorded", 0) > 0 and st.get("mean") is not None else "N/A"
            cp = sc.get("compactions") or {}
            cp_txt = f"{cp['mean']:.2f}" if cp.get("recorded", 0) > 0 and cp.get("mean") is not None else "N/A"
            cu = sc.get("cost_usd") or {}
            if cu.get("recorded", 0) > 0 and cu.get("total") is not None:
                cu_txt = f"${cu['total']:.4f} / ${cu['mean']:.4f}"
            else:
                cu_txt = "N/A"
            tk = sc.get("tokens") or {}
            tk_txt = str(tk["total"]) if tk.get("recorded", 0) > 0 and tk.get("total") is not None else "N/A"
            rec_tier = f"`{sc['recommended_tier']}`" if sc.get("recommended_tier") else "N/A"
            lines.append(
                f"| `{rname}` | {sc['sample_size']} ({sc['terminal_count']}) | {sr} | {dur_txt} | "
                f"{st_txt} | {cp_txt} | {cu_txt} | {tk_txt} | `{sc['confidence']}` | {rec_tier} |"
            )
    else:
        lines.append("| *(no role records)* | 0 (0) | N/A | N/A | N/A | N/A | N/A | N/A | `none` | N/A |")

    if rec_overrides:
        ov_map = rec_overrides.get("role_overrides") or {}
        skipped = rec_overrides.get("skipped_low_confidence") or []
        lines.append("")
        lines.append(
            f"- **Recommended `models.role_overrides`** (`min_samples={rec_overrides.get('min_samples', DEFAULT_MIN_SAMPLES)}`): "
            f"`{json.dumps(ov_map, sort_keys=True)}`"
        )
        if skipped:
            lines.append(f"- **Skipped (low confidence):** {', '.join(f'`{r}`' for r in skipped)}")

    # Recommendations.
    lines.extend([
        "",
        "## Top RSI Bottleneck Recommendations",
        "",
    ])
    for idx, rec in enumerate(report["recommendations"], start=1):
        lines.append(f"{idx}. **[{rec['priority']}] ({rec['category']})** {rec['finding']} — *Action:* {rec['action']}")

    # Parent-CID Integrity Alerts.
    anomalies = report.get("parent_cid_anomalies") or []
    lines.extend([
        "",
        "## Parent-CID Integrity Alerts",
        "",
    ])
    if anomalies:
        lines.extend([
            "| Slot / CID | Wave | Level | Parent CID | Kind | Suggested Parent | Edit Dist |",
            "| --- | --- | --- | --- | --- | --- | ---: |",
        ])
        for an in anomalies:
            lbl = an.get("slot") or str(an.get("conversation_id") or "")[:8]
            sugg = f"`{an['suggested_parent_cid']}`" if an.get("suggested_parent_cid") else "N/A"
            ed = str(an["edit_distance"]) if an.get("edit_distance") is not None else "N/A"
            lines.append(
                f"| `{lbl}` | `{an.get('wave') or 'root'}` | `{an.get('level') or '?'}` | "
                f"`{an.get('parent_conversation_id')}` | `{an.get('kind')}` | {sugg} | {ed} |"
            )
    else:
        lines.append("- None detected (all non-L0 parent references resolve).")

    # 4-Tier ASCII Hierarchy Tree.
    lines.extend([
        "",
        "## 4-Tier Hierarchy Tree",
        "",
        "```text",
        render_ascii_tree(report.get("shifts") or []),
        "```",
    ])

    if disc["warnings"]:
        lines.extend(["", "## Warnings", ""])
        for w in disc["warnings"]:
            lines.append(f"- `{w}`")

    lines.append("")
    return "\n".join(lines)


def render_text(report: dict[str, Any]) -> str:
    """Render structured RSI telemetry report as concise plain text."""
    disc = report["discovery"]
    ov = report["overall"]
    ov_dt = ov.get("depth_telemetry") or {}
    waves = report.get("waves") or {}
    wave_deltas = report.get("wave_deltas") or []
    anomalies = report.get("parent_cid_anomalies") or []
    cpvs = f"{ov_dt['cost_per_verified_slice']:.2f}" if ov_dt.get("cost_per_verified_slice") is not None else "N/A"

    lines: list[str] = [
        f"Fractalpus RSI Telemetry Report ({report['ops_dir_name']})",
        f"Generated (UTC): {report['generated_utc']}",
        f"Unique Conversations: {disc['unique_conversations']} | Completed DONE: {ov['completed_done_count']} | Warnings: {len(disc['warnings'])}",
        (
            f"Coverage: backfill={disc.get('backfill_coverage_pct', 0.0):.1f}% "
            f"({disc.get('transcript_found_count', 0)}/{disc['unique_conversations']} found, "
            f"{disc.get('transcript_backfilled_count', 0)} backfilled) | "
            f"telemetry={disc.get('telemetry_coverage_pct', 0.0):.1f}%"
        ),
        (
            f"KPIs: max_tree_depth={ov_dt.get('max_tree_depth', 0)} | "
            f"l3_utilization_pct={ov_dt.get('l3_utilization_pct', 0.0):.1f}% | "
            f"verifier_separation_rate={ov_dt.get('verifier_separation_rate', 0.0):.1f}% | "
            f"cost_per_verified_slice={cpvs}"
        ),
        "",
        "Waves:",
    ]
    if waves:
        for wname in sorted(waves, key=_natural_wave_key):
            wm = waves[wname]
            dt = wm.get("depth_telemetry") or {}
            lines.append(
                f"  - {wname}: convs={wm['conversations_total']} done={wm['completed_done_count']} "
                f"max_depth={dt.get('max_tree_depth', 0)} l3_util={dt.get('l3_utilization_pct', 0.0):.1f}% "
                f"verifier_sep={dt.get('verifier_separation_rate', 0.0):.1f}%"
            )
    else:
        lines.append("  (none)")

    if wave_deltas:
        lines.extend(["", "Wave Deltas:"])
        for wd in wave_deltas:
            dl3 = f"{wd['delta_l3_utilization_pct']:+.1f}pp" if _is_number(wd.get("delta_l3_utilization_pct")) else "N/A"
            dvs = f"{wd['delta_verifier_separation_rate']:+.1f}pp" if _is_number(wd.get("delta_verifier_separation_rate")) else "N/A"
            dcp = f"{wd['delta_cost_per_verified_slice']:+.4f}" if _is_number(wd.get("delta_cost_per_verified_slice")) else "N/A"
            lines.append(
                f"  - {wd['from_wave']} -> {wd['to_wave']}: dL3={dl3} dVerSep={dvs} "
                f"dCost={dcp} dConvs={wd['delta_conversations_total']:+d} dDepth={wd['delta_max_tree_depth']:+d}"
            )

    mast_overall = report.get("mast_failure_buckets") or ov_dt.get("mast_failure_buckets") or {}
    if mast_overall:
        lines.extend(["", f"MAST Failure Buckets: {json.dumps(mast_overall, sort_keys=True)}"])

    lines.extend(["", f"Parent-CID Anomalies ({len(anomalies)}):"])
    if anomalies:
        for an in anomalies:
            lbl = an.get("slot") or str(an.get("conversation_id") or "")[:8]
            extra = (
                f" -> suggest {an['suggested_parent_cid']} (dist={an['edit_distance']})"
                if an.get("suggested_parent_cid")
                else ""
            )
            lines.append(f"  - [{an['kind']}] {lbl} ({an.get('wave')}) parent={an['parent_conversation_id']}{extra}")
    else:
        lines.append("  (none)")

    lines.extend(["", "Recommendations:"])
    for idx, rec in enumerate(report.get("recommendations") or [], start=1):
        lines.append(f"  {idx}. [{rec['priority']}] ({rec['category']}) {rec['finding']}")

    lines.extend(["", "Hierarchy Tree:", render_ascii_tree(report.get("shifts") or []), ""])
    return "\n".join(lines)


def _format_compact_summary(report: dict[str, Any]) -> dict[str, Any]:
    disc = report.get("discovery") or {}
    ov = report.get("overall") or {}
    dt = ov.get("depth_telemetry") or {}
    return {
        "ops_dir_name": report.get("ops_dir_name"),
        "generated_utc": report.get("generated_utc"),
        "unique_conversations": disc.get("unique_conversations", 0),
        "completed_done_count": ov.get("completed_done_count", 0),
        "wave_count": len(report.get("waves") or {}),
        "max_tree_depth": dt.get("max_tree_depth", 0),
        "l3_utilization_pct": dt.get("l3_utilization_pct"),
        "verifier_separation_rate": dt.get("verifier_separation_rate"),
        "cost_per_verified_slice": dt.get("cost_per_verified_slice"),
        "backfill_coverage_pct": disc.get("backfill_coverage_pct"),
        "telemetry_coverage_pct": disc.get("telemetry_coverage_pct"),
        "cycles_detected": dt.get("cycles_detected", 0),
        "anomalies_count": len(report.get("parent_cid_anomalies") or []),
        "recommendations_count": len(report.get("recommendations") or []),
        "mast_failure_bucket_count": len(report.get("mast_failure_buckets") or {}),
        "role_overrides_count": len((report.get("recommended_role_overrides") or {}).get("role_overrides") or {}),
    }
