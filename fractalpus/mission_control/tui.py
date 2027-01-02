"""ANSI terminal TUI renderer for ``fractalpus ui --tui``."""

from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.humanizer.mission_control_narrator import (
    format_goose_mode_cards,
    strip_ansi_escapes,
)
from fractalpus.mission_control.action_dispatcher import (
    ActionResult,
    CockpitActionDispatcher,
    format_action_shortcuts_bar,
    resolve_action_shortcut,
)
from fractalpus.mission_control.data import (
    collect_plain_english_summary,
    collect_snapshot,
)

_RESET = "\x1b[0m"
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_CYAN = "\x1b[36m"
_GREEN = "\x1b[32m"
_YELLOW = "\x1b[33m"
_RED = "\x1b[31m"


def _paint(text: str, code: str, *, use_color: bool) -> str:
    if not use_color:
        return text
    return f"{code}{text}{_RESET}"


def render_tui(snapshot: dict[str, Any], *, use_color: bool = True) -> str:
    """Render a crisp ANSI-colored Mission Control dashboard string."""
    lines: list[str] = []
    title = _paint("FRACTALPUS MISSION CONTROL", f"{_BOLD}{_CYAN}", use_color=use_color)
    ts = str(snapshot.get("generated_utc") or "")
    freshness = snapshot.get("freshness")
    freshness_label = ""
    if isinstance(freshness, str) and freshness.strip():
        freshness_label = freshness.strip()
    elif isinstance(freshness, dict):
        parts: list[str] = []
        f_status = str(freshness.get("status") or "").strip()
        if f_status:
            parts.append(f_status)
        f_age = freshness.get("age_s")
        if f_age is not None and f_age != "":
            parts.append(f"age={f_age}s")
        freshness_label = " ".join(parts)
    header_meta = f"{ts}  [{freshness_label}]" if freshness_label else ts
    root = str(snapshot.get("repo_root") or "")
    lines.append(f"{title}  {_paint(header_meta, _DIM, use_color=use_color)}")
    lines.append(_paint(f"repo: {root}", _DIM, use_color=use_color))
    lines.append(_paint("=" * 72, _CYAN, use_color=use_color))

    # 0. Goose Mode Plain-English Summary (shared narrator with Web HTML)
    goose_cards = format_goose_mode_cards(snapshot)
    lines.append(_paint("[Goose Mode Summary]", f"{_BOLD}{_CYAN}", use_color=use_color))
    for gcard in goose_cards:
        g_col = _GREEN if gcard.status == "ok" else (_RED if gcard.status == "err" else _YELLOW)
        lines.append(
            f"  {_paint(gcard.title, _BOLD, use_color=use_color)} "
            f"[{_paint(gcard.status, g_col, use_color=use_color)}]: {gcard.summary}"
        )
        lines.append(
            _paint(
                f"    X-Ray: sha={gcard.xray.get('sha', 'unrecorded')}  "
                f"exit_code={gcard.xray.get('exit_code', 'unrecorded')}  "
                f"receipt_path={gcard.xray.get('receipt_path', 'unrecorded')}",
                _DIM,
                use_color=use_color,
            )
        )
    lines.append(
        _paint(
            format_action_shortcuts_bar(),
            _DIM,
            use_color=use_color,
        )
    )
    lines.append("")

    # 1. Swarm / Fleet Hierarchy
    swarm = snapshot.get("swarm") or {}
    counts = swarm.get("counts") or {}
    header = _paint("[Fleet Hierarchy L0->L3]", f"{_BOLD}{_CYAN}", use_color=use_color)
    tier_line = "  ".join(f"{lvl}:{counts.get(lvl, 0)}" for lvl in ("L0", "L1", "L2", "L3"))
    lines.append(f"{header}  total={swarm.get('total_agents', 0)}  ({tier_line})")
    if not swarm.get("observed"):
        lines.append(_paint("  not observed (.ops/bus absent)", _DIM, use_color=use_color))
    else:
        hierarchy = swarm.get("hierarchy") or {}
        shown = 0
        for lvl in ("L0", "L1", "L2", "L3"):
            for agent in (hierarchy.get(lvl) or [])[:6]:
                st = str(agent.get("status") or "unknown")
                st_col = _GREEN if st in {"active", "running"} else (_RED if st in {"error", "blocked"} else _YELLOW)
                lines.append(f"  [{lvl}] {agent.get('title') or agent.get('role')}  {_paint(st, st_col, use_color=use_color)}")
                shown += 1
        if shown == 0:
            lines.append(_paint("  no active agents registered", _DIM, use_color=use_color))

    # 1b. 3-Substrate Topology
    substrates = snapshot.get("substrates") or {}
    if substrates:
        lines.append("")
        lines.append(_paint("[3-Substrate Topology]", f"{_BOLD}{_CYAN}", use_color=use_color))
        ag = substrates.get("antigravity") or {}
        ag_counts = ag.get("counts") or {}
        ag_tiers = " ".join(f"{lvl}:{ag_counts.get(lvl, 0)}" for lvl in ("L0", "L1", "L2", "L3"))
        lines.append(
            f"  Antigravity: observed={bool(ag.get('observed'))}  "
            f"total={ag.get('total_agents', 0)}  ({ag_tiers})"
        )
        ca = substrates.get("codex_astra") or {}
        lines.append(
            f"  Codex Astra Sniper Pool: observed={bool(ca.get('observed'))}  "
            f"active={ca.get('active_count', 0)}  recent={ca.get('recent_count', 0)}"
        )
        for sniper in (ca.get("snipers") or [])[:4]:
            st = str(sniper.get("status") or "unknown")
            verdict = f" verdict={sniper['verdict']}" if sniper.get("verdict") else ""
            lines.append(f"    - {sniper.get('id')} [{st}]{verdict}")
        or_sq = substrates.get("openrouter_squad") or {}
        models_list = or_sq.get("models") or []
        models_str = ", ".join(str(m) for m in models_list[:3]) if models_list else "none"
        lines.append(
            f"  OpenRouter :floor Squad: observed={bool(or_sq.get('observed'))}  "
            f"runs={or_sq.get('run_count', 0)}  minds={or_sq.get('mind_count', 0)}  "
            f"cache_hit_rate={or_sq.get('cache_hit_rate', 0.0)}  "
            f"spend_usd={or_sq.get('spend_usd', 0.0)}  models={models_str}"
        )

    # 2. Cost Arbitrage Meter
    cost = snapshot.get("cost") or {}
    lines.append("")
    lines.append(_paint("[Cost Arbitrage Meter]", f"{_BOLD}{_CYAN}", use_color=use_color))
    if not cost.get("observed"):
        reason = str(cost.get("reason") or "not observed")
        lines.append(_paint(f"  not observed: {reason}", _YELLOW, use_color=use_color))
    else:
        totals = cost.get("totals") or {}
        featured_keys = (
            "usd_saved",
            "cache_hit_rate",
            "jev_calls",
            "s0_blood_zero_cost_calls",
        )
        shown_cost = False
        for k in featured_keys:
            if k in totals:
                lines.append(f"  {k}: {totals[k]}")
                shown_cost = True
        jev_chain = cost.get("jev_chain") or totals.get("jev_chain")
        if jev_chain is not None:
            if isinstance(jev_chain, dict):
                chain_status = jev_chain.get("status") or ("valid" if jev_chain.get("valid") else "unknown")
                lines.append(f"  jev_chain: {chain_status}")
            else:
                lines.append(f"  jev_chain: {jev_chain}")
            shown_cost = True
        if totals:
            for k, v in list(totals.items())[:8]:
                if k not in featured_keys and k != "jev_chain":
                    lines.append(f"  {k}: {v}")
                    shown_cost = True
        if not shown_cost:
            lines.append(_paint("  observed (no records yet)", _DIM, use_color=use_color))

    # 3. Open PRs & CI
    prs_ci = snapshot.get("prs_ci") or {}
    prs = prs_ci.get("prs") or []
    lines.append("")
    lines.append(f"{_paint('[Open PRs & CI]', f'{_BOLD}{_CYAN}', use_color=use_color)}  count={len(prs)}")
    if not prs_ci.get("observed"):
        lines.append(_paint(f"  not observed: {prs_ci.get('reason') or 'unavailable'}", _DIM, use_color=use_color))
    elif not prs:
        lines.append(_paint("  no open PRs", _DIM, use_color=use_color))
    else:
        for pr in prs[:8]:
            st = str(pr.get("ci_status") or "none")
            st_col = _GREEN if st == "passing" else (_RED if st == "failing" else _YELLOW)
            lines.append(
                f"  #{pr.get('number')} [{_paint(st, st_col, use_color=use_color)}] "
                f"{strip_ansi_escapes(str(pr.get('title') or ''))[:52]}"
            )

    # 4. Decisions & Handoffs
    decisions = snapshot.get("decisions") or {}
    handoffs = snapshot.get("handoffs") or {}
    dec_items = decisions.get("items") or []
    h_items = handoffs.get("items") or []
    lines.append("")
    lines.append(
        f"{_paint('[Decisions & Handoffs]', f'{_BOLD}{_CYAN}', use_color=use_color)}  "
        f"decisions={len(dec_items)}  handoffs={len(h_items)}"
    )
    if not dec_items and not h_items:
        lines.append(_paint("  none pending", _DIM, use_color=use_color))
    for d in dec_items[:5]:
        lines.append(f"  [DECISION] {str(d.get('text') or d.get('note') or d.get('id') or '')[:60]}")
    for h in h_items[:5]:
        lines.append(f"  [HANDOFF]  {h.get('file')}: {str(h.get('summary') or h.get('status') or '')[:52]}")

    # 5. SmartScripts Catalog
    ss = snapshot.get("smartscripts") or {}
    packs = ss.get("packs") or []
    lines.append("")
    lines.append(f"{_paint('[SmartScripts Catalog]', f'{_BOLD}{_CYAN}', use_color=use_color)}  packs={len(packs)}")
    if not packs:
        lines.append(_paint(f"  {ss.get('reason') or 'none discovered'}", _DIM, use_color=use_color))
    else:
        names = ", ".join(str(p.get("id") or "") for p in packs[:8])
        suffix = f" (+{len(packs) - 8} more)" if len(packs) > 8 else ""
        lines.append(f"  {names}{suffix}")

    # 5b. 3-Gear SmartScript Provenance
    raw_prov = snapshot.get("smartscript_provenance")
    if raw_prov is None:
        raw_prov = ss.get("provenance") if isinstance(ss, dict) else None
    if raw_prov is None:
        raw_prov = ss.get("recent_runs") if isinstance(ss, dict) else None
    if isinstance(raw_prov, dict):
        prov_entries = (
            raw_prov.get("entries")
            or raw_prov.get("runs")
            or raw_prov.get("items")
            or []
        )
    elif isinstance(raw_prov, list):
        prov_entries = raw_prov
    else:
        prov_entries = []
    if not isinstance(prov_entries, list):
        prov_entries = []
    lines.append("")
    lines.append(
        f"{_paint('[3-Gear SmartScript Provenance]', f'{_BOLD}{_CYAN}', use_color=use_color)}  "
        f"count={len(prov_entries)}"
    )
    if not prov_entries:
        lines.append(_paint("  none recorded", _DIM, use_color=use_color))
    else:
        for entry in prov_entries[:8]:
            if not isinstance(entry, dict):
                continue
            gear = str(entry.get("gear") or entry.get("tier") or "-").strip()
            script_name = str(
                entry.get("script")
                or entry.get("script_name")
                or entry.get("id")
                or entry.get("name")
                or "unknown"
            ).strip()
            result = str(
                entry.get("status")
                or entry.get("last_result")
                or entry.get("result")
                or "unknown"
            ).strip()
            res_low = result.lower()
            res_col = (
                _GREEN
                if res_low in {"ok", "pass", "passed", "success", "succeeded", "completed"}
                else (_RED if res_low in {"error", "fail", "failed", "blocked"} else _YELLOW)
            )
            lines.append(
                f"  [{gear}] {script_name}  {_paint(result, res_col, use_color=use_color)}"
            )

    # 6. Ghost Hands Status & PiP Mosaic Leases
    gh = snapshot.get("ghost_hands") or {}
    gh_state = str(gh.get("state") or "unknown")
    gh_col = _RED if gh.get("kill_switch") else (_GREEN if gh.get("enabled") else _YELLOW)
    leases = gh.get("leases") or []
    lines.append("")
    lines.append(
        f"{_paint('[Ghost Hands]', f'{_BOLD}{_CYAN}', use_color=use_color)}  "
        f"state={_paint(gh_state, gh_col, use_color=use_color)}  "
        f"kill_switch={bool(gh.get('kill_switch'))}  "
        f"leases={gh.get('active_lease_count', len(leases))}  "
        f"captures={gh.get('local_capture_count', 0)}"
    )
    if leases:
        for lease in leases[:6]:
            tier_b = "TIER-B-PAUSED" if lease.get("tier_b_paused") else "autonomous"
            ctrl = str(lease.get("take_control_status") or tier_b)
            watch = str(lease.get("watch_url") or "") if lease.get("watch_url_safe") else ""
            watch_part = f"  watch={watch}" if watch else ""
            lines.append(
                f"  - {lease.get('lease_id')}  surface={lease.get('surface') or 'browser'}  "
                f"hdesk={lease.get('hdesk_name') or '-'}  tab={lease.get('tab_group_id') or '-'}  "
                f"[{tier_b} | {ctrl}]{watch_part}"
            )

    # 6b. Concurrent Real-Computer Runs
    raw_cr = snapshot.get("computer_runs")
    if raw_cr is None and isinstance(gh, dict):
        raw_cr = gh.get("computer_runs")
    cr_dict = raw_cr if isinstance(raw_cr, dict) else {}
    if isinstance(raw_cr, dict):
        cr_runs = raw_cr.get("runs") or raw_cr.get("items") or []
    elif isinstance(raw_cr, list):
        cr_runs = raw_cr
    else:
        cr_runs = []
    if not isinstance(cr_runs, list):
        cr_runs = []

    read_share_obj = snapshot.get("read_share") if isinstance(snapshot.get("read_share"), dict) else {}
    read_share_hit_rate = snapshot.get("read_share_hit_rate")
    if read_share_hit_rate is None:
        read_share_hit_rate = read_share_obj.get("hit_rate")
    if read_share_hit_rate is None:
        read_share_hit_rate = cr_dict.get("read_share_hit_rate")

    hub_obj = snapshot.get("hub") if isinstance(snapshot.get("hub"), dict) else {}
    hub_status = snapshot.get("hub_status")
    if hub_status is None:
        hub_status = hub_obj.get("status")
    if hub_status is None:
        hub_status = cr_dict.get("hub_status")

    cr_meta_parts = [f"count={len(cr_runs)}"]
    if read_share_hit_rate is not None and read_share_hit_rate != "":
        cr_meta_parts.append(f"read_share_hit_rate={read_share_hit_rate}")
    if hub_status is not None and str(hub_status).strip() != "":
        cr_meta_parts.append(f"hub_status={hub_status}")
    lines.append("")
    lines.append(
        f"{_paint('[Concurrent Real-Computer Runs]', f'{_BOLD}{_CYAN}', use_color=use_color)}  "
        + "  ".join(cr_meta_parts)
    )
    if not cr_runs:
        lines.append(_paint("  none active", _DIM, use_color=use_color))
    else:
        for run in cr_runs[:8]:
            if not isinstance(run, dict):
                continue
            run_id = str(
                run.get("run_id")
                or run.get("seat_id")
                or run.get("lease_id")
                or run.get("id")
                or "unknown"
            ).strip()
            desktop = str(
                run.get("desktop")
                or run.get("hdesk_name")
                or run.get("hdesk")
                or "-"
            ).strip()
            st = str(run.get("status") or run.get("state") or "unknown").strip()
            st_low = st.lower()
            st_col = (
                _GREEN
                if st_low in {"active", "running", "healthy", "ok"}
                else (_RED if st_low in {"error", "failed", "blocked"} else _YELLOW)
            )
            lane = str(
                run.get("lane")
                or run.get("active_lane")
                or run.get("surface")
                or "-"
            ).strip()
            lines.append(
                f"  - {run_id}  desktop={desktop}  "
                f"status={_paint(st, st_col, use_color=use_color)}  lane={lane}"
            )

    # 7. Worktrees
    wt = snapshot.get("worktrees") or {}
    wt_items = wt.get("worktrees") or []
    lines.append("")
    lines.append(f"{_paint('[Worktrees]', f'{_BOLD}{_CYAN}', use_color=use_color)}  count={len(wt_items)}")
    if not wt_items:
        lines.append(_paint(f"  {wt.get('reason') or 'none'}", _DIM, use_color=use_color))
    else:
        for item in wt_items[:8]:
            branch = item.get("branch") or ("detached" if item.get("detached") else "bare")
            lines.append(f"  {item.get('head') or '--------'}  {branch}  {item.get('path') or ''}")
        if len(wt_items) > 8:
            lines.append(_paint(f"  ... +{len(wt_items) - 8} more worktrees", _DIM, use_color=use_color))

    return "\n".join(lines) + "\n"


_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_LANE_TAG_RE = re.compile(r"\[L[0-3][^\]]*\]")
_SLOT_TOKEN_RE = re.compile(r"\b(?:sniper|l[0-3])_[a-zA-Z0-9_-]+\b", re.IGNORECASE)
_TICKET_NUM_RE = re.compile(r"#\d+\b")
_WIN_PATH_RE = re.compile(r"[A-Za-z]:\\[^\s,;)]+")
_UNIX_PATH_RE = re.compile(r"/(?:Users|home|tmp|var|opt)/[^\s,;)]+")
_SITE_PKG_RE = re.compile(r"\S*site-packages\S*", re.IGNORECASE)
_INTERNAL_KV_RE = re.compile(r"\b(?:cid|slot)=[^\s,;)]+", re.IGNORECASE)
_INTERNAL_PHRASES_RE = re.compile(r"\b(?:conflict[-_ ]?cone|MAST[-_ ]?tagged)\b", re.IGNORECASE)
_INTERNAL_FIELDS_RE = re.compile(
    r"\b(?:plugin_root|schema_version|legacy_org_config|tick_latency_ms)\b"
)
_INTERNAL_ACRONYMS_RE = re.compile(r"\b(?:CID|PCP|BAI|MAST|S0|S1|S2)\b")
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def _sanitize_plain_english(text: str) -> str:
    """Strip internal IDs, acronyms, ticket soup, and filesystem paths."""
    cleaned = str(text or "")
    cleaned = _UUID_RE.sub("", cleaned)
    cleaned = _INTERNAL_KV_RE.sub("", cleaned)
    cleaned = _INTERNAL_PHRASES_RE.sub("", cleaned)
    cleaned = _LANE_TAG_RE.sub("", cleaned)
    cleaned = _SLOT_TOKEN_RE.sub("", cleaned)
    cleaned = _TICKET_NUM_RE.sub("", cleaned)
    cleaned = _WIN_PATH_RE.sub("", cleaned)
    cleaned = _UNIX_PATH_RE.sub("", cleaned)
    cleaned = _SITE_PKG_RE.sub("", cleaned)
    cleaned = _INTERNAL_FIELDS_RE.sub("", cleaned)
    cleaned = _INTERNAL_ACRONYMS_RE.sub("", cleaned)
    cleaned = _EMPTY_PARENS_RE.sub("", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def render_plain_snapshot(summary: dict[str, Any], *, use_color: bool = False) -> str:
    """Render a warm, plain-English, jargon-free Mission Control snapshot."""
    lines: list[str] = []
    title = _paint("Fractalpus Mission Control", f"{_BOLD}{_CYAN}", use_color=use_color)
    ts = str(summary.get("generated_utc") or "").strip()
    ts_short = ts.replace("T", " ").rstrip("Z") if ts else ""
    if ts_short:
        lines.append(f"{title}  {_paint(f'({ts_short} UTC)', _DIM, use_color=use_color)}")
    else:
        lines.append(title)
    lines.append(_paint("-" * 60, _CYAN, use_color=use_color))

    health_sec = summary.get("autopilot_health") or {}
    health_raw = _sanitize_plain_english(
        str(health_sec.get("summary") or "") if isinstance(health_sec, dict) else ""
    )
    low_health = health_raw.lower()
    if any(tok in low_health for tok in ("stuck", "error", "fail", "blocked", "degraded")):
        verdict = "Attention needed - check the details below."
    elif health_raw and "idle" not in low_health:
        verdict = "Healthy - work is moving smoothly."
    else:
        verdict = "Ready - no blockers detected."
    lines.append(f"{_paint('Health Verdict', f'{_BOLD}{_CYAN}', use_color=use_color)}")
    lines.append(f"  {verdict}")

    sections = (
        ("Backlog Runway", summary.get("backlog_runway") or {}, "No local backlog summary recorded yet."),
        ("Active Waves", summary.get("active_waves") or {}, "No active work waves recorded locally."),
        ("Release Train", summary.get("release_train") or {}, "No release train state recorded yet."),
        ("Autopilot Health", health_sec, "Idle (no heartbeat recorded yet)."),
        ("Cost & Savings ROI", summary.get("cost_savings_roi") or {}, "No cost receipts recorded yet (local checks run at $0)."),
    )
    for label, section, fallback in sections:
        heading = _paint(label, f"{_BOLD}{_CYAN}", use_color=use_color)
        raw_text = str(section.get("summary") or "").strip() if isinstance(section, dict) else ""
        safe_text = _sanitize_plain_english(raw_text) or fallback
        lines.append(f"{heading}")
        lines.append(f"  {safe_text}")

    lines.append(f"{_paint('Next Step', f'{_BOLD}{_CYAN}', use_color=use_color)}")
    lines.append("  Run fractalpus status --tree for lane details or fractalpus doctor to verify setup.")

    return "\n".join(lines) + "\n"


def dispatch_tui_key(
    key: str,
    *,
    repo_root: Path | str,
    session_token: str | None,
    actor: str = "tui-operator",
    target: str = "default",
    reason: str = "",
    dispatcher: CockpitActionDispatcher | None = None,
) -> ActionResult | None:
    """Route a TUI action shortcut key through ``CockpitActionDispatcher``."""
    action = resolve_action_shortcut(key)
    if action is None:
        return None
    active_dispatcher = (
        dispatcher
        if dispatcher is not None
        else CockpitActionDispatcher(
            repo_root,
            expected_token=os.environ.get("FRACTALPUS_COCKPIT_TOKEN", ""),
        )
    )
    return active_dispatcher.dispatch(
        action,
        session_token=session_token,
        actor=actor,
        target=target,
        reason=reason,
    )


def run_snapshot(
    repo_root: Path | str | None = None,
    *,
    use_color: bool | None = None,
) -> int:
    """Render the fast (<2s), $0 local plain-English snapshot and exit 0."""
    color = sys.stdout.isatty() if use_color is None else use_color
    summary = collect_plain_english_summary(repo_root)
    sys.stdout.write(render_plain_snapshot(summary, use_color=color))
    sys.stdout.flush()
    return 0


def run_tui(
    repo_root: Path | str | None = None,
    *,
    once: bool = False,
    interval_s: float = 2.0,
    include_prs: bool = True,
    use_color: bool | None = None,
) -> int:
    """Run the ANSI TUI dashboard once or in a refresh loop until Ctrl-C."""
    color = sys.stdout.isatty() if use_color is None else use_color
    if once:
        snap = collect_snapshot(repo_root, include_prs=include_prs)
        sys.stdout.write(render_tui(snap, use_color=color))
        sys.stdout.flush()
        return 0
    delay = max(0.5, float(interval_s))
    try:
        while True:
            snap = collect_snapshot(repo_root, include_prs=include_prs)
            if sys.stdout.isatty():
                sys.stdout.write("\x1b[2J\x1b[H")
            sys.stdout.write(render_tui(snap, use_color=color))
            sys.stdout.flush()
            time.sleep(delay)
    except KeyboardInterrupt:
        return 0
