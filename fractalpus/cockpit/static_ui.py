"""Zero-bloat single-bundle dark-mode UI for the Fractalpus Swarm Cockpit v2.

Pure Python 3.10+ stdlib only, zero external CDN links, zero machine-local paths,
and XSS-safe DOM rendering (``document.createElement`` / ``createElementNS`` + ``textContent`` only).
"""

from __future__ import annotations

import gzip

_COCKPIT_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fractalpus Swarm Cockpit</title>
<style>
:root{
  --bg:#0d1117;--bg-elev:#161b22;--bg-in:#0b0f14;--bd:#30363d;
  --fg:#e6edf3;--mut:#8b949e;--acc:#58a6ff;--ok:#3fb950;
  --warn:#d29922;--err:#f85149;--adv:#a371f7;--mono:ui-monospace,SFMono-Regular,Consolas,monospace;
  --sans:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.4 var(--sans)}
header{
  display:flex;align-items:center;justify-content:space-between;gap:10px;
  padding:8px 16px;background:var(--bg-elev);border-bottom:1px solid var(--bd);flex-wrap:wrap;
}
.brand{display:flex;align-items:center;gap:8px;font-weight:700;font-size:15px}
.tabs{display:flex;gap:4px;flex-wrap:wrap}
.tab{
  background:transparent;color:var(--mut);border:1px solid transparent;border-radius:6px;
  padding:5px 10px;font:600 12px/1.2 var(--sans);cursor:pointer;
}
.tab:hover{color:var(--fg);background:#21262d}
.tab.active{color:var(--fg);background:#21262d;border-color:var(--acc)}
.tab-pane{display:none;flex-direction:column;gap:14px}
.tab-pane.active{display:flex}
.pill{
  display:inline-flex;align-items:center;gap:6px;padding:2px 8px;border-radius:999px;
  font:600 11px/1.4 var(--mono);border:1px solid var(--bd);background:var(--bg-in);color:var(--mut);
}
.pill.ok{color:var(--ok);border-color:#238636}
.pill.warn{color:var(--warn);border-color:#9e6a03}
.pill.err{color:var(--err);border-color:#da3633}
.pill.adv{color:var(--adv);border-color:#6e40c9}
.banner{
  display:none;margin:10px 16px 0;padding:10px 12px;border-radius:6px;
  border:1px solid #9e6a03;background:rgba(210,153,34,.14);color:#f2cc60;
  align-items:center;justify-content:space-between;gap:12px;font-weight:600;
}
.banner.show{display:flex}
.banner.conflict{border-color:#da3633;background:rgba(248,81,73,.14);color:#ffa198;margin:8px 0}
main{padding:14px 16px 24px;display:flex;flex-direction:column;gap:14px;max-width:1600px;margin:0 auto}
.vitals{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px}
.card{background:var(--bg-elev);border:1px solid var(--bd);border-radius:8px;padding:10px 12px}
.card .lbl{font-size:11px;color:var(--mut);text-transform:uppercase;letter-spacing:.04em}
.card .val{font:700 20px/1.25 var(--mono);margin-top:4px;color:var(--fg)}
.card .sub{font:11px/1.3 var(--mono);color:var(--mut);margin-top:2px}
.grid2{display:grid;grid-template-columns:minmax(0,1.55fr) minmax(300px,1fr);gap:14px}
.grid-ctrl{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:12px}
@media(max-width:1050px){.grid2{grid-template-columns:1fr}}
section.panel{
  background:var(--bg-elev);border:1px solid var(--bd);border-radius:8px;overflow:hidden;
  display:flex;flex-direction:column;
}
.phead{
  display:flex;align-items:center;justify-content:space-between;gap:8px;
  padding:8px 12px;border-bottom:1px solid var(--bd);font-weight:600;font-size:12px;
  text-transform:uppercase;letter-spacing:.04em;color:var(--fg);flex-wrap:wrap;
}
.pbody{padding:10px 12px;overflow:auto}
.tbl-wrap{overflow:auto;max-height:320px}
table{width:100%;border-collapse:collapse;font:12px/1.35 var(--mono)}
th,td{padding:6px 8px;text-align:left;border-bottom:1px solid #21262d;white-space:nowrap}
th{color:var(--mut);font-size:11px;position:sticky;top:0;background:var(--bg-elev);z-index:1}
tr:hover td{background:rgba(88,166,255,.06)}
.num{text-align:right}
.st-ok,.st-completed,.st-done,.st-success,.st-passed{color:var(--ok)}
.st-error,.st-failed,.st-failure,.st-timeout,.st-crash,.st-crashed{color:var(--err);font-weight:700}
.st-running,.st-active{color:var(--acc)}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.stack{display:flex;flex-direction:column;gap:6px}
label.fld{display:flex;flex-direction:column;gap:3px;font-size:11px;color:var(--mut);flex:1;min-width:110px}
input,select,textarea{
  background:var(--bg-in);color:var(--fg);border:1px solid var(--bd);border-radius:5px;
  padding:5px 8px;font:12px/1.35 var(--mono);width:100%;
}
textarea{min-height:60px;resize:vertical}
button{
  background:#21262d;color:var(--fg);border:1px solid var(--bd);border-radius:5px;
  padding:5px 10px;font:600 12px/1.2 var(--sans);cursor:pointer;
}
button:hover{background:#30363d}
button.danger{background:#6e1d20;border-color:#da3633;color:#ffdad6}
button.danger:hover{background:#8e2327}
button.primary{background:#1f6feb;border-color:#388bfd;color:#fff}
button.primary:hover{background:#388bfd}
.msg{
  font:11px/1.35 var(--mono);padding:6px 8px;border-radius:5px;
  background:var(--bg-in);border:1px solid var(--bd);color:var(--mut);
  white-space:pre-wrap;word-break:break-word;margin-top:6px;max-height:180px;overflow:auto;
}
.msg.err{border-color:#da3633;color:#ffa198}
.msg.ok{border-color:#238636;color:#7ee787}
.item{
  padding:7px 8px;border:1px solid #21262d;border-radius:5px;background:var(--bg-in);
  margin-bottom:6px;font:12px/1.35 var(--mono);
}
.item .meta{display:flex;gap:8px;flex-wrap:wrap;align-items:center;font-size:11px;color:var(--mut);margin-bottom:3px}
.lvl{font-weight:700;color:var(--acc)}
.muted{color:var(--mut)}
svg.viz{width:100%;height:auto;background:var(--bg-in);border:1px solid #21262d;border-radius:6px;display:block}
.dag-node{cursor:pointer}
.kv{display:grid;grid-template-columns:110px 1fr;gap:4px 8px;font:12px/1.4 var(--mono)}
.kv .k{color:var(--mut)}
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>Fractalpus Swarm Cockpit</span>
    <span id="sse-pill" class="pill warn">SSE: connecting</span>
    <span id="kill-pill" class="pill ok">Kill Switch: clear</span>
  </div>
  <nav class="tabs" role="tablist">
    <button class="tab active" data-tab="overview" type="button">Overview</button>
    <button class="tab" data-tab="dag" type="button">DAG</button>
    <button class="tab" data-tab="pareto" type="button">Pareto</button>
    <button class="tab" data-tab="radar" type="button">Merge Radar</button>
    <button class="tab" data-tab="onboard" type="button">Onboard Preview</button>
  </nav>
  <div class="row" style="margin:0">
    <span id="last-updated" class="pill">Updated: --</span>
    <button id="btn-sse-toggle" type="button">Pause SSE</button>
    <button id="btn-snapshot" type="button">Snapshot JSON</button>
    <button id="btn-refresh" type="button">Refresh</button>
  </div>
</header>

<div id="overflow-banner" class="banner" role="alert">
  <span id="overflow-text">SSE overflow detected.</span>
  <button id="btn-dismiss-overflow" type="button">Dismiss</button>
</div>

<main>
  <div id="tab-overview" class="tab-pane active">
    <div class="vitals" id="vitals-bar">
      <div class="card"><div class="lbl">Total Events</div><div class="val" id="v-events">0</div><div class="sub" id="v-last-id">last_event_id: 0</div></div>
      <div class="card"><div class="lbl">Total Errors</div><div class="val" id="v-errors">0</div><div class="sub" id="v-streaks">streaks: 0</div></div>
      <div class="card"><div class="lbl">Active Lanes</div><div class="val" id="v-lanes">0</div><div class="sub" id="v-levels">L0:0 L1:0 L2:0 L3:0</div></div>
      <div class="card"><div class="lbl">Correlations</div><div class="val" id="v-corr-direct">0</div><div class="sub" id="v-corr-sub">direct: 0 | inferred: 0</div></div>
      <div class="card"><div class="lbl">Measured Cost Burn</div><div class="val" id="v-cost-meas">$0.0000</div><div class="sub" id="v-cost-sub">unmeasured: 0 | $0.00: 0</div></div>
      <div class="card"><div class="lbl">Unmeasured vs $0.00</div><div class="val" id="v-cost-unmeas">0</div><div class="sub" id="v-cost-zero">unmeasured | zero ($0.00): 0</div></div>
    </div>

    <div class="grid2">
      <section class="panel">
        <div class="phead">
          <span>Active L0-&gt;L1-&gt;L2-&gt;L3 Lanes</span>
          <div class="row" style="margin:0">
            <select id="lane-level-filter" aria-label="Filter lane level" style="width:auto">
              <option value="">All Levels</option>
              <option value="L0">L0</option>
              <option value="L1">L1</option>
              <option value="L2">L2</option>
              <option value="L3">L3</option>
            </select>
            <select id="lane-status-filter" aria-label="Filter lane status" style="width:auto">
              <option value="">All Statuses</option>
              <option value="running">running</option>
              <option value="error">error</option>
              <option value="ok">ok</option>
              <option value="completed">completed</option>
            </select>
          </div>
        </div>
        <div class="tbl-wrap">
          <table>
            <thead>
              <tr>
                <th>Lane</th><th>Level</th><th>Role</th><th>Status</th>
                <th class="num">Streak</th><th class="num">Events</th><th class="num">Errors</th>
                <th class="num">Measured</th><th class="num">Unmeasured</th><th class="num">$0.00</th>
              </tr>
            </thead>
            <tbody id="lanes-body"></tbody>
          </table>
        </div>
      </section>

      <section class="panel">
        <div class="phead">
          <span>Anomalies &amp; RSI Proposals</span>
          <span class="pill adv">advisory-only</span>
        </div>
        <div class="pbody" style="max-height:320px">
          <div class="muted" id="anom-status" style="font:11px/1.3 var(--mono);margin-bottom:8px">Detector: --</div>
          <div style="font-size:11px;font-weight:700;color:var(--warn);margin-bottom:4px">Alerts</div>
          <div id="anom-alerts"><div class="muted">No alerts recorded.</div></div>
          <div style="font-size:11px;font-weight:700;color:var(--adv);margin:10px 0 4px">Proposals (advisory-only, auto_commit: false)</div>
          <div id="anom-proposals"><div class="muted">No proposals synthesized.</div></div>
        </div>
      </section>
    </div>

    <div class="grid-ctrl">
      <section class="panel">
        <div class="phead"><span>Kill Switch</span><span class="pill err">emergency</span></div>
        <div class="pbody stack">
          <label class="fld">Reason
            <input id="kill-reason" type="text" placeholder="Operator halt reason">
          </label>
          <div class="row" style="margin:0">
            <label class="fld">Scope
              <input id="kill-scope" type="text" value="all">
            </label>
            <button id="btn-kill-trigger" class="danger" type="button">Trigger Kill</button>
            <button id="btn-kill-clear" type="button">Clear Kill</button>
          </div>
          <div id="kill-out" class="msg">Ready.</div>
        </div>
      </section>

      <section class="panel">
        <div class="phead"><span>Concurrency / Effort Throttle</span></div>
        <div class="pbody stack">
          <div class="row" style="margin:0">
            <label class="fld">Max Concurrency
              <input id="thr-conc" type="number" min="1" step="1" value="4">
            </label>
            <label class="fld">Effort Level
              <select id="thr-effort">
                <option value="auto">auto</option>
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
              </select>
            </label>
          </div>
          <div class="row" style="margin:0">
            <button id="btn-thr-apply" class="primary" type="button">Apply Throttle</button>
          </div>
          <div id="thr-out" class="msg">Ready.</div>
        </div>
      </section>

      <section class="panel">
        <div class="phead"><span>Two-Phase Rollback</span><span class="pill warn">409 guard</span></div>
        <div class="pbody stack">
          <label class="fld">Target Checkpoint
            <input id="rb-target" type="text" placeholder="ckpt_001">
          </label>
          <div class="row" style="margin:0">
            <button id="btn-rb-preview" type="button">Preview</button>
            <button id="btn-rb-apply" class="danger" type="button">Apply Rollback</button>
          </div>
          <div id="rb-conflict" class="banner conflict" role="alert">
            <span id="rb-conflict-text">409 Conflict</span>
          </div>
          <div id="rb-out" class="msg">Preview required before apply.</div>
        </div>
      </section>

      <section class="panel">
        <div class="phead"><span>Operator Directive Queue</span></div>
        <div class="pbody stack">
          <label class="fld">Directive
            <input id="dir-text" type="text" placeholder="Pause speculative retries on L3">
          </label>
          <div class="row" style="margin:0">
            <label class="fld">Target Lane
              <input id="dir-lane" type="text" value="all">
            </label>
            <label class="fld">Priority
              <select id="dir-prio">
                <option value="normal">normal</option>
                <option value="low">low</option>
                <option value="high">high</option>
                <option value="urgent">urgent</option>
              </select>
            </label>
            <button id="btn-dir-send" class="primary" type="button">Enqueue</button>
          </div>
          <div id="dir-out" class="msg">Ready.</div>
          <div id="dir-list" style="max-height:140px;overflow:auto"></div>
        </div>
      </section>

      <section class="panel" style="grid-column:span 1">
        <div class="phead">
          <span>Blast-Radius Impact Graph</span>
          <span class="pill">ephemeral (in-memory only)</span>
        </div>
        <div class="pbody stack">
          <label class="fld">Root Node
            <input id="gr-root" type="text" placeholder="module_a">
          </label>
          <label class="fld">Edges JSON (optional adjacency map)
            <textarea id="gr-edges" placeholder='{"module_a":["module_b"],"module_b":["module_c"]}'></textarea>
          </label>
          <div class="row" style="margin:0">
            <button id="btn-gr-run" class="primary" type="button">Compute Ephemeral Graph</button>
          </div>
          <div id="gr-out" class="msg">No graph computed yet (ephemeral, zero disk writes).</div>
        </div>
      </section>
    </div>

    <section class="panel">
      <div class="phead">
        <span>Live SSE Event Stream</span>
        <div class="row" style="margin:0">
          <span id="sse-count" class="pill">0 received</span>
          <button id="btn-clear-events" type="button">Clear View</button>
        </div>
      </div>
      <div class="tbl-wrap" style="max-height:240px">
        <table>
          <thead>
            <tr>
              <th>ID</th><th>Type</th><th>Actor</th><th>Level</th><th>Lane</th>
              <th>Status</th><th>Corr</th><th class="num">Cost</th>
            </tr>
          </thead>
          <tbody id="events-body"></tbody>
        </table>
      </div>
    </section>
  </div>

  <div id="tab-dag" class="tab-pane">
    <div class="grid2">
      <section class="panel">
        <div class="phead">
          <span>Interactive Swarm DAG</span>
          <div class="row" style="margin:0">
            <span id="dag-layout-pill" class="pill">layout: --</span>
            <button id="btn-dag-reload" type="button">Reload DAG</button>
          </div>
        </div>
        <div class="pbody">
          <svg id="dag-svg" class="viz" viewBox="0 0 960 440"></svg>
        </div>
      </section>
      <section class="panel">
        <div class="phead"><span>Node Inspector</span></div>
        <div class="pbody">
          <div id="dag-inspector" class="muted">Hover or click a DAG node to inspect metadata.</div>
        </div>
      </section>
    </div>
  </div>

  <div id="tab-pareto" class="tab-pane">
    <div class="grid2">
      <section class="panel">
        <div class="phead">
          <span>Pareto Frontier (Cost vs Pass Rate)</span>
          <button id="btn-pareto-reload" type="button">Reload Pareto</button>
        </div>
        <div class="pbody">
          <svg id="pareto-svg" class="viz" viewBox="0 0 760 360"></svg>
        </div>
      </section>
      <section class="panel">
        <div class="phead"><span>Model Point Inspector</span></div>
        <div class="pbody">
          <div id="pareto-inspector" class="muted">Hover or click a point to inspect model metrics.</div>
        </div>
      </section>
    </div>
  </div>

  <div id="tab-radar" class="tab-pane">
    <section class="panel">
      <div class="phead">
        <span>Live PR Merge-Train Radar</span>
        <div class="row" style="margin:0">
          <span id="radar-source" class="pill">source: --</span>
          <button id="btn-radar-reload" type="button">Reload Radar</button>
        </div>
      </div>
      <div class="tbl-wrap" style="max-height:460px">
        <table>
          <thead>
            <tr>
              <th>PR</th><th>Title</th><th>Head -&gt; Base</th><th>CI</th>
              <th>Mergeable</th><th>Ready</th><th>Stack Parent</th>
            </tr>
          </thead>
          <tbody id="radar-body"></tbody>
        </table>
      </div>
    </section>
  </div>

  <div id="tab-onboard" class="tab-pane">
    <section class="panel">
      <div class="phead"><span>Onboard Preview (Dry-Run)</span></div>
      <div class="pbody stack">
        <div class="row" style="margin:0">
          <label class="fld">Repository Path
            <input id="onboard-repo" type="text" placeholder="D:\path\to\repo">
          </label>
          <button id="btn-onboard-run" class="primary" type="button" style="align-self:flex-end">Preview</button>
        </div>
        <div id="onboard-err" class="msg" style="display:none"></div>
        <div id="onboard-out" class="stack"></div>
      </div>
    </section>
  </div>
</main>

<script>
(function(){
  "use strict";
  var SVG_NS = "http" + "://www.w3.org/2000/svg";
  var MAX_EVENTS = 60;
  var LEVEL_RANK = {L0:0, L1:1, L2:2, L3:3};
  var lastPreviewToken = null;
  var lastPreviewTarget = null;
  var sseReceived = 0;
  var refreshTimer = null;
  var sseSource = null;
  var ssePaused = false;
  var activeTab = "overview";

  function $(id){ return document.getElementById(id); }

  function clearNode(el){
    while(el.firstChild){ el.removeChild(el.firstChild); }
  }

  function svgEl(tag, attrs, text){
    var el = document.createElementNS(SVG_NS, tag);
    if(attrs){
      Object.keys(attrs).forEach(function(k){ el.setAttribute(k, String(attrs[k])); });
    }
    if(text !== undefined){ el.textContent = String(text); }
    return el;
  }

  function td(text, cls){
    var cell = document.createElement("td");
    cell.textContent = text === null || text === undefined ? "" : String(text);
    if(cls){ cell.className = cls; }
    return cell;
  }

  function fmtCost(value){
    if(value === null || value === undefined){ return "unmeasured"; }
    var n = Number(value);
    if(Number.isNaN(n)){ return "unmeasured"; }
    if(n === 0){ return "$0.00"; }
    return "$" + n.toFixed(4);
  }

  function setMsg(id, text, kind){
    var el = $(id);
    el.textContent = text;
    el.className = kind ? "msg " + kind : "msg";
  }

  function statusClass(st){
    if(!st){ return ""; }
    return "st-" + String(st).toLowerCase().replace(/[^a-z0-9_]/g, "");
  }

  async function reqJson(url, opts){
    var res = await fetch(url, opts || {});
    var text = await res.text();
    var data = null;
    try{ data = text ? JSON.parse(text) : {}; }catch(e){ data = {raw:text}; }
    return {status:res.status, ok:res.ok, data:data};
  }

  function postJson(url, body){
    return reqJson(url, {
      method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify(body)
    });
  }

  function renderKV(container, pairs){
    clearNode(container);
    var grid = document.createElement("div");
    grid.className = "kv";
    pairs.forEach(function(pair){
      var k = document.createElement("div");
      k.className = "k";
      k.textContent = pair[0];
      var v = document.createElement("div");
      v.textContent = pair[1] === null || pair[1] === undefined ? "-" : String(pair[1]);
      grid.appendChild(k);
      grid.appendChild(v);
    });
    container.appendChild(grid);
  }

  async function loadVitals(){
    try{
      var r = await reqJson("/api/vitals");
      if(!r.ok || !r.data){ return; }
      var v = r.data;
      var cb = v.correlation_breakdown || {};
      var direct = cb.direct || 0;
      var inferred = cb.inferred || 0;
      var streaks = v.failure_streaks || {};
      var streakCount = Object.keys(streaks).length;
      var lv = v.lanes_by_level || {};
      var meas = Number(v.measured_cost_usd || 0);
      var unmeas = v.unmeasured_cost_events || 0;
      var zero = v.zero_cost_events || 0;

      $("v-events").textContent = String(v.total_events || 0);
      $("v-last-id").textContent = "last_event_id: " + String(v.last_event_id || 0);
      $("v-errors").textContent = String(v.total_errors || 0);
      $("v-streaks").textContent = "streaks: " + String(streakCount);
      $("v-lanes").textContent = String(v.active_lanes || 0);
      $("v-levels").textContent =
        "L0:" + (lv.L0 || 0) + " L1:" + (lv.L1 || 0) +
        " L2:" + (lv.L2 || 0) + " L3:" + (lv.L3 || 0);
      $("v-corr-direct").textContent = String(direct);
      $("v-corr-sub").textContent = "direct: " + direct + " | inferred: " + inferred;
      $("v-cost-meas").textContent = "$" + meas.toFixed(4);
      $("v-cost-sub").textContent = "unmeasured: " + unmeas + " | $0.00: " + zero;
      $("v-cost-unmeas").textContent = String(unmeas);
      $("v-cost-zero").textContent = "unmeasured | zero ($0.00): " + zero;
      $("last-updated").textContent = "Updated: " + new Date().toLocaleTimeString();
    }catch(e){}
  }

  async function loadLanes(){
    try{
      var params = [];
      var lvl = $("lane-level-filter").value;
      var st = $("lane-status-filter").value;
      if(lvl){ params.push("level=" + encodeURIComponent(lvl)); }
      if(st){ params.push("status=" + encodeURIComponent(st)); }
      var url = "/api/lanes" + (params.length ? "?" + params.join("&") : "");
      var r = await reqJson(url);
      if(!r.ok || !Array.isArray(r.data)){ return; }
      var lanes = r.data.slice().sort(function(a, b){
        var ra = LEVEL_RANK.hasOwnProperty(a.level) ? LEVEL_RANK[a.level] : 9;
        var rb = LEVEL_RANK.hasOwnProperty(b.level) ? LEVEL_RANK[b.level] : 9;
        if(ra !== rb){ return ra - rb; }
        return String(a.lane_id || "").localeCompare(String(b.lane_id || ""));
      });
      var tbody = $("lanes-body");
      clearNode(tbody);
      if(!lanes.length){
        var emptyTr = document.createElement("tr");
        var emptyTd = td("No lanes recorded.", "muted");
        emptyTd.colSpan = 10;
        emptyTr.appendChild(emptyTd);
        tbody.appendChild(emptyTr);
        return;
      }
      lanes.forEach(function(lane){
        var tr = document.createElement("tr");
        tr.appendChild(td(lane.lane_id || "-"));
        tr.appendChild(td(lane.level || "?", "lvl"));
        tr.appendChild(td(lane.role || "-"));
        tr.appendChild(td(lane.status || "-", statusClass(lane.status)));
        tr.appendChild(td(lane.failure_streak || 0, (lane.failure_streak || 0) > 0 ? "num st-error" : "num"));
        tr.appendChild(td(lane.total_events || 0, "num"));
        tr.appendChild(td(lane.error_count || 0, "num"));
        tr.appendChild(td("$" + Number(lane.measured_cost_usd || 0).toFixed(4), "num"));
        tr.appendChild(td(lane.unmeasured_cost_events || 0, "num"));
        tr.appendChild(td(lane.zero_cost_events || 0, "num"));
        tbody.appendChild(tr);
      });
    }catch(e){}
  }

  async function loadAnomalies(){
    try{
      var r = await reqJson("/api/anomalies");
      if(!r.ok || !r.data){ return; }
      var d = r.data;
      var st = d.status || {};
      $("anom-status").textContent =
        "Detector mode: " + (st.mode || "unknown") +
        " | samples: " + (st.baseline_samples !== undefined ? st.baseline_samples : (st.total_events || 0)) +
        " | alerts: " + (st.alert_count !== undefined ? st.alert_count : 0);

      var alertsEl = $("anom-alerts");
      clearNode(alertsEl);
      var alerts = Array.isArray(d.alerts) ? d.alerts : [];
      if(!alerts.length){
        var na = document.createElement("div");
        na.className = "muted";
        na.textContent = "No alerts recorded.";
        alertsEl.appendChild(na);
      }else{
        alerts.forEach(function(a){
          var box = document.createElement("div");
          box.className = "item";
          var meta = document.createElement("div");
          meta.className = "meta";
          var badge = document.createElement("span");
          badge.className = "pill warn";
          badge.textContent = String(a.event_type || a.kind || "alert");
          meta.appendChild(badge);
          if(a.mode){
            var m = document.createElement("span");
            m.textContent = "mode: " + String(a.mode);
            meta.appendChild(m);
          }
          box.appendChild(meta);
          var txt = document.createElement("div");
          txt.textContent = String(a.message || JSON.stringify(a));
          box.appendChild(txt);
          alertsEl.appendChild(box);
        });
      }

      var propsEl = $("anom-proposals");
      clearNode(propsEl);
      var props = Array.isArray(d.proposals) ? d.proposals : [];
      if(!props.length){
        var np = document.createElement("div");
        np.className = "muted";
        np.textContent = "No proposals synthesized.";
        propsEl.appendChild(np);
      }else{
        props.forEach(function(p){
          var box = document.createElement("div");
          box.className = "item";
          var meta = document.createElement("div");
          meta.className = "meta";
          var badge = document.createElement("span");
          badge.className = "pill adv";
          badge.textContent = "advisory-only";
          meta.appendChild(badge);
          var idSpan = document.createElement("span");
          idSpan.textContent = String(p.identifier || p.proposal_id || p.id || "proposal");
          meta.appendChild(idSpan);
          if(p.auto_commit === false){
            var ac = document.createElement("span");
            ac.textContent = "auto_commit: false";
            meta.appendChild(ac);
          }
          box.appendChild(meta);
          var txt = document.createElement("div");
          txt.textContent = String(p.recommendation || p.summary || p.message || JSON.stringify(p));
          box.appendChild(txt);
          propsEl.appendChild(box);
        });
      }
    }catch(e){}
  }

  async function loadDirectives(){
    try{
      var r = await reqJson("/api/control/directive");
      if(!r.ok || !r.data){ return; }
      var list = $("dir-list");
      clearNode(list);
      var items = Array.isArray(r.data.directives) ? r.data.directives : [];
      if(!items.length){
        var empty = document.createElement("div");
        empty.className = "muted";
        empty.textContent = "No directives queued.";
        list.appendChild(empty);
        return;
      }
      items.slice().reverse().forEach(function(d){
        var box = document.createElement("div");
        box.className = "item";
        var meta = document.createElement("div");
        meta.className = "meta";
        var p = document.createElement("span");
        p.className = d.priority === "urgent" ? "pill err" : (d.priority === "high" ? "pill warn" : "pill");
        p.textContent = String(d.priority || "normal");
        meta.appendChild(p);
        var lane = document.createElement("span");
        lane.textContent = "lane: " + String(d.target_lane || "all");
        meta.appendChild(lane);
        box.appendChild(meta);
        var txt = document.createElement("div");
        txt.textContent = String(d.text || "");
        box.appendChild(txt);
        list.appendChild(box);
      });
    }catch(e){}
  }

  function zoneColor(z){
    var s = String(z || "").toLowerCase();
    if(s === "green"){ return "#238636"; }
    if(s === "yellow"){ return "#9e6a03"; }
    if(s === "red"){ return "#da3633"; }
    return "#30363d";
  }

  async function loadDag(){
    var svg = $("dag-svg");
    clearNode(svg);
    try{
      var r = await reqJson("/api/dag");
      if(!r.ok || !r.data){ return; }
      var d = r.data;
      $("dag-layout-pill").textContent = "layout: " + (d.layout || "sugiyama_v1");
      var nodes = Array.isArray(d.nodes) ? d.nodes : [];
      var edges = Array.isArray(d.edges) ? d.edges : [];
      if(!nodes.length){
        svg.appendChild(svgEl("text", {x:480, y:220, fill:"#8b949e", "text-anchor":"middle", "font-size":14}, "No DAG nodes."));
        return;
      }
      var W = 960, H = 440, PX = 85, PY = 55;
      var pos = {};
      nodes.forEach(function(n){
        var nx = PX + Math.max(0, Math.min(1, Number(n.x || 0))) * (W - 2 * PX);
        var ny = PY + Math.max(0, Math.min(1, Number(n.y || 0))) * (H - 2 * PY);
        pos[n.slot || n.lane_id] = {x:nx, y:ny};
      });
      edges.forEach(function(e){
        var a = pos[e.from], b = pos[e.to];
        if(a && b){
          svg.appendChild(svgEl("line", {x1:a.x, y1:a.y, x2:b.x, y2:b.y, stroke:"#484f58", "stroke-width":2}));
        }
      });
      nodes.forEach(function(n){
        var p = pos[n.slot || n.lane_id];
        var g = svgEl("g", {"class":"dag-node", transform:"translate(" + (p.x - 68) + "," + (p.y - 26) + ")"});
        g.appendChild(svgEl("rect", {width:136, height:52, rx:6, fill:"#161b22", stroke:zoneColor(n.watchdog_zone), "stroke-width":2}));
        g.appendChild(svgEl("text", {x:8, y:17, fill:"#e6edf3", "font-size":11, "font-weight":700}, (n.level || "?") + " " + (n.slot || n.lane_id || "-")));
        g.appendChild(svgEl("text", {x:8, y:32, fill:"#8b949e", "font-size":10}, String(n.role || "-").slice(0, 18)));
        g.appendChild(svgEl("text", {x:8, y:45, fill:"#58a6ff", "font-size":10}, "steps:" + (n.steps || 0) + " " + (n.status || "-")));
        var show = function(){
          renderKV($("dag-inspector"), [
            ["slot", n.slot], ["lane_id", n.lane_id], ["level", n.level],
            ["role", n.role], ["model", n.model], ["steps", n.steps],
            ["watchdog_zone", n.watchdog_zone], ["status", n.status],
            ["parent_cid", n.parent_cid], ["layer", n.layer], ["order", n.order]
          ]);
        };
        g.addEventListener("mouseenter", show);
        g.addEventListener("click", show);
        svg.appendChild(g);
      });
    }catch(e){}
  }

  async function loadPareto(){
    var svg = $("pareto-svg");
    clearNode(svg);
    try{
      var r = await reqJson("/api/pareto");
      if(!r.ok || !r.data){ return; }
      var pts = Array.isArray(r.data.points) ? r.data.points : [];
      var front = Array.isArray(r.data.frontier) ? r.data.frontier : [];
      if(!pts.length){
        svg.appendChild(svgEl("text", {x:380, y:180, fill:"#8b949e", "text-anchor":"middle", "font-size":14}, "No Pareto points."));
        return;
      }
      var W = 760, H = 360, L = 60, R = 30, T = 25, B = 45;
      var maxCost = Math.max.apply(null, pts.map(function(p){ return Number(p.cost_usd || 0); }).concat([0.001]));
      var mapX = function(c){ return L + (Number(c || 0) / maxCost) * (W - L - R); };
      var mapY = function(pr){ return (H - B) - Math.max(0, Math.min(1, Number(pr || 0))) * (H - T - B); };

      svg.appendChild(svgEl("line", {x1:L, y1:H-B, x2:W-R, y2:H-B, stroke:"#30363d"}));
      svg.appendChild(svgEl("line", {x1:L, y1:T, x2:L, y2:H-B, stroke:"#30363d"}));
      svg.appendChild(svgEl("text", {x:W/2, y:H-10, fill:"#8b949e", "text-anchor":"middle", "font-size":11}, "cost_usd (max $" + maxCost.toFixed(4) + ")"));
      svg.appendChild(svgEl("text", {x:16, y:H/2, fill:"#8b949e", "text-anchor":"middle", "font-size":11, transform:"rotate(-90 16 " + (H/2) + ")"}, "pass_rate"));

      if(front.length > 1){
        var poly = front.map(function(f){ return mapX(f.cost_usd).toFixed(1) + "," + mapY(f.pass_rate).toFixed(1); }).join(" ");
        svg.appendChild(svgEl("polyline", {points:poly, fill:"none", stroke:"#3fb950", "stroke-width":2, "stroke-dasharray":"4 3"}));
      }
      pts.forEach(function(p){
        var cx = mapX(p.cost_usd), cy = mapY(p.pass_rate);
        var opt = !!p.is_pareto_optimal;
        var c = svgEl("circle", {
          cx:cx, cy:cy, r:opt ? 7 : 5,
          fill:opt ? "#3fb950" : "#8b949e", stroke:"#0d1117", "stroke-width":1.5, style:"cursor:pointer"
        });
        var show = function(){
          renderKV($("pareto-inspector"), [
            ["model", p.model], ["tier", p.tier],
            ["cost_usd", "$" + Number(p.cost_usd || 0).toFixed(4)],
            ["pass_rate", Number(p.pass_rate || 0).toFixed(3)],
            ["latency_ms", p.latency_ms], ["efficiency", p.efficiency],
            ["is_pareto_optimal", String(opt)]
          ]);
        };
        c.addEventListener("mouseenter", show);
        c.addEventListener("click", show);
        svg.appendChild(c);
        svg.appendChild(svgEl("text", {x:cx+9, y:cy+4, fill:opt ? "#e6edf3" : "#8b949e", "font-size":10}, p.model || "-"));
      });
    }catch(e){}
  }

  async function loadRadar(){
    try{
      var r = await reqJson("/api/merge-radar");
      if(!r.ok || !r.data){ return; }
      var src = r.data.source || "unknown";
      var pill = $("radar-source");
      pill.textContent = "source: " + src;
      pill.className = src === "live" ? "pill ok" : (src === "cached" ? "pill warn" : "pill");
      var tbody = $("radar-body");
      clearNode(tbody);
      var prs = Array.isArray(r.data.prs) ? r.data.prs : [];
      if(!prs.length){
        var tr = document.createElement("tr");
        var cell = td("No open PRs in merge radar.", "muted");
        cell.colSpan = 7;
        tr.appendChild(cell);
        tbody.appendChild(tr);
        return;
      }
      prs.forEach(function(pr){
        var tr = document.createElement("tr");
        tr.appendChild(td("#" + (pr.number || "-")));
        tr.appendChild(td(pr.title || "-"));
        tr.appendChild(td((pr.head_ref || "?") + " -> " + (pr.base_ref || "main")));
        tr.appendChild(td(pr.ci_status || "-", statusClass(pr.ci_status)));
        tr.appendChild(td(String(pr.mergeable)));
        tr.appendChild(td(pr.ready ? "ready" : "blocked", pr.ready ? "st-ok" : "st-error"));
        tr.appendChild(td(pr.stack_parent || "-"));
        tbody.appendChild(tr);
      });
    }catch(e){}
  }

  async function runOnboardPreview(){
    var repo = $("onboard-repo").value.trim();
    var errEl = $("onboard-err");
    var outEl = $("onboard-out");
    errEl.style.display = "none";
    clearNode(outEl);
    var q = repo ? "?repo=" + encodeURIComponent(repo) : "";
    var r = await reqJson("/api/onboard-preview" + q);
    if(!r.ok){
      errEl.style.display = "block";
      errEl.className = "msg err";
      errEl.textContent = "HTTP " + r.status + ": " + ((r.data && (r.data.error || r.data.detail)) || JSON.stringify(r.data));
      return;
    }
    var d = r.data || {};
    var box = document.createElement("div");
    box.className = "msg ok";
    box.textContent = JSON.stringify(d, null, 2);
    outEl.appendChild(box);
  }

  function appendEventRow(ev){
    var tbody = $("events-body");
    var tr = document.createElement("tr");
    tr.appendChild(td(ev.event_id !== undefined ? ev.event_id : "-"));
    tr.appendChild(td(ev.event_type || "-"));
    tr.appendChild(td(ev.actor_id || "-"));
    tr.appendChild(td(ev.level || "-", "lvl"));
    tr.appendChild(td(ev.lane_id || "-"));
    tr.appendChild(td(ev.status || "-", statusClass(ev.status)));
    tr.appendChild(td(ev.correlation_kind || "-"));
    tr.appendChild(td(fmtCost(ev.cost_usd), "num"));
    tbody.insertBefore(tr, tbody.firstChild);
    while(tbody.children.length > MAX_EVENTS){
      tbody.removeChild(tbody.lastChild);
    }
    sseReceived += 1;
    $("sse-count").textContent = sseReceived + " received";
  }

  function scheduleRefresh(){
    if(refreshTimer){ return; }
    refreshTimer = setTimeout(function(){
      refreshTimer = null;
      loadVitals();
      loadLanes();
    }, 350);
  }

  function startSSE(){
    if(sseSource){ sseSource.close(); sseSource = null; }
    var pill = $("sse-pill");
    var es = new EventSource("/api/events");
    sseSource = es;
    es.onopen = function(){
      pill.textContent = "SSE: live";
      pill.className = "pill ok";
    };
    es.onerror = function(){
      if(ssePaused){ return; }
      pill.textContent = "SSE: reconnecting";
      pill.className = "pill warn";
    };
    es.onmessage = function(e){
      try{
        var data = JSON.parse(e.data);
        appendEventRow(data);
        scheduleRefresh();
      }catch(err){}
    };
    es.addEventListener("overflow", function(e){
      var dropped = "?";
      var total = "?";
      try{
        var data = JSON.parse(e.data);
        if(data.dropped_count !== undefined){ dropped = String(data.dropped_count); }
        if(data.total_dropped !== undefined){ total = String(data.total_dropped); }
      }catch(err){}
      $("overflow-text").textContent =
        "SSE stream overflow: dropped_count=" + dropped +
        " total_dropped=" + total + ". Refresh to sync latest state.";
      $("overflow-banner").classList.add("show");
    });
  }

  function refreshAll(){
    loadVitals();
    loadLanes();
    loadAnomalies();
    loadDirectives();
    if(activeTab === "dag"){ loadDag(); }
    if(activeTab === "pareto"){ loadPareto(); }
    if(activeTab === "radar"){ loadRadar(); }
  }

  document.querySelectorAll(".tab").forEach(function(btn){
    btn.addEventListener("click", function(){
      var t = btn.getAttribute("data-tab");
      activeTab = t;
      document.querySelectorAll(".tab").forEach(function(b){ b.classList.toggle("active", b === btn); });
      document.querySelectorAll(".tab-pane").forEach(function(p){ p.classList.toggle("active", p.id === "tab-" + t); });
      if(t === "dag"){ loadDag(); }
      if(t === "pareto"){ loadPareto(); }
      if(t === "radar"){ loadRadar(); }
    });
  });

  $("btn-sse-toggle").addEventListener("click", function(){
    ssePaused = !ssePaused;
    if(ssePaused){
      if(sseSource){ sseSource.close(); sseSource = null; }
      $("sse-pill").textContent = "SSE: paused";
      $("sse-pill").className = "pill warn";
      $("btn-sse-toggle").textContent = "Resume SSE";
    }else{
      $("btn-sse-toggle").textContent = "Pause SSE";
      startSSE();
    }
  });

  $("btn-snapshot").addEventListener("click", async function(){
    var r = await reqJson("/api/vitals");
    var blob = new Blob([JSON.stringify(r.data || {}, null, 2)], {type:"application/json"});
    var a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "cockpit-snapshot.json";
    a.click();
    URL.revokeObjectURL(a.href);
  });

  $("btn-refresh").addEventListener("click", refreshAll);
  $("btn-dag-reload").addEventListener("click", loadDag);
  $("btn-pareto-reload").addEventListener("click", loadPareto);
  $("btn-radar-reload").addEventListener("click", loadRadar);
  $("btn-onboard-run").addEventListener("click", runOnboardPreview);

  $("btn-dismiss-overflow").addEventListener("click", function(){
    $("overflow-banner").classList.remove("show");
  });
  $("btn-clear-events").addEventListener("click", function(){
    clearNode($("events-body"));
    sseReceived = 0;
    $("sse-count").textContent = "0 received";
  });
  $("lane-level-filter").addEventListener("change", loadLanes);
  $("lane-status-filter").addEventListener("change", loadLanes);

  $("btn-kill-trigger").addEventListener("click", async function(){
    var reason = $("kill-reason").value.trim() || "operator_emergency_stop";
    var scope = $("kill-scope").value.trim() || "all";
    var r = await postJson("/api/control/kill", {reason:reason, scope:scope});
    setMsg("kill-out", JSON.stringify(r.data, null, 2), "err");
    if(r.ok){
      $("kill-pill").textContent = "Kill Switch: ACTIVE";
      $("kill-pill").className = "pill err";
    }
  });

  $("btn-kill-clear").addEventListener("click", async function(){
    var r = await postJson("/api/control/kill", {action:"clear"});
    setMsg("kill-out", JSON.stringify(r.data, null, 2), r.ok ? "ok" : "err");
    if(r.ok){
      $("kill-pill").textContent = "Kill Switch: clear";
      $("kill-pill").className = "pill ok";
    }
  });

  $("btn-thr-apply").addEventListener("click", async function(){
    var conc = parseInt($("thr-conc").value, 10);
    var effort = $("thr-effort").value;
    var r = await postJson("/api/control/throttle", {
      max_concurrency:conc,
      effort_level:effort
    });
    setMsg("thr-out", JSON.stringify(r.data, null, 2), r.ok ? "ok" : "err");
  });

  $("btn-rb-preview").addEventListener("click", async function(){
    var target = $("rb-target").value.trim();
    $("rb-conflict").classList.remove("show");
    if(!target){
      setMsg("rb-out", "Enter a target checkpoint id.", "err");
      return;
    }
    var r = await postJson("/api/control/rollback/preview", {target_checkpoint:target});
    if(r.ok && r.data){
      lastPreviewToken = r.data.preview_token || null;
      lastPreviewTarget = target;
      if(Array.isArray(r.data.active_workers) && r.data.active_workers.length > 0){
        $("rb-conflict-text").textContent =
          "409 Conflict risk: active workers holding leases (" +
          r.data.active_workers.map(function(w){
            return (w.worker_id || "?") + "@" + (w.lane_id || "?");
          }).join(", ") + ")";
        $("rb-conflict").classList.add("show");
      }
      setMsg("rb-out", JSON.stringify(r.data, null, 2), r.data.can_apply ? "ok" : "err");
    }else{
      lastPreviewToken = null;
      lastPreviewTarget = null;
      setMsg("rb-out", "HTTP " + r.status + "\n" + JSON.stringify(r.data, null, 2), "err");
    }
  });

  $("btn-rb-apply").addEventListener("click", async function(){
    var target = $("rb-target").value.trim();
    if(!target){
      setMsg("rb-out", "Enter a target checkpoint id.", "err");
      return;
    }
    var payload = {target_checkpoint:target};
    if(lastPreviewToken && lastPreviewTarget === target){
      payload.preview_token = lastPreviewToken;
    }
    var r = await postJson("/api/control/rollback/apply", payload);
    if(r.status === 409){
      var workers = (r.data && Array.isArray(r.data.active_workers)) ? r.data.active_workers : [];
      var desc = workers.length
        ? workers.map(function(w){ return (w.worker_id || "?") + "@" + (w.lane_id || "?"); }).join(", ")
        : ((r.data && r.data.error) || "active_worker_conflict");
      $("rb-conflict-text").textContent =
        "409 Conflict (mutated: false) - Active workers blocking rollback: " + desc;
      $("rb-conflict").classList.add("show");
      setMsg("rb-out", JSON.stringify(r.data, null, 2), "err");
      return;
    }
    $("rb-conflict").classList.remove("show");
    if(r.ok){
      lastPreviewToken = null;
      lastPreviewTarget = null;
    }
    setMsg("rb-out", "HTTP " + r.status + "\n" + JSON.stringify(r.data, null, 2), r.ok ? "ok" : "err");
  });

  $("btn-dir-send").addEventListener("click", async function(){
    var text = $("dir-text").value.trim();
    var targetLane = $("dir-lane").value.trim() || "all";
    var priority = $("dir-prio").value;
    if(!text){
      setMsg("dir-out", "Directive text is required.", "err");
      return;
    }
    var r = await postJson("/api/control/directive", {
      text:text,
      target_lane:targetLane,
      priority:priority
    });
    setMsg("dir-out", JSON.stringify(r.data, null, 2), r.ok ? "ok" : "err");
    if(r.ok){
      $("dir-text").value = "";
      loadDirectives();
    }
  });

  $("btn-gr-run").addEventListener("click", async function(){
    var root = $("gr-root").value.trim();
    var edgesRaw = $("gr-edges").value.trim();
    var r;
    if(edgesRaw){
      var edges;
      try{ edges = JSON.parse(edgesRaw); }catch(e){
        setMsg("gr-out", "Invalid edges JSON: " + e.message, "err");
        return;
      }
      var body = {edges:edges};
      if(root){ body.root = root; }
      r = await postJson("/api/graph/impact", body);
    }else{
      var q = root ? "?root=" + encodeURIComponent(root) : "";
      r = await reqJson("/api/graph/impact" + q);
    }
    setMsg("gr-out", JSON.stringify(r.data, null, 2), r.ok ? "ok" : "err");
  });

  refreshAll();
  startSSE();
  setInterval(loadVitals, 5000);
  setInterval(loadLanes, 5000);
  setInterval(loadAnomalies, 5000);
  setInterval(loadDirectives, 10000);
})();
</script>
</body>
</html>
"""

_COCKPIT_GZIP: bytes = gzip.compress(
    _COCKPIT_HTML.encode("utf-8"),
    compresslevel=9,
    mtime=0,
)


def render_cockpit_html() -> str:
    """Return the self-contained dark-mode cockpit HTML bundle."""
    return _COCKPIT_HTML


def get_cockpit_bundle_gzip() -> bytes:
    """Return the deterministic gzip-compressed cockpit HTML bundle (< 16 KB)."""
    return _COCKPIT_GZIP
