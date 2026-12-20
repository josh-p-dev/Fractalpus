# Live Cockpit Dogfood & Visual QA (Wave 18-C)

Wave 18-C closes the loop between read-only fleet telemetry, the loopback-only Live Swarm Cockpit, `cul_pool` DOM/BM25F visual QA, and signed Wave 17/18 Federated Tablets. Everything remains pure Python stdlib on loopback (`127.0.0.1` / `::1` / `localhost`) with zero external CDN dependencies and fail-closed public hygiene scanning.

---

## 1. Overview & Architecture

```mermaid
flowchart LR
    Fleet["Read-Only Fleet Snapshots"] -->|"read-only ingest"| FB["Fleet Telemetry Bridge (#487)"]
    FB -->|"SwarmEvent / JSONL"| EB["EventBus & StateIndex"]
    EB -->|"HTTP/1.1 + SSE"| CS["CockpitServer (Loopback-Only)"]
    UI["static_ui.py (<= 150 KB gz)"] -->|"GET /"| CS
    CS -->|"127.0.0.1:<port>"| QA["live_cockpit_qa (DOM + BM25F)"]
    QA -->|"ElementStore (WAL + FTS5)"| ES["BM25F Retrieval Audit"]
    QA -->|"sanitized receipts"| FT["Federated Tablets (HMAC-SHA256)"]
    FT -->|"scan_bundle_hygiene()"| Out["<output_dir>/*.json"]
```

| Component | Module | Ownership / Status | Responsibility |
| --- | --- | --- | --- |
| **Fleet Telemetry Bridge** | `fractalpus/cockpit/fleet_bridge.py` | Sibling Wave 18-C lane `#487` | Read-only adapter feeding existing `state_index` and `event_bus` snapshots without mutating fleet state. |
| **Cockpit Server & UI** | `fractalpus/cockpit/server.py`, `static_ui.py` | Core cockpit (`#487` adds `/api/stream` + CLI) | Loopback-only HTTP/1.1 + SSE server, strict security headers, gzip HTML delivery (`<= 150 KB`). |
| **Live `cul_pool` Visual QA** | `fractalpus/cul/live_cockpit_qa.py` | Sibling Wave 18-C QA lane | DOM extraction, FTS5/BM25F indexing via `ElementStore`, HTML sanity audit, loopback security & SSE probes. |
| **Federated Tablets** | `fractalpus/federated_tablets.py` | Core + QA minting helper | Mints, HMAC-SHA256 signs, hygiene-scans, exports, reloads, and verifies Wave 17/18 knowledge bundles. |

---

## 2. Fleet Telemetry Bridge (`fractalpus/cockpit/fleet_bridge.py`)

`fractalpus/cockpit/fleet_bridge.py` is delivered in the sibling Wave 18-C lane `#487` alongside `/api/stream` and the `fractalpus cockpit serve` CLI.

- **Read-only architecture:** The bridge reads fleet state snapshots and feeds them into the cockpit's existing `state_index` and `event_bus` abstractions without mutating live fleet state, active worktrees, or board records.
- **Null-vs-`0` cost & telemetry semantics:** Missing or unreported metrics MUST remain `null` (`None` in Python) and MUST NEVER be coerced to `0`. Coercing unmeasured telemetry to `0` falsely implies free/zero usage or zero errors. The cockpit vitals surface separates these three buckets explicitly:
  - `#v-cost-meas` — cumulative measured cost in USD from events reporting numeric `cost_usd`.
  - `#v-cost-unmeas` — count of events where `cost_usd` is `null` (unmeasured / unknown).
  - `#v-cost-zero` — count of events explicitly verified at `0` / `0.0` USD.

---

## 3. `fractalpus cockpit serve` CLI & Loopback-Only Security Model

The `fractalpus cockpit serve` CLI entrypoint (loopback bind, port selection, clean shutdown) is delivered and owned by sibling lane `#487`; refer to that lane's CLI reference for its exact flags rather than assuming unverified options.

At the server layer, `fractalpus/cockpit/server.py` enforces strict loopback-only security invariants on every request:

1. **Loopback-only binding (`_ALLOWED_BIND_HOSTS`):** Only `127.0.0.1`, `::1`, `[::1]`, and `localhost` are accepted. Any non-loopback bind host raises `ValueError` at initialization.
2. **Peer IP enforcement (`validate_request_security(peer_ip, headers, *, bound_port=None)`):** Proxy headers (`X-Forwarded-For`, `Forwarded`, `X-Real-IP`) are completely ignored. The socket peer IP must be loopback (`127.0.0.1` / `::1`) or an IPv4-mapped loopback address.
3. **`Host` header validation:** `Host` is required and must match a loopback host with an optional valid port in `1..65535`. Whitespace and `@`, `?`, `#`, `\` characters are rejected.
4. **`Origin` header validation:** If `Origin` is present, it must use `http://`, target a loopback host, contain no userinfo, query, or fragment, and have path `""` or `"/"`. The literal `"null"` origin is rejected.
5. **Fail-closed `403` rejection:** Any non-loopback peer IP, `Host`, or `Origin` returns HTTP `403`.
6. **Strict response headers (`SECURITY_HEADERS`):** Attached to every HTTP and SSE response:
   - `X-Content-Type-Options: nosniff`
   - `X-Frame-Options: DENY`
   - `Content-Security-Policy: default-src 'self' 'unsafe-inline'; connect-src 'self'`
   - `Referrer-Policy: no-referrer`
   - `Cache-Control: no-store`
7. **Deterministic gzip HTML delivery:** `get_cockpit_bundle_gzip()` serves the single-bundle dark-mode UI (`<= 150 KB` gzipped), honoring `Accept-Encoding` quality values (including `q=0`) and emitting `Vary: Accept-Encoding`.
8. **SSE streaming:** `/api/events` (plus `/api/stream` delivered by sibling lane `#487`) streams `text/event-stream; charset=utf-8` with `: keepalive\n\n` on idle timeout and `X-Accel-Buffering: no`.

### HTTP + SSE Route Surface

| Method & Path | Purpose | Notes |
| --- | --- | --- |
| `GET /` | Single-bundle HTML UI | Gzip-negotiated via `get_cockpit_bundle_gzip()` (`<= 150 KB`). |
| `GET /api/vitals` | Aggregated vitals JSON | Includes `#v-cost-meas`, `#v-cost-unmeas`, `#v-cost-zero` backing counters. |
| `GET /api/lanes` | Filtered lane listing | Supports `?level=&status=`. |
| `GET /api/events` | SSE event stream | Supports `Last-Event-ID` / `?last_event_id=`; `/api/stream` delivered by `#487`. |
| `GET /api/anomalies` | Anomaly monitor snapshot | Returns `status`, `alerts`, and advisory `proposals`. |
| `POST /api/control/kill` | Engage / clear kill switch | Fail-closed operator safety control. |
| `POST /api/control/throttle` | Adjust concurrency / effort | Validates numeric bounds and effort enum. |
| `POST /api/control/rollback/preview` | Preview rollback plan | Returns `preview_token` and active-worker check. |
| `POST /api/control/rollback/apply` | Apply rollback | Returns `409` if active worker leases exist. |
| `GET/POST /api/control/directive` | Read / append directives | Append-only operator directive log. |
| `GET/POST /api/graph/impact` | Ephemeral blast-radius BFS | In-memory only (`ephemeral: true`, zero disk writes). |

---

## 4. Live `cul_pool` Visual QA (`fractalpus/cul/live_cockpit_qa.py`)

`fractalpus/cul/live_cockpit_qa.py` is delivered in the sibling Wave 18-C QA lane. Its frozen public API provides deterministic, headless DOM and BM25F verification against a running loopback cockpit:

- **`extract_cockpit_dom_elements(html)`** — stdlib `HTMLParser` extraction of interactive controls, headings, and panels into `ElementStore`-compatible records.
- **`index_cockpit_elements(html, *, db_path=":memory:", window_id="cockpit-ui", ...)`** — WAL/FTS5/BM25F indexing via `fractalpus.cul.element_store.ElementStore` (`ui_elements_meta` + `ui_elements_fts(role_tag, attrs, visible_text)`, weights `5.0, 3.0, 1.0`, `clarity_score = sqrt(gap_top2)`) and deterministic query retrieval verification. Reports `bm25f_query_latency_ms` (`median_ms`, `p95_ms`, `max_ms`, `total_ms`, `per_query_ms`).
- **`audit_cockpit_html_sanity(html)`** — verifies balanced `<script>` tags, CSP-safe structure, absence of console traps, `EventSource` SSE wiring, and presence of core panels (`#sse-pill`, `#kill-pill`, `#lanes-body`, `#events-body`, etc.).
- **`resolve_cul_cli_binary(cul_bin_path=None, *, repo_root=None)`** — resolves the Rust `cul_cli` binary in order: explicit `cul_bin_path` -> `FRACTALPUS_CUL_BIN` -> `CUL_CLI_BIN` -> repo-relative `crates/fractalpus-cul/target/{release,debug}/cul_cli(.exe)` -> `PATH`.
- **`probe_rust_dxgi_cul(*, cul_bin_path=None, hwnd=None, timeout=10.0, skip_cul_bin=False, screenshot_path=None, repo_root=None)`** — invokes `cul_cli` (`status` / `capture`) and reports backend, dimensions, dirty-tile counts, pixel hashes, and latency. Falls back gracefully in headless CI environments when `cul_cli` is missing or `--skip-cul-bin` is set.
- **`probe_native_bridge_roundtrip(origin="http://127.0.0.1")`** — verifies the length-prefixed native messaging protocol round-trip (`is_dxgi: false`; distinct from DXGI screen capture).
- **`run_cul_router_benchmark(html, *, db_path=":memory:", queries=None, app_origin="http://127.0.0.1", route_pattern="/")`** — exercises the real `ElementStore` + `PoolScheduler(paid_budget_usd=0.0)` + `CulModalityRouter` Tier `0 -> 1 -> 2` local resolution pipeline.
- **`run_live_cockpit_qa(base_url, *, timeout=5.0, db_path=":memory:")`** — executes loopback-only checks against `GET /`, `GET /api/vitals`, `GET /api/lanes`, SSE `GET /api/stream` (falling back to `/api/events`), HTTP `403` probes for evil `Host`/`Origin` headers, and a disposable non-mutating control smoke check.

CLI invocation:

```bash
python -m fractalpus.cul.live_cockpit_qa \
  --base-url http://127.0.0.1:<port> \
  --tablets-dir <output_dir> \
  --cul-bin <path> \
  --hwnd <hwnd> \
  --skip-cul-bin \
  --receipt-out <receipt_json> \
  --screenshot-out <screenshot_path> \
  --json
```

---

## 5. Signed Wave 17/18 Federated Tablets Workflow (`fractalpus.federated_tablets`)

The sibling QA lane provides `mint_and_verify_wave_tablets(output_dir, *, key_id="w18-dogfood-local-v1", signing_secret=None)` built on `fractalpus.federated_tablets`:

1. **Bundle creation (`FederatedBundle`):** Constructs structured, sanitized records for at least three Wave 17/18 tablets:
   - `w17_cockpit_sse_bridge`
   - `w18_cul_bm25f_visual_qa`
   - `w18_dogfood_singularity_loop`
2. **Detached signing (`PublisherKeyring`):** Computes HMAC-SHA256 detached signatures containing `algorithm`, `key_id`, and a 64-hex `digest`.
3. **Fail-closed hygiene scan (`scan_bundle_hygiene`):** Rejects bundles containing secrets, credentials, machine-local paths, RFC1918 private IPs, or sensitive key names before export.
4. **Export & round-trip check (`export_bundle`, `verify_bundle_integrity`):** Writes bundles to `<output_dir>`, reloads them from disk, and verifies signature digests and schema integrity.

> **Security note:** Ephemeral or caller-supplied signing secrets are never written into tablet payloads. Zero machine-local paths, usernames, or credentials are permitted in exported bundles.

---

## 6. Live Dogfood Proof Receipts

Sanitized metrics from the Wave 18-C live loopback verification run (`schema_version: "1.0"`, `wave: "w18-c"`):

| Receipt Item | Status | Value / Summary |
| --- | --- | --- |
| Cockpit Loopback Boot | Passed | `GET /`, `/api/vitals`, `/api/lanes` -> `200`; `1,403` lanes indexed; active Wave 18 lane `l2_w18b_org_bus` seen; server PID cleaned up |
| SSE Frame Receipt | Passed | `1` frame received (`id: 1582`) |
| Security & Rollback Probes | Passed | Non-loopback/evil `Host`/`Origin` rejected with HTTP `403`; rollback smoke check verified (`qa_passed: true`) |
| Rust DXGI `cul_cli` | Passed (`owned-demo`) | `status` exit `0` (`windows_live: true`), `capture` exit `0`; `dxgi_duplication` backend, `320x240`, `80/80` dirty tiles (`dirty_rect_hit: true`), latency `392.969 ms` (`abstained: false`) |
| Headless Edge Screenshot | Passed | Separate headless Edge render (`1280x800`, `105,880` bytes, exit `0`, `2,325.96 ms`, PID cleaned up) — *distinct from the `320x240` `owned-demo` DXGI capture above* |
| Native Bridge Round-Trip | Passed | Length-prefixed native messaging protocol (`is_dxgi: false`), `61`-byte frame, decoded keys `origin`, `seq`, `type` |
| `ElementStore` BM25F Audit | Passed | `58` elements indexed; `9/9` queries passed; latency median `0.2084 ms`, p95 `0.4087 ms`, max `0.4087 ms`, total `2.0389 ms` |
| `PoolScheduler` + `CulModalityRouter` | Passed | `9/9` scheduled & succeeded; `local_tier_hit_rate: 1.0` (`tier0: 0`, `tier1: 9`, `tier2: 0`, `tier3: 0`); `$0.0` spent (`paid_budget_usd: 0.0`, circuit `CLOSED`, `terminal_errors: 0`) |
| Signed Federated Tablets | Passed | `3/3` verified with `0` hygiene violations: `w17_cockpit_sse_bridge` (`knowledge_tablet`), `w18_cul_bm25f_visual_qa` (`knowledge_tablet`), `w18_dogfood_singularity_loop` (`eval_receipt`) |

> **Honesty note:** The Rust `cul_cli` DXGI probe ran in `owned-demo` mode against a `320x240` owned window (`dxgi_duplication`, `80/80` dirty tiles). The `1280x800` (`105,880`-byte) visual capture came from a separate headless Edge screenshot command, not from DXGI capture of the browser window. The native bridge round-trip exercises length-prefixed native messaging (`is_dxgi: false`).

---

## 7. Verification Commands

```bash
pytest -q tests/test_live_swarm_cockpit.py tests/test_cul_element_store_bridge.py tests/test_w18_live_cockpit_dogfood.py
python -B -c "import fractalpus.cul.live_cockpit_qa"
python -B scripts/check_public_hygiene.py
```
