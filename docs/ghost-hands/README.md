# Fractalpus Ghost Hands Lab & Offline Verification

Offline visualization and verification tooling for **Cross-Agent Transfer (`ghost_hands`)** traces using the `trace-v1` and `predict-v1` wire contracts.

## Ghost Hands v4 Runtime Summary (`v3.6.0` — Project Ghost Hands)

The Python Ghost Hands control plane (`fractalpus/ghost_hands/`) provides:
- **Prebuilt Zero-Rust Windows Release Assets:** `binary_installer.py` downloads `ghost-hands-cli.exe` / `ghost-handsd.exe` from allowlisted GitHub HTTPS release endpoints, verifies SHA-256 checksums before extraction, and installs atomically via `os.replace` — no local Rust toolchain required.
- **3-Tier Desktop Matrix & Real Chrome Swarm Bridge:** `desktop_matrix.py` (isolated Win32 `HDESK`, Watchable Virtual Desktops `2..N`, preemptible Foreground Co-Pilot) + `real_browser_bridge.py` / `cdp_channel.py` (loopback `127.0.0.1:9222`, dynamic/unbounded tabs, user tabs untouched).
- **Multi-App Choreographer & Procedural Cerebellum:** `choreographer.py` + `swarm_choreographer.py` (`ChoreographyGraph` DAG workflows) paired with `fractalpus/smartscripts/trajectory_cerebellum.py` and `cerebellum_compiler.py` for deterministic local replay with optional hosted `jev-1.16.0` API drift self-healing.
- **Tier A/B Safety & Hard Privacy Rail:** `tier_policy.py` enforces autonomous reversible Tier A vs fail-closed per-surface Tier B pauses and `.ops/ghost_hands_kill_switch`. Real desktop/browser captures stay strictly local/private outside git (`.ops/`, `.ops/captures/`, `*.ghost-hands-capture.png`, `*.ghost-hands-capture.mp4` gitignored); the public repo contains approved synthetic artwork/SVGs only.
- **Hosted-Jev Honesty:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional via `JEV_API_KEY` with deterministic offline parity). Only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.
- **Visual QA & Vision Pyramid:** `jev_vision_pyramid.py`, `visual_pr_gate.py`, `ab_diff_runner.py`, and `counterfactual_harness.py` (see [`../GHOST-HANDS.md`](../GHOST-HANDS.md) and [`../W23D_CUL_VISUAL_PR_GATE.md`](../archive/research/W23D_CUL_VISUAL_PR_GATE.md)).
- **Deterministic-First Routing & IPC:** `element_store.py`, `native_bridge.py`, `pool_scheduler.py`, `modality_router.py`, `cdp_channel.py`, and `ghost_handsd_client.py`.
- **Web RAG Scout Pipeline:** `scripts/ghost_hands_research_scout.py` -> `scripts/ghost_hands_jev_parser.py` for multi-tab CDP research and offline-safe Jev semantic compression.
- **Preserved Static Offline Lab:** `docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html` runs strictly offline under a zero-network CSP (`default-src 'none'; connect-src 'none'`). No background server or live daemon is required.

## 1. Quick Verification Commands

Run from the repository root:

```bash
node docs/ghost-hands/check.mjs --self-test
node docs/ghost-hands/replay-tests/run_replay_tests.mjs
```

- `check.mjs --self-test`: validates the `trace-v1` / `predict-v1` validator logic against built-in positive and negative cases.
- `run_replay_tests.mjs`: runs offline replay parity checks across fixtures to confirm validator-vs-viewer agreement.

## 2. Opening the Offline Lab

Open `docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html` locally in any modern browser.
- **Zero network access**: runs completely offline under a strict CSP (`default-src 'none'; connect-src 'none'`).
- **Loading traces**: use the file controls to load a `trace-v1` NDJSON file and an optional `predict-v1` JSON sidecar. Both are parsed strictly as inert data.
- **Built-in demos** (kept clearly separated):
  - **Cross-Agent Transfer Demo**: structured multi-agent handoff trace demonstrating `transfer` linkage and verification.
  - **Illustrative Seed Demo**: minimal synthetic walkthrough for exploring the timeline and state transitions.
- **Keyboard shortcuts**:
  - `ArrowLeft` / `ArrowRight`: step backward / forward one event.
  - `Home` / `End`: jump to the first / last event.
  - `Space`: play / pause timeline playback.

## 3. Wire Contracts (`trace-v1` & `predict-v1`)

### `trace-v1` (UTF-8 NDJSON, no BOM, one run per file, JSON Schema 2020-12)

Every line MUST contain the **exact 16 keys**:

| Key | Role |
|---|---|
| `v` | Schema version (`trace-v1`) |
| `run` | Run identifier (constant within a file) |
| `seq` | Strictly monotonic sequence number |
| `t_us` | Timestamp in microseconds |
| `source` | Event origin (e.g. `sim`, `qt`, `win_fixture`) |
| `agent` | Acting agent identifier |
| `task` | Task identifier |
| `seat` | Seat / slot identifier |
| `epoch` | Epoch counter |
| `scene` | Scene identifier |
| `target` | Target identifier |
| `branch` | Branch identifier |
| `approval` | Approval linkage reference (or `null` where unused) |
| `kind` | One of the 7 event kinds below |
| `ref` | Prior-event linkage reference (or `null` where unused) |
| `reason` | Structured reason string (or `null` where unused) |

#### Event Kinds (7)

| `kind` | Required Linkage | Key Invariants |
|---|---|---|
| `observe` | `ref: null`, `approval: null`, `reason: null` | Establishes observed state for subsequent choices/actions. |
| `approve` | `ref` -> prior `observe`, `approval: null` (or self-id per schema), `reason` optional/null | Records an approval event for a specific run/task/branch context. |
| `dispatch` | `ref` -> prior `observe`/`approve`, `approval` -> matching `approve`, `reason: null` | Dispatches an action; remains unresolved until matched by `verify` or `block`. |
| `verify` | `ref` -> prior `dispatch`, `approval` matching dispatch if required, `reason` per outcome | Independent confirmation closing a prior `dispatch`. |
| `block` | `ref` -> prior event, `approval` per context, `reason` non-empty | Explicitly records a blocked transition or gate failure. |
| `yield` | `ref` -> prior event, `approval` per context, `reason` non-empty | Releases ownership/seat cleanly without completion. |
| `transfer` | `ref` -> prior event, `approval` per context, `reason` non-empty | Hands off task/seat ownership across agents/epochs. |

### `predict-v1` (JSON sidecar)

Must contain the **exact 4 keys**:

| Key | Constraint |
|---|---|
| `v` | Schema version (`predict-v1`) |
| `run` | Must match the paired `trace-v1` `run` |
| `observe` | Reference to an `observe` event in the trace |
| `choices` | Array of `1..8` objects `{ branch, target, expect }` with **distinct** `branch` values |

### Outcome Distinction

- **`wrong_effects`**: transport-valid trace, but the observed/verified outcome fails the expected gate.
- **`unresolved_dispatches`**: transport-valid trace containing one or more `dispatch` events without a closing `verify`.
- **Transition rejection**: invalid event structure, missing/extra keys, broken `ref`/`approval` linkage, or violated sequence/invariant rules.

## 4. Honest Limits & Non-Claims

- **Time & Evidence Sources**:
  - `sim`: simulated clock and synthetic events.
  - `qt`, `win_fixture`: measured runtime callbacks from test harnesses.
  - `verify`: independent confirmations of prior dispatches.
- **No Unfounded Inference**: the lab and validator never infer pointer trajectories, pixel evidence, or physical throughput from missing fields.
- **Approvals Are Not Replay Authorization**: recorded `approve` events document historical trace state only and never authorize live or automated replay.

## 5. Rust Producer Interop Workflow (`W11-N`)

1. Place producer-emitted `trace-v1` NDJSON files (and optional `predict-v1` sidecars) under `docs/ghost-hands/fixtures/`.
2. Include a companion provenance metadata JSON alongside each fixture recording:
   - git SHA
   - exact command used to generate the trace
   - environment summary
3. Run both verification commands to confirm validator-vs-viewer parity:

```bash
node docs/ghost-hands/check.mjs --self-test
node docs/ghost-hands/replay-tests/run_replay_tests.mjs
```

## 6. `[MEGA-EPIC P]` (`#1093`) Waves 1–13 Docs & Receipts

Index of architecture docs and verification receipts produced under `[MEGA-EPIC P]` (`#1093`). Per the **Honesty Ladder**, each artifact is categorized strictly by its evidence level (`measured`, `unit_verified`, `live_verified`, or `blocked` / pending live checks):

### Design & Architecture

- [`THERE_IS_NO_SPOON_ARCHITECTURE.md`](../reference/THERE_IS_NO_SPOON_ARCHITECTURE.md) — P-3 generation-stamped `WorldState`, dirty-tile tracking, and pluggable `ActionChannelKind` (`SemanticUia`, `WindowMessage`, `VirtualDesktop`, `SendInputFallback`) with fail-closed `ChannelRouter` (Issue `#1098`, Part of `#1093`).

### `measured` (Real `--release` Binary & OS Loopback Runs)

| Document | Issue / PR | Scope | Key Result |
|---|---|---|---|
| [`BENCHMARK_RECEIPT.md`](../archive/research/ghost_hands/BENCHMARK_RECEIPT.md) | `#1096` | `ghost_hands_bench` (`--release`, `windows/x86_64`) | `124.08 Hz` subprocess (`ghost-hands-cli.exe status --json`, p50 `7.62 ms`) vs `11.27 MHz` (`11,266,843.93 Hz`) in-process `Seat::choose` vs `42.57 MHz` (`42,574,025.59 Hz`) 4T disjoint surfaces |
| [`CULD_IPC_RECEIPT.md`](../archive/research/ghost_hands/CULD_IPC_RECEIPT.md) | `#1108` | `ghost-handsd --bench` (`--release`, `127.0.0.1:0` TCP loopback, `TCP_NODELAY`) | `20,252 Hz` over real OS TCP loopback IPC (`10,000` iters, `493.78 ms`, p50 `44.60 us`, p95 `88.10 us`, p99 `110.80 us`) |
| `ghost-handsd` world-state (Wave 6 P-9b) | `#1153` (`aadcd86d`) | `ghost-handsd` world-state (`--release`) | `29,751 Hz`, `torn_reads=0`, `p50=142.10us`, `p95=244.70us`, `p99=285.70us` |

### `unit_verified` (In-Memory Harnesses, Adapters & Integration Tests)

| Document / Component | Issue / PR | Scope | Key Result |
|---|---|---|---|
| [`MULTI_WINDOW_DOGFOOD_RECEIPT.md`](../archive/research/ghost_hands/MULTI_WINDOW_DOGFOOD_RECEIPT.md) | `#1109` | `multi_window_dogfood` integration test (in-memory `CursorFreeStubChannel`) | `1,594,642 Hz` (`4` surfaces, `4` workers, `2,000` cursor-free actions in `1.2542 ms`); verifies parallel disjoint progress and serialized conflicting writes with monotonic generation stamps |
| `fractalpus/ghost_hands/ghost_handsd_client.py` | `#1115` / [PR `#1124`](https://github.com/josh-p-dev/Fractalpus/pull/1124) | Zero-dep persistent TCP `ghost-handsd_client` (Wave 3) | Merged (`c5576ff`); persistent `TCP_NODELAY` loopback client for `ghost-handsd` |
| [`E2E_CULD_BRIDGE_RECEIPT.md`](../archive/research/ghost_hands/E2E_CULD_BRIDGE_RECEIPT.md) | `#1129` / [PR `#1131`](https://github.com/josh-p-dev/Fractalpus/pull/1131) | Python `CuldClient` -> `ghost-handsd` keep-alive bench (Wave 4) | `1 passed, 1 skipped` (mock loopback passed; live `ghost-handsd.exe` skipped when release binary absent) |
| `fractalpus/ghost_hands/cdp_channel.py` | `#1127` / [PR `#1130`](https://github.com/josh-p-dev/Fractalpus/pull/1130) | Multi-tab cursor-free `CDPChannelManager` (Wave 4) | Merged (`0851c28`); `5 passed` in `tests/test_ghost_hands_cdp_channel.py` (`MockCDPTransport`) |
| `crates/fractalpus-ghost-hands/src/platform/virtual_desktop.rs` | `#1128` / [PR `#1132`](https://github.com/josh-p-dev/Fractalpus/pull/1132) | Virtual desktop descriptors & `MultiSurfaceRegistry` (Wave 4) | Merged (`03c8be2`); `4 passed` in `cargo test --test virtual_desktop` |
| `crates/fractalpus-ghost-hands/src/platform/uia_channel.rs` | `#1126` / [PR `#1133`](https://github.com/josh-p-dev/Fractalpus/pull/1133) | Cursor-free UIA `InvokePattern`/`ValuePattern` adapter (Wave 4) | Merged (`0f668cc`); `4 passed` in `cargo test --test uia_channel` (dry-run adapter) |
| [`MULTI_APP_UIA_CDP_DOGFOOD_RECEIPT.md`](../archive/research/ghost_hands/MULTI_APP_UIA_CDP_DOGFOOD_RECEIPT.md) | `#1141` (Wave 5) | Multi-app UIA & CDP dogfood receipt | `unit_verified` for UIA (`4/4`), virtual desktop (`4/4`), CDP (`5/5`); live OS UIA & live CDP (`127.0.0.1:9222`) remain `blocked` / unmeasured (`cursor_stolen: null`, `foreground_stolen: null`) |
| `ActionChannelRouter` (Wave 7) | `#1167` (`#1158`, `c6c944e2`) | Action channel router unit tests | `unit_verified`, `6/6` passed |
| `ActionChannelRouter` public export (Wave 8) | `#1174` (`#1169`, `a5bfc073`) | Export `ActionChannelRouter` from `fractalpus-ghost-hands` + public API routing tests | `unit_verified` |
| [`CULD_ROUTER_PROTO_RECEIPT.md`](../archive/research/ghost_hands/CULD_ROUTER_PROTO_RECEIPT.md) | `#1179` / [PR `#1186`](https://github.com/josh-p-dev/Fractalpus/pull/1186) (`8d9491a5`) | `ghost-handsd` router protocol + `CuldClient` helpers (Wave 9 P-12a) | `unit_verified`: `ActionChannelRouter` + `PostMessageW` (`BM_CLICK`/`WM_CHAR`), cargo `3/3` passed, pytest `3/3` passed |
| `tests/test_ghost-handsd_router_e2e.py` | `#1192` / [PR `#1196`](https://github.com/josh-p-dev/Fractalpus/pull/1196) (`c65a1e68`) | Live `ghost-handsd.exe` `ActionChannelRouter` E2E smoke test (Wave 10 P-13b) | `unit_verified`: `6/6` pytest, `3/3` cargo test |
| Rust `WorldState` + `MultiSurfaceArbiter` (Wave 7) | `#1168` (`#1159`, `338f5120`) | Multi-surface arbiter unit benchmark | `unit_verified`: 1s=`319k Hz`, 2s=`800.6k Hz`, 4s=`1.508M Hz`, 8s=`1.456M Hz`, `0` drops |
| `crates/fractalpus-ghost-hands/src/platform/virtual_desktop.rs` (Wave 11 P-14a) | `#1198` / [PR `#1202`](https://github.com/josh-p-dev/Fractalpus/pull/1202) (`4e0d8434f7b431d9031eac0695300c3bf47f271d`) | `virtual_desktop.rs` placement/teardown helper + tests (Wave 11 P-14a) | `unit_verified`: `7/7` `cargo test --test virtual_desktop` |
| `scripts/ghost_hands_cdp_multitab_bench.py` (Wave 11 P-14b) | `#1199` / [PR `#1206`](https://github.com/josh-p-dev/Fractalpus/pull/1206) (`4cdf868a6c36d824b3e60c78ce07b80ae0071f50`) | Multi-tab CDP benchmark harness unit tests (Wave 11 P-14b) | `unit_verified`: `11/11` pytest |
| `scripts/ghost_hands_cdp_multitab_bench.py` (sniper hotfix) | [PR `#1222`](https://github.com/josh-p-dev/Fractalpus/pull/1222) (`c96ce79476993c1f7672f1c2aa314add13eb0d8e`) | Sniper hotfix removing `sys.path.insert` from `scripts/ghost_hands_cdp_multitab_bench.py` | `unit_verified` / merged |
| `scripts/ghost_hands_research_scout.py` (Wave 13 P-16a) | `#1223` / [PR `#1232`](https://github.com/josh-p-dev/Fractalpus/pull/1232) (`4220c65fa08d469f7ca2a169c6016cca88187c0f`) | Parallel multi-tab CDP web research scout (Wave 13 P-16a) | `unit_verified`: `6 passed` |
| `scripts/ghost_hands_jev_parser.py` (Wave 13 P-16b) | `#1224` / [PR `#1233`](https://github.com/josh-p-dev/Fractalpus/pull/1233) (`aba84cba749b4c207c4462aab2812ca707e7a363`) | Jev System-1 semantic parser & evidence filter (Wave 13 P-16b) | `unit_verified`: `5 passed` |
| `tests/test_ghost_hands_e2e_pipeline.py` (Wave 16 `W16b`) | `#1226` / [PR `#1260`](https://github.com/josh-p-dev/Fractalpus/pull/1260) (**MERGED** `d891d0f`) | E2E CLI pipeline test suite (`scout -> jev_parser -> web_rag`) | `unit_verified`: `30 passed` |

### `live_verified` (Real OS Desktop / Live GUI Windows)

| Document | Issue / PR | Scope | Key Result |
|---|---|---|---|
| [`LIVE_WIN32_RECEIPT.md`](../archive/research/ghost_hands/LIVE_WIN32_RECEIPT.md) | `#1114` / [PR `#1125`](https://github.com/josh-p-dev/Fractalpus/pull/1125) | `ghost_hands_live_win32_proof` (`windows_live`, real Win32 `CreateWindowExW` + `PostMessageW`) | **`26937.6 Hz`** (`6000/6000` sent/received, `222.737 ms`), `cursor_stolen: false`, `foreground_stolen: false` |
| `PostMessageW` scaling (Wave 6 P-9c) | `#1152` (`f459f600`) | Real Win32 `PostMessageW` multi-worker scaling | 1w=`133.477 kHz`, 2w=`56.843 kHz`, 4w=`50.377 kHz`, 8w=`45.391 kHz`, `0` drops, `cursor_stolen=false`, `foreground_stolen=false` |
| Python `CuldClient` -> `ghost-handsd.exe` -> Win32 `HWND_MESSAGE` (Wave 7) | `#1168` (`#1159`, `338f5120`) | Real Win32 `HWND_MESSAGE` multi-HWND `PostMessageW` | 1w=`5,529 Hz`, 2w=`24,075 Hz`, 4w=`16,297 Hz`, 8w=`9,324 Hz`, `0` drops, `cursor_stolen=False`, `foreground_stolen=False` |
| Visible `SW_SHOWNOACTIVATE` `PostMessageW` vs `UIA` head-to-head probe (Wave 8) | `#1175` (`#1170`, `c9fb52c0`) | Real visible Win32 window (`50` iterations each) | `PostMessageW(BM_CLICK)`: `94,268.48 Hz` (`p50=2 us`, `p95=7 us`, `p99=8 us`, `cursor_stolen=false 0/50`, `foreground_stolen=false 0/50`); `PostMessageW(WM_CHAR)`: `144,508.67 Hz` (`p50=3 us`, `p95=4 us`, `p99=7 us`, `cursor_stolen=false 0/50`, `foreground_stolen=false 0/50`); `UIA InvokePattern`: `226.70 Hz` (`p50=3,863 us`, `p95=7,605 us`, `p99=10,707 us`, `cursor_stolen=false 0/50`, `foreground_stolen=false 0/50`) |
| [`VISIBLE_MULTI_HWND_BENCH_RECEIPT.md`](../archive/research/ghost_hands/VISIBLE_MULTI_HWND_BENCH_RECEIPT.md) | `#1180` / [PR `#1187`](https://github.com/josh-p-dev/Fractalpus/pull/1187) (`c9beba06`) | Visible `SW_SHOWNOACTIVATE` multi-HWND `CuldClient` -> `ghost-handsd.exe` (Wave 9 P-12b) | `4w=528 Hz` (`drops=0`, `cursor_stolen=False`, `foreground_stolen=True`, `fg_stolen_by_self=True`); `8w=592 Hz` (`drops=0`, `cursor_stolen=True`, `foreground_stolen=True`, `fg_stolen_by_self=True`) |
| Visible `SW_SHOWNOACTIVATE` + `WS_EX_NOACTIVATE` multi-HWND | `#1191` / [PR `#1197`](https://github.com/josh-p-dev/Fractalpus/pull/1197) (`8e78fdfb`) | Visible `SW_SHOWNOACTIVATE` + `WS_EX_NOACTIVATE` multi-HWND (Wave 10 P-13a) | `4w=4,277 Hz` (`p50=460 us`, `drops=0`, `cursor_stolen=False`, `foreground_stolen=False`, `fg_stolen_by_self=False`); `8w=5,585 Hz` (`p50=720.90 us`, `drops=0`, `foreground_stolen=False`, `fg_stolen_by_self=False`; 1-px host cursor jitter) |
| `scripts/ghost_hands_cdp_multitab_bench.py` (Wave 11 P-14b) | `#1199` / [PR `#1206`](https://github.com/josh-p-dev/Fractalpus/pull/1206) (`4cdf868a6c36d824b3e60c78ce07b80ae0071f50`) | Real Chrome on Windows 11 multi-tab CDP benchmark (Wave 11 P-14b) | `1t=517.41`, `2t=1,140.51`, `4t=4,339.36`, `8t=5,861.32 cmds/sec`, `0` errors, `per_tab_isolation_ok: true` |
| `scripts/ghost_hands_cdp_multitab_bench.py` (Wave 12 P-15b) | `#1211` / [PR `#1218`](https://github.com/josh-p-dev/Fractalpus/pull/1218) (`91cf7db47873bccbf88af46813544eb68669565e`) | Real Chrome on Windows 11 16-tab / 32-tab CDP benchmark (Wave 12 P-15b) | `live_verified`: `16t=3,579.21`, `32t=3,557.74 cmds/sec`, `0` errors, `per_tab_isolation_ok=true` |
| Virtual desktop placement/teardown (Wave 12 P-15a) | `#1210` / [PR `#1217`](https://github.com/josh-p-dev/Fractalpus/pull/1217) (**MERGED** `52f540ba0c2f750c5b173527c6ef2e07b95baef6`) | Live virtual desktop placement and teardown check (Wave 12 P-15a) | `live_verified`: `foreground_stolen=false desktop_switched=false teardown_ok=true has_no_activate=true` (Wave 1–12 37/37 complete!) |
| Wave 16 `W16a` live research scout + Jev fallback | `#1226` (`W16a`) | 3/3 real public docs URLs (`docs.python.org/3/library/asyncio.html`, `developer.mozilla.org/en-US/docs/Web/API/Document/readyState`, `docs.github.com/en/rest`) | `live_verified`: `SCOUT_EXIT=0`, `JEV_EXIT=0`, `7475 -> 489` chars (`93.46%` reduction), `kept=2, filtered=1`, `jev_mode=fallback` (`JEV_API_KEY` unset), `13 passed` |

### `docs_verified`

| Document / Component | Issue / PR | Scope | Key Result |
|---|---|---|---|
| `docs/ghost-hands/README.md` (Wave 11 P-15c) | `#1212` / [PR `#1216`](https://github.com/josh-p-dev/Fractalpus/pull/1216) (`7adc59e786141dc0a62cea82bc5f62d04c1965e1`) | Wave 11 Honesty Ladder docs | `docs_verified` / merged |
| `docs/ghost-hands/README.md` (Wave 13 P-16c) | `#1225` / [PR `#1231`](https://github.com/josh-p-dev/Fractalpus/pull/1231) (`672211082addb34d194b9b47940601f7ce044000`) | Wave 12 docs + `/research-plan` scout docs | `docs_verified` / merged |
| [`WAVE_14_15_HONESTY_LADDER_RECEIPT.md`](../archive/research/ghost_hands/WAVE_14_15_HONESTY_LADDER_RECEIPT.md) (`W16c`) | `#1226` / [PR `#1259`](https://github.com/josh-p-dev/Fractalpus/pull/1259) (**MERGED** `293f501`); PR `#1255` (`400023f`, `#1247`), PR `#1256` (`d330a72`, `#1248`), Issue `#1249` (OPEN) | Wave 14–15 Honesty Ladder receipts cross-link | `docs_verified` (`67 passed, 0 failed`); `#1255` 7 passed, `#1256` 12 passed; `#1249` open / not live-verified |
| [`WAVE_16_HONESTY_LADDER_RECEIPT.md`](../archive/research/ghost_hands/WAVE_16_HONESTY_LADDER_RECEIPT.md) | `#1226` (`W16a`–`W16c`) | Wave 16 Honesty Ladder receipts (`W16a` live fallback, `W16b` PR `#1260`, `W16c` PR `#1259`) | `docs_verified` |
| [`WAVE_17_HONESTY_LADDER_RECEIPT.md`](../archive/research/ghost_hands/WAVE_17_HONESTY_LADDER_RECEIPT.md) | `#1226` (`W17a`–`W17c`) | Wave 17 Honesty Ladder receipts (`W17a` live headless VQA `1361952`, `W17b` PR `#1267` `b28a6f9`, `W17c` PR `#1265` `5c75093`) | `docs_verified` |
| [`WAVE_18_HONESTY_LADDER_RECEIPT.md`](../archive/research/ghost_hands/WAVE_18_HONESTY_LADDER_RECEIPT.md) | `#1226` (`W18a`–`W18c` + `sniper_w17a_uri`) | Wave 18 Honesty Ladder receipts (`w18b_cache_dogfood` `2.92x` live TTL cache, PR `#1273` `cde0a39`, PR `#1272` `592aaba`, PR `#1277` `c283814`) | `docs_verified` |
| [`receipts/w14_w19_compounding_summary.md`](../archive/research/ghost_hands/receipts/w14_w19_compounding_summary.md) (`W20a`) | `#1226` (Waves 14–19) | Compounding milestone roll-up of W14–W19 receipts, PR SHAs, compression (`93.46%` -> `94.6%`), and cache speedups (`2.92x` -> `17.6x`) | `docs_verified` |

### `blocked` / Pending Live Checks

- Wave 6 `#1155` (P-9a, `a82398d3`): `live_verified_with_blocker` `85.13 Hz`, `cursor_stolen=false`, `foreground_stolen=true` (Win32 `BUTTON` `InvokePattern::Invoke` stole foreground despite `SW_SHOWNOACTIVATE`).
- Live browser CDP endpoint (`http://127.0.0.1:9222/json/version`): timed out after 2s during Wave 5 (`#1141`) verification.
- Live Python `CuldClient` -> `ghost-handsd.exe` E2E bench (`#1129`): skipped in [`E2E_CULD_BRIDGE_RECEIPT.md`](../archive/research/ghost_hands/E2E_CULD_BRIDGE_RECEIPT.md) when `target/release/ghost-handsd.exe` is absent.

## 7. `/research-plan` Phase 1 Ghost Hands+Jev Scout

Phase 1 scouts invoke `scripts/ghost_hands_research_scout.py` and pipe the gathered multi-tab web research output into `scripts/ghost_hands_jev_parser.py` to compress findings before planning:

```bash
scripts/ghost_hands_research_scout.py -> scripts/ghost_hands_jev_parser.py
```

Wave 14 runs the first real live multi-tab web research + Jev compression dogfood pass.

### Related Persistent Mega-Epics

- `[MEGA-EPIC Q]` (`#1226`) — Ghost Hands Dogfooding (parallel CDP web research, Jev semantic parsing, visual QA)
- `[MEGA-EPIC R]` (`#1227`) — Superhuman Foom Lab

## 8. Rollback Condition

All changes in this workstream are strictly scoped to `docs/ghost-hands/**`. To roll back, revert the `W11-O-2` commit or PR.
