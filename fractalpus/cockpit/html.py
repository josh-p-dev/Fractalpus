"""100% self-contained dark-mode HTML5 dashboard for Fractalpus Mission Control.

ZERO external CDNs, fonts, stylesheets, or scripts. All CSS and JS are inline.
"""

from __future__ import annotations

import json
from typing import Any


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
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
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
</style>
</head>
<body>
<header>
  <h1>Fractalpus Mission Control <span class="badge ok">loopback-only</span></h1>
  <div class="header-meta">
    <span id="conn-badge" class="badge info">live</span>
    <span id="updated-at">--</span>
    <button id="refresh-btn" type="button">Refresh</button>
    <button id="pause-btn" type="button">Pause</button>
  </div>
</header>
<main>
  <section class="card" id="card-swarm">
    <h2>Live Fleet Hierarchy (L0→L3) <span class="badge" id="swarm-count">0</span></h2>
    <div class="tier-grid" id="swarm-tiers"></div>
    <div class="list" id="swarm-list"></div>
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
    Object.keys(totals).forEach((k) => {{
      body.appendChild(makeKV(k, JSON.stringify(totals[k])));
    }});
    if (!Object.keys(totals).length) {{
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
    body.appendChild(makeKV("local_capture_count", String(g.local_capture_count || 0)));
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

  function renderSnapshot(snap) {{
    if (!snap) return;
    document.getElementById("updated-at").textContent = snap.generated_utc || "";
    renderSwarm(snap.swarm);
    renderCost(snap.cost);
    renderPRs(snap.prs_ci);
    renderHandoffs(snap.handoffs, snap.decisions);
    renderSmartScripts(snap.smartscripts);
    renderGhostHands(snap.ghost_hands);
    renderWorktrees(snap.worktrees);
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

  if (INITIAL_SNAPSHOT) renderSnapshot(INITIAL_SNAPSHOT);
  setInterval(poll, 3000);
}})();
</script>
</body>
</html>
"""
