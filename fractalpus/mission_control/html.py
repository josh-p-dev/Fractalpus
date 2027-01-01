"""100% self-contained dark-mode HTML5 dashboard for Fractalpus Mission Control.

ZERO external CDNs, fonts, stylesheets, or scripts. All CSS and JS are inline.
"""

from __future__ import annotations

import html
import json
from typing import Any

from fractalpus.humanizer.mission_control_narrator import format_goose_mode_cards
from fractalpus.mission_control.multi_repo_cockpit import build_multi_repo_goose_cards


def _render_multi_repo_fleet_strip_html(snapshot: dict[str, Any] | None) -> str:
    """Render escaped plain-English multi-repo fleet health cards with X-Ray drawers."""
    if not isinstance(snapshot, dict):
        return ""
    mr_snap: dict[str, Any] | None = None
    if isinstance(snapshot.get("multi_repo_cockpit"), dict):
        mr_snap = snapshot["multi_repo_cockpit"]
    elif isinstance(snapshot.get("repos"), list):
        mr_snap = snapshot
    if mr_snap is None:
        return ""

    raw_cards = mr_snap.get("goose_cards")
    cards = raw_cards if isinstance(raw_cards, list) and raw_cards else build_multi_repo_goose_cards(mr_snap)
    if not cards:
        return ""

    parts: list[str] = [
        '<section class="card" id="multi-repo-fleet-strip" style="grid-column: 1 / -1;">',
        '  <h2>Multi-Repo Fleet Health <span class="badge ok">plain-english</span></h2>',
        '  <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;">',
    ]
    for card in cards:
        if not isinstance(card, dict):
            continue
        title = html.escape(str(card.get("title") or "Workspace"), quote=True)
        summary = html.escape(str(card.get("summary") or ""), quote=True)
        status = html.escape(str(card.get("status") or "info"), quote=True)
        card_id = html.escape(str(card.get("card_id") or "repo"), quote=True)
        xray = card.get("xray") if isinstance(card.get("xray"), dict) else {}
        xray_sha = html.escape(str(xray.get("sha", "unrecorded")), quote=True)
        xray_exit = html.escape(str(xray.get("exit_code", "unrecorded")), quote=True)
        xray_path = html.escape(str(xray.get("receipt_path", "unrecorded")), quote=True)
        xray_json = html.escape(json.dumps(xray.get("raw", {}), indent=2, default=str), quote=True)
        parts.append(
            f'    <article class="item goose-card" data-card-id="{card_id}">'
            f'      <div class="item-title"><span>{title}</span><span class="badge {status}">{status}</span></div>'
            f'      <p class="goose-summary" style="margin:6px 0;">{summary}</p>'
            f'      <details class="xray-drawer">'
            f'        <summary>X-Ray Receipt Drawer</summary>'
            f'        <div class="item-sub">sha={xray_sha} | exit_code={xray_exit} | receipt_path={xray_path}</div>'
            f'        <pre style="white-space:pre-wrap;font-size:11px;margin:4px 0 0;">{xray_json}</pre>'
            f'      </details>'
            f'    </article>'
        )
    parts.append("  </div>")
    parts.append("</section>")
    return "\n".join(parts)


def render_multi_repo_cockpit_html(
    snapshot: dict[str, Any] | None,
    *,
    title: str = "Multi-Repo Fleet Health",
) -> str:
    """Render a standalone, self-contained dark-mode HTML5 multi-repo fleet cockpit."""
    safe_title = html.escape(str(title or "Multi-Repo Fleet Health"), quote=True)
    updated_at = html.escape(str((snapshot or {}).get("generated_utc") or "--"), quote=True)
    fleet_strip = _render_multi_repo_fleet_strip_html(snapshot)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{safe_title}</title>
<style>
  :root {{
    --bg: #0b0f14;
    --panel: #131922;
    --panel-alt: #18202c;
    --border: #243041;
    --text: #e6edf3;
    --muted: #8b9bb0;
    --green: #34d399;
    --yellow: #fbbf24;
    --red: #f87171;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 0; background: var(--bg); color: var(--text); font-family: var(--sans); font-size: 14px; line-height: 1.45; }}
  header {{ display: flex; align-items: center; justify-content: space-between; padding: 14px 20px; background: var(--panel); border-bottom: 1px solid var(--border); }}
  header h1 {{ margin: 0; font-size: 18px; font-weight: 600; }}
  main {{ padding: 16px 20px; max-width: 1200px; margin: 0 auto; display: grid; gap: 12px; }}
  .card {{ background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 14px; }}
  .item {{ background: var(--panel-alt); border: 1px solid var(--border); border-radius: 6px; padding: 10px; }}
  .item-title {{ display: flex; justify-content: space-between; align-items: center; font-weight: 600; }}
  .item-sub {{ font-size: 11px; color: var(--muted); font-family: var(--mono); }}
  .badge {{ font-size: 11px; padding: 2px 6px; border-radius: 4px; border: 1px solid var(--border); }}
  .badge.ok {{ color: var(--green); }}
  .badge.warn {{ color: var(--yellow); }}
  .badge.err {{ color: var(--red); }}
</style>
</head>
<body>
<header>
  <h1>{safe_title} <span class="badge ok">local-only</span></h1>
  <span class="item-sub">updated {updated_at}</span>
</header>
<main>
{fleet_strip}
</main>
</body>
</html>
"""


def _render_goose_mode_strip_html(snapshot: dict[str, Any] | None) -> str:
    """Render server-side escaped Goose Mode cards with 1-click controls and X-Ray drawers."""
    cards = format_goose_mode_cards(snapshot or {})
    parts: list[str] = [
        '<section class="card" id="goose-mode-strip" style="grid-column: 1 / -1;">',
        '  <h2>Goose Mode Summary <span class="badge ok">plain-english</span></h2>',
        '  <div id="action-banner" class="item-sub" role="status" aria-live="polite"></div>',
        '  <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:10px;">',
    ]
    for card in cards:
        title = html.escape(card.title)
        summary = html.escape(card.summary)
        status = html.escape(card.status)
        card_id = html.escape(card.card_id)
        xray_sha = html.escape(str(card.xray.get("sha", "unrecorded")))
        xray_exit = html.escape(str(card.xray.get("exit_code", "unrecorded")))
        xray_path = html.escape(str(card.xray.get("receipt_path", "unrecorded")))
        xray_json = html.escape(json.dumps(card.xray.get("raw", {}), indent=2, default=str))
        btn_html = "".join(
            f'<button type="button" class="goose-action-btn" data-action="{html.escape(a["id"])}" '
            f'data-endpoint="{html.escape(a["endpoint"])}" data-card="{card_id}">'
            f'{html.escape(a["label"])}</button>'
            for a in card.actions
        )
        parts.append(
            f'    <article class="item goose-card" data-card-id="{card_id}">'
            f'      <div class="item-title"><span>{title}</span><span class="badge {status}">{status}</span></div>'
            f'      <p class="goose-summary" style="margin:6px 0;">{summary}</p>'
            f'      <div class="goose-actions" style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px;">{btn_html}</div>'
            f'      <details class="xray-drawer">'
            f'        <summary>X-Ray Receipt Drawer</summary>'
            f'        <div class="item-sub">sha={xray_sha} | exit_code={xray_exit} | receipt_path={xray_path}</div>'
            f'        <pre style="white-space:pre-wrap;font-size:11px;margin:4px 0 0;">{xray_json}</pre>'
            f'      </details>'
            f'    </article>'
        )
    parts.append("  </div>")
    parts.append("</section>")
    return "\n".join(parts)


def _safe_json_for_script(value: Any) -> str:
    """Serialize JSON safely for inline ``<script>`` embedding."""
    raw = json.dumps(value, default=str)
    return raw.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def render_dashboard_html(
    *,
    session_token: str = "",
    initial_snapshot: dict[str, Any] | None = None,
) -> str:
    """Render the self-contained dark-mode Mission Control HTML5 document."""
    token_json = _safe_json_for_script(session_token)
    snapshot_json = _safe_json_for_script(initial_snapshot)
    initial_updated_at = html.escape(str((initial_snapshot or {}).get("generated_utc") or "--"))
    goose_strip_html = _render_goose_mode_strip_html(initial_snapshot)
    multi_repo_fleet_strip_html = _render_multi_repo_fleet_strip_html(initial_snapshot)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Cache-Control" content="no-store, no-cache, must-revalidate, max-age=0">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>Fractalpus Mission Control</title>
<style>
  :root {{
    --bg: #0b0f14;
    --panel: #131922;
    --panel-alt: #18202c;
    --border: #243041;
    --text: #e6edf3;
    --muted: #8b9bb0;
    --accent: #38bdf8;
    --green: #34d399;
    --yellow: #fbbf24;
    --red: #f87171;
    --mono: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
    --sans: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 0;
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    font-size: 14px;
    line-height: 1.45;
  }}
  header {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 14px 20px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }}
  header h1 {{
    margin: 0;
    font-size: 18px;
    font-weight: 600;
    letter-spacing: 0.01em;
  }}
  .header-meta {{
    display: flex;
    align-items: center;
    gap: 10px;
    font-family: var(--mono);
    font-size: 12px;
    color: var(--muted);
  }}
  .badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-family: var(--mono);
    border: 1px solid var(--border);
    background: var(--panel-alt);
    color: var(--text);
  }}
  .badge.ok {{ border-color: rgba(52, 211, 153, 0.45); color: var(--green); }}
  .badge.warn {{ border-color: rgba(251, 191, 36, 0.45); color: var(--yellow); }}
  .badge.err {{ border-color: rgba(248, 113, 113, 0.45); color: var(--red); }}
  .badge.info {{ border-color: rgba(56, 189, 248, 0.45); color: var(--accent); }}
  button {{
    background: var(--panel-alt);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 5px 10px;
    font-size: 12px;
    cursor: pointer;
  }}
  button:hover {{ border-color: var(--accent); }}
  main {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(340px, 1fr));
    gap: 14px;
    padding: 16px 20px 32px;
  }}
  .card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 10px;
    min-height: 150px;
  }}
  .card h2 {{
    margin: 0;
    font-size: 13px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--accent);
    display: flex;
    justify-content: space-between;
    align-items: center;
  }}
  .kv-row {{
    display: flex;
    justify-content: space-between;
    gap: 8px;
    padding: 4px 0;
    border-bottom: 1px dashed rgba(36, 48, 65, 0.7);
    font-family: var(--mono);
    font-size: 12px;
  }}
  .kv-row:last-child {{ border-bottom: none; }}
  .list {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 280px;
    overflow-y: auto;
  }}
  .item {{
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 7px 10px;
    font-size: 12px;
  }}
  .item-title {{
    font-weight: 600;
    color: var(--text);
    display: flex;
    justify-content: space-between;
    gap: 8px;
  }}
  .item-sub {{
    color: var(--muted);
    font-family: var(--mono);
    font-size: 11px;
    margin-top: 2px;
    word-break: break-word;
  }}
  .empty {{
    color: var(--muted);
    font-style: italic;
    font-size: 12px;
  }}
  .tier-grid {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    gap: 6px;
  }}
  .tier-box {{
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px;
    text-align: center;
    font-family: var(--mono);
  }}
  .tier-box strong {{
    display: block;
    font-size: 18px;
    color: var(--text);
  }}
  .tier-box span {{
    font-size: 11px;
    color: var(--muted);
  }}
  .pip-strip {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 8px;
    margin-top: 6px;
  }}
  .pip-tile {{
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px 10px;
    font-size: 11px;
    font-family: var(--mono);
  }}
  .pip-tile.paused {{
    border-color: rgba(251, 191, 36, 0.55);
  }}
  .metric-grid {{
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 6px;
    margin-bottom: 6px;
  }}
  .metric-box {{
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px;
    font-family: var(--mono);
  }}
  .metric-box strong {{
    display: block;
    font-size: 15px;
    color: var(--green);
  }}
  .metric-box span {{
    font-size: 10px;
    color: var(--muted);
    text-transform: uppercase;
  }}
</style>
</head>
<body>
<header>
  <h1>Fractalpus Mission Control <span class="badge ok">loopback-only</span></h1>
  <div class="header-meta">
    <span id="conn-badge" class="badge info">live</span>
    <span id="updated-at">{initial_updated_at}</span>
    <button id="refresh-btn" type="button">Refresh</button>
    <button id="pause-btn" type="button">Pause</button>
  </div>
</header>
<main>
{goose_strip_html}
{multi_repo_fleet_strip_html}
  <section class="card" id="card-swarm">
    <h2>Live Fleet Hierarchy (L0→L3) <span class="badge" id="swarm-count">0</span></h2>
    <div class="tier-grid" id="swarm-tiers"></div>
    <div class="list" id="swarm-list"></div>
  </section>

  <section class="card" id="card-substrates">
    <h2>3-Substrate Topology <span class="badge" id="substrates-badge">--</span></h2>
    <div class="list" id="substrates-list"></div>
  </section>

  <section class="card" id="card-cost">
    <h2>Cost Arbitrage Meter <span class="badge" id="cost-badge">--</span></h2>
    <div id="cost-body"></div>
  </section>

  <section class="card" id="card-prs">
    <h2>Open PRs &amp; CI Status <span class="badge" id="prs-count">0</span></h2>
    <div class="list" id="prs-list"></div>
  </section>

  <section class="card" id="card-handoffs">
    <h2>Tier-B Decision Inbox &amp; Handoffs <span class="badge" id="handoff-count">0</span></h2>
    <div class="list" id="handoffs-list"></div>
  </section>

  <section class="card" id="card-smartscripts">
    <h2>SmartScripts Catalog <span class="badge" id="ss-count">0</span></h2>
    <div class="list" id="ss-list"></div>
  </section>

  <section class="card" id="card-ghost">
    <h2>Ghost Hands Live Status <span class="badge" id="gh-badge">--</span></h2>
    <div id="gh-body"></div>
  </section>

  <section class="card" id="card-worktrees">
    <h2>Worktree Status <span class="badge" id="wt-count">0</span></h2>
    <div class="list" id="wt-list"></div>
  </section>

  <section class="card" id="card-computer-runs">
    <h2>Concurrent Real-Computer Runs <span class="badge" id="cr-count">0</span></h2>
    <div id="cr-meta"></div>
    <div class="list" id="cr-list"></div>
  </section>

  <section class="card" id="card-smartscript-provenance">
    <h2>3-Gear SmartScript Provenance <span class="badge" id="ssp-count">0</span></h2>
    <div class="list" id="ssp-list"></div>
  </section>
</main>
<script>
(function () {{
  const SESSION_TOKEN = {token_json};
  const INITIAL_SNAPSHOT = {snapshot_json};
  let paused = false;

  function el(tag, className, text) {{
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }}

  function clear(node) {{
    while (node.firstChild) node.removeChild(node.firstChild);
  }}

  function makeItem(title, badgeText, badgeClass, sub) {{
    const box = el("div", "item");
    const head = el("div", "item-title");
    head.appendChild(el("span", "", title));
    if (badgeText) {{
      head.appendChild(el("span", "badge " + (badgeClass || ""), badgeText));
    }}
    box.appendChild(head);
    if (sub) box.appendChild(el("div", "item-sub", sub));
    return box;
  }}

  function makeKV(k, v) {{
    const row = el("div", "kv-row");
    row.appendChild(el("span", "", k));
    row.appendChild(el("span", "", v));
    return row;
  }}

  function renderSwarm(swarm) {{
    const tiers = document.getElementById("swarm-tiers");
    const list = document.getElementById("swarm-list");
    const count = document.getElementById("swarm-count");
    clear(tiers);
    clear(list);
    const s = swarm || {{}};
    const counts = s.counts || {{}};
    ["L0", "L1", "L2", "L3"].forEach((lvl) => {{
      const b = el("div", "tier-box");
      b.appendChild(el("strong", "", counts[lvl] || 0));
      b.appendChild(el("span", "", lvl));
      tiers.appendChild(b);
    }});
    count.textContent = String(s.total_agents || 0);
    const h = s.hierarchy || {{}};
    let rendered = 0;
    ["L0", "L1", "L2", "L3"].forEach((lvl) => {{
      (h[lvl] || []).forEach((agent) => {{
        rendered += 1;
        const status = agent.status || "unknown";
        const cls = status === "active" || status === "running" ? "ok" : (status === "blocked" || status === "error" ? "err" : "info");
        list.appendChild(
          makeItem(
            "[" + lvl + "] " + (agent.title || agent.role || agent.id),
            status,
            cls,
            (agent.role || "") + (agent.branch ? " | " + agent.branch : "") + (agent.source ? " | " + agent.source : "")
          )
        );
      }});
    }});
    if (!rendered) {{
      list.appendChild(el("div", "empty", s.observed ? "No active agents registered." : "Not observed (.ops/bus not present)."));
    }}
  }}

  function renderSubstrates(substrates) {{
    const list = document.getElementById("substrates-list");
    const badge = document.getElementById("substrates-badge");
    clear(list);
    const s = substrates || {{}};
    const ag = s.antigravity || {{}};
    const ca = s.codex_astra || {{}};
    const orq = s.openrouter_squad || {{}};
    const observedCount = (ag.observed ? 1 : 0) + (ca.observed ? 1 : 0) + (orq.observed ? 1 : 0);
    badge.textContent = observedCount + "/3 live";
    badge.className = "badge " + (observedCount > 0 ? "ok" : "warn");

    const agCounts = ag.counts || {{}};
    list.appendChild(
      makeItem(
        "Antigravity (L0->L3)",
        ag.observed ? (ag.total_agents || 0) + " agents" : "unobserved",
        ag.observed ? "ok" : "warn",
        "L0:" + (agCounts.L0 || 0) + " L1:" + (agCounts.L1 || 0) + " L2:" + (agCounts.L2 || 0) + " L3:" + (agCounts.L3 || 0)
      )
    );

    list.appendChild(
      makeItem(
        "Codex Astra Sniper Pool",
        ca.observed ? (ca.active_count || 0) + " active / " + (ca.recent_count || 0) + " recent" : "unobserved",
        ca.observed ? "ok" : "warn",
        (ca.snipers || []).slice(0, 3).map((x) => x.id + "[" + (x.status || "?") + (x.verdict ? ":" + x.verdict : "") + "]").join(", ") || "No snipers recorded."
      )
    );

    const models = (orq.models || []).slice(0, 3).join(", ");
    list.appendChild(
      makeItem(
        "OpenRouter :floor Squad",
        orq.observed ? (orq.run_count || 0) + " runs / " + (orq.mind_count || 0) + " minds" : "unobserved",
        orq.observed ? "ok" : "warn",
        "cache_hit_rate=" + (orq.cache_hit_rate || 0) + " | spend_usd=" + (orq.spend_usd || 0) + (models ? " | " + models : "")
      )
    );
  }}

  function renderCost(cost) {{
    const body = document.getElementById("cost-body");
    const badge = document.getElementById("cost-badge");
    clear(body);
    const c = cost || {{}};
    if (!c.observed) {{
      badge.textContent = "not observed";
      badge.className = "badge warn";
      body.appendChild(el("div", "empty", c.reason || "Cost telemetry not observed."));
      return;
    }}
    badge.textContent = "live";
    badge.className = "badge ok";
    const totals = c.totals || {{}};
    const featured = [
      ["usd_saved", totals.usd_saved],
      ["cache_hit_rate", totals.cache_hit_rate],
      ["jev_calls", totals.jev_calls],
      ["s0_blood_zero_cost_calls", totals.s0_blood_zero_cost_calls],
    ].filter((pair) => pair[1] !== undefined && pair[1] !== null);
    if (featured.length) {{
      const grid = el("div", "metric-grid");
      featured.forEach((pair) => {{
        const box = el("div", "metric-box");
        box.appendChild(el("strong", "", String(pair[1])));
        box.appendChild(el("span", "", pair[0]));
        grid.appendChild(box);
      }});
      body.appendChild(grid);
    }}
    const jevChain = c.jev_chain !== undefined ? c.jev_chain : totals.jev_chain;
    if (jevChain !== undefined && jevChain !== null) {{
      const chainText = typeof jevChain === "object"
        ? (jevChain.status || (jevChain.valid ? "valid" : "unknown"))
        : String(jevChain);
      body.appendChild(makeKV("jev_chain", chainText));
    }}
    Object.keys(totals).forEach((k) => {{
      if (k === "usd_saved" || k === "cache_hit_rate" || k === "jev_calls" || k === "s0_blood_zero_cost_calls" || k === "jev_chain") return;
      body.appendChild(makeKV(k, JSON.stringify(totals[k])));
    }});
    if (!Object.keys(totals).length && !featured.length) {{
      body.appendChild(el("div", "empty", "No cost records accumulated yet."));
    }}
  }}

  function renderPRs(prsCi) {{
    const list = document.getElementById("prs-list");
    const count = document.getElementById("prs-count");
    clear(list);
    const p = prsCi || {{}};
    const prs = p.prs || [];
    count.textContent = String(prs.length);
    if (!p.observed) {{
      list.appendChild(el("div", "empty", p.reason || "PR/CI status not observed."));
      return;
    }}
    if (!prs.length) {{
      list.appendChild(el("div", "empty", "No open pull requests."));
      return;
    }}
    prs.forEach((pr) => {{
      const st = pr.ci_status || "none";
      const cls = st === "passing" ? "ok" : (st === "failing" ? "err" : (st === "pending" ? "warn" : ""));
      const ch = pr.checks || {{}};
      list.appendChild(
        makeItem(
          "#" + pr.number + " " + (pr.title || ""),
          st,
          cls,
          (pr.branch || "") + " | checks +" + (ch.passed || 0) + " -" + (ch.failed || 0) + " ~" + (ch.pending || 0)
        )
      );
    }});
  }}

  function renderHandoffs(handoffs, decisions) {{
    const list = document.getElementById("handoffs-list");
    const count = document.getElementById("handoff-count");
    clear(list);
    const decItems = (decisions && decisions.items) || [];
    const hItems = (handoffs && handoffs.items) || [];
    count.textContent = String(decItems.length + hItems.length);
    decItems.forEach((d) => {{
      list.appendChild(
        makeItem(
          "[DECISION] " + (d.text || d.note || d.id || "pending"),
          d.priority || "tier-b",
          "warn",
          d.target || ""
        )
      );
    }});
    hItems.forEach((h) => {{
      list.appendChild(
        makeItem(
          "[HANDOFF] " + (h.file || ""),
          h.status || "recorded",
          "info",
          h.summary || h.timestamp || ""
        )
      );
    }});
    if (!decItems.length && !hItems.length) {{
      list.appendChild(el("div", "empty", "No pending decisions or recent handoffs."));
    }}
  }}

  function renderSmartScripts(ss) {{
    const list = document.getElementById("ss-list");
    const count = document.getElementById("ss-count");
    clear(list);
    const packs = (ss && ss.packs) || [];
    count.textContent = String(packs.length);
    if (!packs.length) {{
      list.appendChild(el("div", "empty", (ss && ss.reason) || "No SmartScript packs discovered."));
      return;
    }}
    packs.slice(0, 30).forEach((p) => {{
      list.appendChild(makeItem(p.id || p.name, p.cost_tier || "$0", "ok", "[" + (p.category || "general") + "] " + (p.description || "")));
    }});
  }}

  function renderGhostHands(gh) {{
    const body = document.getElementById("gh-body");
    const badge = document.getElementById("gh-badge");
    clear(body);
    const g = gh || {{}};
    const st = g.state || "unknown";
    badge.textContent = st;
    badge.className = "badge " + (g.kill_switch ? "err" : (g.enabled ? "ok" : "warn"));
    body.appendChild(makeKV("enabled", g.enabled === null || g.enabled === undefined ? "unknown" : String(g.enabled)));
    body.appendChild(makeKV("kill_switch", String(Boolean(g.kill_switch))));
    body.appendChild(makeKV("active_lease_count", String(g.active_lease_count || 0)));
    body.appendChild(makeKV("local_capture_count", String(g.local_capture_count || 0)));
    const leases = g.leases || [];
    if (leases.length) {{
      const strip = el("div", "pip-strip");
      leases.forEach((lease) => {{
        const tile = el("div", "pip-tile" + (lease.tier_b_paused ? " paused" : ""));
        const head = el("div", "item-title");
        head.appendChild(el("span", "", lease.lease_id || "lease"));
        const ctrlText = lease.tier_b_paused ? "TIER-B PAUSED" : (lease.take_control_status || "autonomous");
        head.appendChild(el("span", "badge " + (lease.tier_b_paused ? "warn" : "ok"), ctrlText));
        tile.appendChild(head);
        tile.appendChild(el("div", "item-sub", "surface: " + (lease.surface || "browser")));
        if (lease.hdesk_name) tile.appendChild(el("div", "item-sub", "hdesk: " + lease.hdesk_name));
        if (lease.tab_group_id) tile.appendChild(el("div", "item-sub", "tab_group: " + lease.tab_group_id));
        if (lease.watch_url_safe && lease.watch_url) {{
          tile.appendChild(el("div", "item-sub", "watch: " + lease.watch_url));
        }}
        strip.appendChild(tile);
      }});
      body.appendChild(strip);
    }} else {{
      body.appendChild(el("div", "empty", "No active PiP Mosaic leases."));
    }}
  }}

  function renderWorktrees(wt) {{
    const list = document.getElementById("wt-list");
    const count = document.getElementById("wt-count");
    clear(list);
    const items = (wt && wt.worktrees) || [];
    count.textContent = String(items.length);
    if (!items.length) {{
      list.appendChild(el("div", "empty", (wt && wt.reason) || "No git worktrees found."));
      return;
    }}
    items.forEach((w) => {{
      list.appendChild(
        makeItem(
          w.branch || (w.detached ? "detached" : "bare"),
          w.head || "",
          "info",
          w.path || ""
        )
      );
    }});
  }}

  function renderComputerRuns(snap) {{
    const count = document.getElementById("cr-count");
    const meta = document.getElementById("cr-meta");
    const list = document.getElementById("cr-list");
    clear(meta);
    clear(list);
    const s = snap || {{}};
    const cr = s.computer_runs || (s.ghost_hands && s.ghost_hands.computer_runs);
    const runs = Array.isArray(cr) ? cr : ((cr && Array.isArray(cr.runs)) ? cr.runs : []);
    count.textContent = String(runs.length);

    const hitRate = s.read_share_hit_rate !== undefined
      ? s.read_share_hit_rate
      : ((s.read_share && s.read_share.hit_rate !== undefined)
        ? s.read_share.hit_rate
        : (cr && !Array.isArray(cr) ? cr.read_share_hit_rate : undefined));
    const hubStatus = s.hub_status !== undefined
      ? s.hub_status
      : ((s.hub && s.hub.status !== undefined)
        ? s.hub.status
        : (cr && !Array.isArray(cr) ? cr.hub_status : undefined));

    if (hitRate !== undefined && hitRate !== null && hitRate !== "") {{
      meta.appendChild(el("span", "badge info", "read_share_hit_rate: " + String(hitRate)));
    }}
    if (hubStatus !== undefined && hubStatus !== null && hubStatus !== "") {{
      const hubText = String(hubStatus);
      const hubCls = hubText === "ok" || hubText === "healthy" || hubText === "online" || hubText === "live" ? "ok" : "warn";
      meta.appendChild(el("span", "badge " + hubCls, "hub: " + hubText));
    }}

    if (!runs.length) {{
      list.appendChild(el("div", "empty", "No concurrent real-computer runs recorded."));
      return;
    }}
    runs.forEach((r) => {{
      const item = r || {{}};
      const runId = item.run_id || item.seat_id || item.lease_id || item.id || "run";
      const desktop = item.desktop || item.hdesk_name || item.hdesk || "";
      const status = item.status || item.state || "unknown";
      const lane = item.lane || item.active_lane || item.surface || "";
      const cls = status === "active" || status === "running" || status === "ok" ? "ok" : (status === "error" || status === "failed" || status === "blocked" ? "err" : "info");
      const parts = [];
      if (desktop) parts.push("desktop: " + desktop);
      if (lane) parts.push("lane: " + lane);
      list.appendChild(makeItem(String(runId), String(status), cls, parts.join(" | ")));
    }});
  }}

  function renderSmartScriptProvenance(snap) {{
    const count = document.getElementById("ssp-count");
    const list = document.getElementById("ssp-list");
    clear(list);
    const s = snap || {{}};
    const raw = s.smartscript_provenance
      || (s.smartscripts && (s.smartscripts.provenance || s.smartscripts.recent_runs));
    const entries = Array.isArray(raw)
      ? raw
      : ((raw && Array.isArray(raw.entries)) ? raw.entries : ((raw && Array.isArray(raw.runs)) ? raw.runs : []));
    count.textContent = String(entries.length);

    if (!entries.length) {{
      list.appendChild(el("div", "empty", "No SmartScript provenance entries recorded."));
      return;
    }}
    entries.forEach((entry) => {{
      const item = entry || {{}};
      const gear = String(item.gear || item.tier || "S0");
      const scriptName = item.script || item.script_name || item.id || item.name || "script";
      const result = item.status || item.last_result || item.result || "";
      const gearCls = gear === "S0" ? "ok" : (gear === "S1" ? "info" : (gear === "S2" ? "warn" : ""));
      list.appendChild(makeItem(String(scriptName), gear, gearCls, result ? String(result) : ""));
    }});
  }}

  function renderSnapshot(snap) {{
    if (!snap) return;
    document.getElementById("updated-at").textContent = snap.generated_utc || "";
    renderSwarm(snap.swarm);
    renderSubstrates(snap.substrates);
    renderCost(snap.cost);
    renderPRs(snap.prs_ci);
    renderHandoffs(snap.handoffs, snap.decisions);
    renderSmartScripts(snap.smartscripts);
    renderGhostHands(snap.ghost_hands);
    renderWorktrees(snap.worktrees);
    renderComputerRuns(snap);
    renderSmartScriptProvenance(snap);
  }}

  async function poll() {{
    if (paused) return;
    const badge = document.getElementById("conn-badge");
    try {{
      const headers = SESSION_TOKEN ? {{ "Authorization": "Bearer " + SESSION_TOKEN }} : {{}};
      const resp = await fetch("/api/snapshot", {{ headers, cache: "no-store" }});
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      const data = await resp.json();
      renderSnapshot(data);
      badge.textContent = "live";
      badge.className = "badge ok";
    }} catch (err) {{
      badge.textContent = "error";
      badge.className = "badge err";
    }}
  }}

  document.getElementById("refresh-btn").addEventListener("click", () => {{ paused = false; document.getElementById("pause-btn").textContent = "Pause"; poll(); }});
  document.getElementById("pause-btn").addEventListener("click", () => {{
    paused = !paused;
    document.getElementById("pause-btn").textContent = paused ? "Resume" : "Pause";
    const badge = document.getElementById("conn-badge");
    badge.textContent = paused ? "paused" : "live";
    badge.className = "badge " + (paused ? "warn" : "ok");
  }});

  document.querySelectorAll(".goose-action-btn").forEach((btn) => {{
    btn.addEventListener("click", async () => {{
      const endpoint = btn.getAttribute("data-endpoint");
      const cardId = btn.getAttribute("data-card") || "";
      const action = btn.getAttribute("data-action") || "";
      const banner = document.getElementById("action-banner");
      try {{
        const headers = {{ "Content-Type": "application/json" }};
        if (SESSION_TOKEN) headers["Authorization"] = "Bearer " + SESSION_TOKEN;
        const resp = await fetch(endpoint, {{
          method: "POST",
          headers,
          body: JSON.stringify({{ card_id: cardId, action }}),
        }});
        banner.textContent = resp.ok
          ? "Confirmed: " + btn.textContent + " (" + cardId + ")"
          : "Action failed: HTTP " + resp.status;
      }} catch (err) {{
        banner.textContent = "Action error: " + String(err);
      }}
    }});
  }});

  if (INITIAL_SNAPSHOT) renderSnapshot(INITIAL_SNAPSHOT);
  setInterval(poll, 3000);
}})();
</script>
</body>
</html>
"""
