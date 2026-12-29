"""ANSI terminal TUI renderer for ``fractalpus ui --tui``."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.mission_control.data import collect_snapshot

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
    root = str(snapshot.get("repo_root") or "")
    lines.append(f"{title}  {_paint(ts, _DIM, use_color=use_color)}")
    lines.append(_paint(f"repo: {root}", _DIM, use_color=use_color))
    lines.append(_paint("=" * 72, _CYAN, use_color=use_color))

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

    # 2. Cost Arbitrage Meter
    cost = snapshot.get("cost") or {}
    lines.append("")
    lines.append(_paint("[Cost Arbitrage Meter]", f"{_BOLD}{_CYAN}", use_color=use_color))
    if not cost.get("observed"):
        reason = str(cost.get("reason") or "not observed")
        lines.append(_paint(f"  not observed: {reason}", _YELLOW, use_color=use_color))
    else:
        totals = cost.get("totals") or {}
        if totals:
            for k, v in list(totals.items())[:6]:
                lines.append(f"  {k}: {v}")
        else:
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
            lines.append(f"  #{pr.get('number')} [{_paint(st, st_col, use_color=use_color)}] {str(pr.get('title') or '')[:52]}")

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

    # 6. Ghost Hands Status
    gh = snapshot.get("ghost_hands") or {}
    gh_state = str(gh.get("state") or "unknown")
    gh_col = _RED if gh.get("kill_switch") else (_GREEN if gh.get("enabled") else _YELLOW)
    lines.append("")
    lines.append(
        f"{_paint('[Ghost Hands]', f'{_BOLD}{_CYAN}', use_color=use_color)}  "
        f"state={_paint(gh_state, gh_col, use_color=use_color)}  "
        f"kill_switch={bool(gh.get('kill_switch'))}  "
        f"captures={gh.get('local_capture_count', 0)}"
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
