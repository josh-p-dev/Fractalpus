"""Zero-bloat single-bundle dark-mode UI for the Fractalpus Swarm Cockpit.

Pure Python 3.10+ stdlib only, zero external CDN links, zero machine-local paths,
and XSS-safe DOM rendering (``document.createElement`` + ``textContent`` only).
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
  display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:10px 16px;background:var(--bg-elev);border-bottom:1px solid var(--bd);flex-wrap:wrap;
}
.brand{display:flex;align-items:center;gap:10px;font-weight:700;font-size:15px}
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
.card{
  background:var(--bg-elev);border:1px solid var(--bd);border-radius:8px;padding:10px 12px;
}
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
  white-space:pre-wrap;word-break:break-word;margin-top:6px;max-height:140px;overflow:auto;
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
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>Fractalpus Swarm Cockpit</span>
    <span id="sse-pill" class="pill warn">SSE: connecting</span>
    <span id="kill-pill" class="pill ok">Kill Switch: clear</span>
  </div>
  <div class="row" style="margin:0">
    <span id="last-updated" class="pill">Updated: --</span>
    <button id="btn-refresh" type="button">Refresh</button>
  </div>
</header>

<div id="overflow-banner" class="banner" role="alert">
  <span id="overflow-text">SSE overflow detected.</span>
  <button id="btn-dismiss-overflow" type="button">Dismiss</button>
</div>

<main>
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
</main>

<script>
(function(){
  "use strict";
  var MAX_EVENTS = 60;
  var LEVEL_RANK = {L0:0, L1:1, L2:2, L3:3};
  var lastPreviewToken = null;
  var lastPreviewTarget = null;
  var sseReceived = 0;
  var refreshTimer = null;

  function $(id){ return document.getElementById(id); }

  function clearNode(el){
    while(el.firstChild){ el.removeChild(el.firstChild); }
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
    var pill = $("sse-pill");
    var es = new EventSource("/api/events");
    es.onopen = function(){
      pill.textContent = "SSE: live";
      pill.className = "pill ok";
    };
    es.onerror = function(){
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
  }

  $("btn-refresh").addEventListener("click", refreshAll);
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
    setMsg("kill-out", JSON.stringify(r.data, null, 2), r.ok ? "err" : "err");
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
    """Return the deterministic gzip-compressed cockpit HTML bundle (<= 150 KB)."""
    return _COCKPIT_GZIP
