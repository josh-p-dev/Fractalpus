# Live Swarm Cockpit

The Live Swarm Cockpit (`fractalpus/cockpit/` + `fractalpus/rsi/anomaly_and_synthesis.py`) is a pure Python 3.10+ stdlib observability and operator control surface for Fractalpus swarms. It provides append-only event streaming, materialized SQLite WAL metrics, loopback-only HTTP/1.1 + SSE serving, operator safety controls, adaptive anomaly detection, and advisory-only RSI proposal synthesis.

---

## 1. Architecture Overview

| Component | Module | Responsibility |
| --- | --- | --- |
| **`EventBus`** | `fractalpus/cockpit/event_bus.py` | Append-only JSONL ledger with batched `fsync` (`fsync_every_lines=10`, `fsync_interval_s=1.0`). Captures `ActorContext` synchronously via `contextvars.ContextVar` before any `await`. Performs crash-safe rename rotation (`flush -> fsync -> close -> os.replace -> optional gzip -> reopen`). Fans out to bounded `EventSubscriber` queues (`drop-oldest` backpressure emitting `overflow` frames with `dropped_count`, `total_dropped`, and `last_event_id`). |
| **`StateIndex`** | `fractalpus/cockpit/state_index.py` | Thread-safe materialized SQLite WAL index (`journal_mode=WAL`, `synchronous=NORMAL`, `temp_store=MEMORY`, `busy_timeout=5000`). Supports idempotent `ingest_event` / `ingest_batch` across `lanes`, `tasks`, `vitals_counters`, and `event_log` tables, plus fast `get_vitals()` and filtered `get_lanes(level=..., status=...)` queries. Accepts duck-typed `SwarmEvent` objects (`.to_dict()`) or plain dicts. |
| **`ControlPlane`** | `fractalpus/cockpit/controls.py` | Thread-safe atomic JSON/JSONL persistence under `state_dir`: worker leases (`leases.json`), fail-closed kill switch (`kill_switch.json`), live concurrency/effort throttle (`throttle.json`), two-phase rollback with active-worker `409 Conflict` guard (`checkpoints.json`, `rollbacks.jsonl`), append-only operator directives (`directives.jsonl`), and pure in-memory BFS blast-radius impact graph (`compute_impact_graph`, zero disk writes). |
| **`CockpitAnomalyMonitor`** | `fractalpus/cockpit/anomaly.py` | Bridges cockpit events to `AdaptiveAnomalyDetector` and optional `ProposalSynthesizer`. Retains a bounded deque of recent `AnomalyEvent`s (`max_alerts=200`) and optionally synthesizes proposals when `auto_synthesize=True` and the sanitized event type passes `validate_identifier()`. |
| **`AdaptiveAnomalyDetector`** | `fractalpus/rsi/anomaly_and_synthesis.py` | Sliding-window detector with dual-criteria warm-up (`warmup_min_samples=100` or `warmup_min_seconds=86400.0`) transitioning from `fallback` (`fallback_rate_threshold=5`) to `adaptive` z-score (`adaptive_z_threshold=3.0`), guarded by `min_count_floor=3` and independent per-event cooldowns (`cooldown_seconds=60.0`). |
| **`ProposalSynthesizer`** | `fractalpus/rsi/anomaly_and_synthesis.py` | Atomically writes strictly advisory JSON proposals into `.ops/rsi_proposals/` with `advisory_only: true` and `auto_commit: false`. Rejects unsafe identifiers and any path escaping the resolved proposals directory. |
| **`CockpitServer`** | `fractalpus/cockpit/server.py` | Pure stdlib `asyncio.start_server` loopback HTTP/1.1 + SSE server. Enforces peer IP, `Host`, and `Origin` validation, attaches strict security headers to every response, supports `Last-Event-ID` / `?last_event_id=` SSE resume, and serves gzip-negotiated HTML on `GET /`. |
| **`static_ui.py`** | `fractalpus/cockpit/static_ui.py` | Zero-bloat single-bundle dark-mode UI (`render_cockpit_html()`, `get_cockpit_bundle_gzip()`). Deterministic gzipped bundle strictly `<= 150 KB`, zero external CDN links, and XSS-safe DOM rendering (`document.createElement` + `textContent`). |

---

## 2. Component Flow Diagram

```mermaid
flowchart LR
    Swarm["Swarm Tasks (L0-L3)"] -->|"actor_context() + emit()"| EB["EventBus (JSONL Ledger)"]
    EB -->|"rotate_ledger()"| Arch["Rotated Archives (.jsonl / .gz)"]
    EB -->|"on_event / ingest_batch"| SI["StateIndex (SQLite WAL)"]
    EB -->|"on_event"| AM["CockpitAnomalyMonitor"]
    EB -->|"bounded SSE queues"| CS["CockpitServer (HTTP/1.1 + SSE)"]
    AM --> AD["AdaptiveAnomalyDetector"]
    AM -->|"auto_synthesize (optional)"| PS["ProposalSynthesizer"]
    PS -->|"advisory_only: true"| RP[".ops/rsi_proposals/"]
    SI -->|"get_vitals / get_lanes"| CS
    AM -->|"status / alerts / proposals"| CS
    CP["ControlPlane (JSON / JSONL)"] -->|"kill / throttle / rollback / directive / impact"| CS
    UI["static_ui.py (<= 150 KB gz)"] -->|"GET /"| CS
    CS -->|"127.0.0.1 / ::1 / localhost"| Op["Operator Browser / Client"]
```

---

## 3. HTTP + SSE API Contract

All JSON endpoints return `application/json`. `SECURITY_HEADERS` are attached to every response, including `400`, `403`, `404`, `405`, `409`, `500`, and `text/event-stream` responses.

| Method & Path | Query / Request Body | Success Response | Error / Special Statuses |
| --- | --- | --- | --- |
| `GET /` | Optional `Accept-Encoding: gzip` | `200 text/html; charset=utf-8` (gzipped via `get_cockpit_bundle_gzip()` with `Content-Encoding: gzip`, `Vary: Accept-Encoding` when accepted) | `403` security failure |
| `GET /api/vitals` | None | `200` JSON from `state_index.get_vitals()` (totals, cost breakdown, active lanes, `lanes_by_level`, `failure_streaks`, `correlation_breakdown`) | `403` security failure |
| `GET /api/lanes` | Optional `?level=&status=` | `200` JSON array from `state_index.get_lanes(level=..., status=...)` | `403` security failure |
| `GET /api/events` | Optional `Last-Event-ID` header or `?last_event_id=` | `200 text/event-stream; charset=utf-8` streaming SSE frames (`format_sse_frame`), including `overflow` frames and `: keepalive\n\n` on idle timeout | `403` security failure |
| `GET /api/anomalies` | None | `200` JSON `{"status": ..., "alerts": ..., "proposals": ...}` | `403` security failure |
| `POST /api/control/kill` | `{"action": "clear"}` or `{"reason": "...", "actor": "operator", "scope": "all"}` | `200` JSON kill-switch state (`active: true` or `active: false`) | `400` invalid JSON, `403` security failure |
| `POST /api/control/throttle` | `{"max_concurrency": int >= 1, "effort_level": "low"|"medium"|"high"|"auto", "actor": "operator"}` | `200` JSON updated throttle config | `400` invalid JSON or `ValueError` |
| `POST /api/control/rollback/preview` | `{"target_checkpoint": "..."}` | `200` JSON preview (`preview_token`, `affected_files`, `active_workers`, `can_apply`, `conflict_reason`) | `400` missing checkpoint, `404` unknown checkpoint (`KeyError`) |
| `POST /api/control/rollback/apply` | `{"target_checkpoint": "...", "preview_token": "..."}` (`preview_token` optional) | `200` JSON `{"status": "rolled_back", "mutated": true, ...}` | `404` unknown checkpoint (`mutated: false`), `409` active worker lease or invalid token (`mutated: false`) |
| `GET /api/control/directive` | Optional `?limit=` (default `100`) | `200` JSON `{"directives": [...]}` | `403` security failure |
| `POST /api/control/directive` | `{"text": "...", "target_lane": "all", "priority": "low"|"normal"|"high"|"urgent", "actor": "operator"}` | `200` JSON appended directive record | `400` invalid JSON or `ValueError` |
| `GET /api/graph/impact` | Optional `?root=` | `200` JSON ephemeral graph (`nodes`, `edges`, `root`, `impacted`, `depth_map`, `ephemeral: true`) | `403` security failure |
| `POST /api/graph/impact` | `{"edges": {"src": ["dst"]}, "root": "..."}` | `200` JSON ephemeral BFS blast-radius graph (`ephemeral: true`, zero disk writes) | `400` invalid JSON, `403` security failure |

Unknown routes return `404` JSON; unsupported HTTP methods on known routes return `405` JSON.

---

## 4. Security Invariants

1. **Loopback-only binding:** `CockpitServer` accepts only `127.0.0.1`, `::1`, `[::1]`, or `localhost`. Any other `host` raises `ValueError` at initialization.
2. **Proxy headers ignored / peer IP enforcement:** `X-Forwarded-For`, `Forwarded`, and `X-Real-IP` are completely ignored. The socket peer IP is parsed with `ipaddress.ip_address` (stripping `[`/`]` for IPv6) and must satisfy `ip.is_loopback` or be an IPv4-mapped loopback address; any other peer receives `403`.
3. **`Host` and `Origin` validation:** Every request must carry a `Host` header resolving to `127.0.0.1`, `localhost`, or `[::1]` with an optional valid port (`1..65535`). If `Origin` is present, it must use `http://`, target a loopback host with optional valid port, contain no userinfo (`@`), no query, no fragment, and have path `""` or `"/"`. Mismatches return `403`.
4. **Strict security headers:** Applied to every HTTP and SSE response:
   - `X-Content-Type-Options: nosniff`
   - `X-Frame-Options: DENY`
   - `Content-Security-Policy: default-src 'self' 'unsafe-inline'; connect-src 'self'`
   - `Referrer-Policy: no-referrer`
   - `Cache-Control: no-store`
5. **Active-worker rollback guard (`409 Conflict`):** `rollback_apply()` refuses to mutate checkpoints or append to `rollbacks.jsonl` while any non-expired worker lease exists (or when a supplied `preview_token` does not match `target_checkpoint`), returning HTTP `409` with `"mutated": false`.
6. **Strict identifier allowlist:** `validate_identifier()` enforces `^[a-z][a-z0-9_]{2,40}$`, rejecting path traversal (`../`), slashes, uppercase letters, short names, and empty strings with `ValueError`.
7. **Advisory-only RSI proposals:** `ProposalSynthesizer` writes exclusively inside `.ops/rsi_proposals/` (verified with `Path.resolve()` and `is_relative_to()`) using atomic temp-file replacement, always setting `"advisory_only": true` and `"auto_commit": false`.

---

## 5. Cost Semantics (`null` vs `0`)

`EventBus`, `SwarmEvent`, and `StateIndex` enforce strict three-way cost semantics so unmeasured telemetry is never silently treated as zero cost:

| Value | Meaning | Serialized JSON | `StateIndex` Accounting |
| --- | --- | --- | --- |
| `None` | Unmeasured / unknown cost | `null` | Increments `unmeasured_cost_events`; does not change `measured_cost_usd` or `zero_cost_events`. |
| `0` / `0.0` | Verified free event | `0.0` | Increments `zero_cost_events`; adds `0.0` to `measured_cost_usd`. |
| `int` / `float` (non-zero) | Measured cost in USD | numeric float | Adds `float(cost_usd)` to `measured_cost_usd`. |
| `bool` (`True` / `False`) | Invalid type (since `bool` subclasses `int`) | Rejected | Raises `TypeError` in `_validate_cost_usd`, `SwarmEvent`, `EventBus.emit`, and `StateIndex`. |

---

## 6. Quickstart (Python)

```python
import asyncio
from pathlib import Path

from fractalpus.cockpit import (
    ActorContext,
    CockpitAnomalyMonitor,
    CockpitServer,
    ControlPlane,
    EventBus,
    StateIndex,
    actor_context,
)
from fractalpus.rsi.anomaly_and_synthesis import (
    AdaptiveAnomalyDetector,
    ProposalSynthesizer,
)


async def main() -> None:
    work_dir = Path(".ops/cockpit_runtime")
    state_index = StateIndex(work_dir / "state.db")
    monitor = CockpitAnomalyMonitor(
        detector=AdaptiveAnomalyDetector(),
        synthesizer=ProposalSynthesizer(Path(".")),
        auto_synthesize=False,
    )

    def on_event(ev) -> None:
        state_index.ingest_event(ev)
        monitor.record_event(ev)

    bus = EventBus(work_dir / "events.jsonl", on_event=on_event)
    controls = ControlPlane(work_dir / "controls", event_bus=bus, state_index=state_index)
    server = CockpitServer(
        bus,
        state_index,
        controls,
        anomaly_monitor=monitor,
        host="127.0.0.1",
        port=0,
    )

    await bus.start()
    host, port = await server.start()
    print(f"Cockpit listening on http://{host}:{port}")

    with actor_context(ActorContext(actor_id="worker_a", level="L3", lane_id="lane_1")):
        await bus.emit("task_started", {"step": "init"}, cost_usd=None)
        await bus.emit("task_completed", {"step": "done"}, cost_usd=0.0)

    print("Vitals:", state_index.get_vitals())

    await server.stop()
    await bus.stop()
    state_index.close()


if __name__ == "__main__":
    asyncio.run(main())
```
