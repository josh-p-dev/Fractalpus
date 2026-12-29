# There Is No Spoon — P-3 World State & Action Channel Architecture

> **Status:** Design & core implementation (Issue #1098, Part of #1093)
> **Crate:** `fractalpus-ghost-hands` (`crates/fractalpus-ghost-hands/src/world_state/`)
> **Dependencies:** Zero external dependencies, zero `unsafe` in `world_state`.

## 1. Purpose

The P-3 "There Is No Spoon" layer decouples **what exists on the desktop** from **how actions are dispatched**. Instead of firing blind screen coordinates from a stale frame, callers operate against a generation-stamped `WorldState` and dispatch typed `ActionRequest`s through a fail-closed `ChannelRouter`.

## 2. Generation-Stamped Shared World State (`world_state::state`)

- **Identifiers:** `SurfaceId(u64)` and `ElementId(u64)` are strongly typed `Copy` newtypes.
- **Geometry:** `Rect { x, y, width, height }` and `TileCoord { tx, ty }`.
- **Entities:**
  - `SurfaceState` — `id`, `bounds`, `title`, `generation`, `visible`.
  - `ElementState` — `id`, `surface_id`, `bounds`, `role`, `name`, `generation`, `enabled`.
- **Monotonic Revision:** `WorldState::revision()` starts at `0` and increments strictly on every state mutation (`upsert_surface`, `remove_surface`, `upsert_element`, `remove_element`, `mark_dirty_rect`).
- **Per-Entity Generation Stamping:** Every `upsert_surface` / `upsert_element` stamps the entity's `generation` with the new monotonic `revision`, preventing ABA aliasing when entities are removed and re-inserted.
- **Staleness Check:** `WorldState::is_stale(expected_revision)` returns `true` whenever `expected_revision != self.revision`.
- **Cascading Surface Removal:** `remove_surface(id)` removes the surface and all child elements belonging to that surface, marking every removed entity's bounds dirty.

## 3. Dirty-Tile Tracking

`WorldState` partitions 2D desktop space into square tiles of configurable `tile_size: u32` using Euclidean division (`div_euclid`), so negative coordinates on multi-monitor layouts map cleanly to tile indices:

- **Insert:** marks the new entity's `bounds` dirty.
- **Move / Update:** marks both the **old** bounds (if replacing an existing entity) and the **new** bounds dirty.
- **Remove:** marks the removed entity's `bounds` dirty.
- **Empty Rects:** ignored (no tiles added).
- **Inspection & Consumption:** `dirty_tiles()` borrows the `BTreeSet<TileCoord>`; `drain_dirty_tiles()` returns and clears the set for incremental consumers.

## 4. Pluggable Action Channels (`world_state::channel`)

`ActionChannelKind` enumerates the dispatch mechanisms from most semantic/scoped to most general fallback:

1. `SemanticUia` — UI Automation / accessibility-tree semantic invoke.
2. `WindowMessage` — targeted window-message dispatch.
3. `VirtualDesktop` — isolated virtual desktop / surface-local input.
4. `SendInputFallback` — raw OS input fallback when higher-level channels are unavailable.

Every channel implements the `ActionChannel` trait (`kind`, `is_available`, `execute`) and receives an `&ActionRequest` and `&WorldState`, returning `Result<ActionOutcome, DispatchError>`.

## 5. Fail-Closed Safety Invariants

### Kill-Switch (`KillSwitch` / `AtomicKillSwitch`)
- `AtomicKillSwitch::default()` and `AtomicKillSwitch::new()` start **engaged (`true`)** — fail-closed by default.
- Callers must explicitly call `disarm()` before actions can dispatch.
- Calling `engage()` immediately blocks all subsequent dispatches.

### Surface Allowlist (`SurfaceAllowlist` / `StaticAllowlist`)
- `StaticAllowlist::default()` and `StaticAllowlist::new()` start **empty** — deny-all by default.
- Only `SurfaceId`s explicitly added with `allow(id)` (or `from_iter`) may receive actions.
- `revoke(id)` removes access immediately.

### Strict `ChannelRouter::dispatch` Gate Order
Every call to `ChannelRouter::dispatch(req, world)` enforces these gates in exact order:

1. **Kill-switch** — if engaged, return `Err(DispatchError::KillSwitchEngaged)`.
2. **Allowlist** — if `req.surface_id` is not allowed, return `Err(DispatchError::SurfaceNotAllowed(req.surface_id))`.
3. **Stale revision** — if `world.is_stale(req.expected_revision)`, return `Err(DispatchError::StaleRevision { expected, actual })`.
4. **Channel availability** — if no channel is registered for `req.channel` or `!channel.is_available()`, return `Err(DispatchError::ChannelUnavailable(req.channel))`.
5. **Execute** — invoke `channel.execute(req, world)`.

## 6. Honesty Ladder Status & Wave 6–13 Receipts

Summary of verified Wave 6, Wave 7, Wave 8, Wave 9, Wave 10, Wave 11, Wave 12, and Wave 13 evidence under `[MEGA-EPIC P]` (`#1093`):

| Issue / Commit | Status | Key Result / Notes |
|---|---|---|
| `#1152` (P-9c, `f459f600`) | `live_verified` | `PostMessageW` scaling: 1w=`133.477 kHz`, 2w=`56.843 kHz`, 4w=`50.377 kHz`, 8w=`45.391 kHz`, `0` drops, `cursor_stolen=false`, `foreground_stolen=false`. |
| `#1153` (P-9b, `aadcd86d`) | `measured` | `ghost-handsd` world-state: `29,751 Hz`, `torn_reads=0`, `p50=142.10us`, `p95=244.70us`, `p99=285.70us`. |
| `#1155` (P-9a, `a82398d3`) | `live_verified_with_blocker` | `85.13 Hz`, `cursor_stolen=false`, `foreground_stolen=true`. **Blocker:** Win32 `BUTTON` `InvokePattern::Invoke` stole foreground despite `SW_SHOWNOACTIVATE`. |
| `#1167` (`#1158`, `c6c944e2`) | `unit_verified` | `ActionChannelRouter` (`6/6` passed). |
| `#1168` (`#1159`, `338f5120`) | `live_verified` | Python `CuldClient` -> `ghost-handsd.exe` -> real Win32 `HWND_MESSAGE` multi-HWND `PostMessageW`: 1w=`5,529 Hz`, 2w=`24,075 Hz`, 4w=`16,297 Hz`, 8w=`9,324 Hz`, `0` drops, `cursor_stolen=False`, `foreground_stolen=False` (Rust `WorldState` + `MultiSurfaceArbiter`, `unit_verified`: 1s=`319k Hz`, 2s=`800.6k Hz`, 4s=`1.508M Hz`, 8s=`1.456M Hz`, `0` drops). |
| `#1174` (`#1169`, `a5bfc073`) | `unit_verified` | Exported `ActionChannelRouter` from `fractalpus-ghost-hands` with public API routing tests. |
| `#1175` (`#1170`, `c9fb52c0`) | `live_verified` | Wave 8 head-to-head visible-window (`SW_SHOWNOACTIVATE`) probe: `PostMessageW(BM_CLICK)` `94,268.48 Hz` (`p50=2 us`, `p95=7 us`, `p99=8 us`, `cursor_stolen=false 0/50`, `foreground_stolen=false 0/50`); `PostMessageW(WM_CHAR)` `144,508.67 Hz` (`p50=3 us`, `p95=4 us`, `p99=7 us`, `cursor_stolen=false 0/50`, `foreground_stolen=false 0/50`); `UIA InvokePattern` `226.70 Hz` (`p50=3,863 us`, `p95=7,605 us`, `p99=10,707 us`, `cursor_stolen=false 0/50`, `foreground_stolen=false 0/50`). |
| `#1186` (`#1179`, P-12a, `8d9491a5`) | `unit_verified` | Wave 9 `ghost-handsd` router protocol + `CuldClient` helpers (`ActionChannelRouter` + `PostMessageW` `BM_CLICK`/`WM_CHAR`): cargo `3/3` passed, pytest `3/3` passed. |
| `#1187` (`#1180`, P-12b, `c9beba06`) | `live_verified` | Wave 9 visible `SW_SHOWNOACTIVATE` multi-HWND `CuldClient` -> `ghost-handsd.exe`: `4w=528 Hz` (`drops=0`, `cursor_stolen=False`, `fg_stolen_by_self=True`), `8w=592 Hz` (`drops=0`, `cursor_stolen=True`, `fg_stolen_by_self=True`). |
| `#1196` (`#1192`, P-13b, `c65a1e68`) | `unit_verified` | Wave 10 `tests/test_culd_router_e2e.py` live `ghost-handsd.exe` smoke test (`6/6` pytest, `3/3` cargo test). |
| `#1197` (`#1191`, P-13a, `8e78fdfb`) | `live_verified` | Wave 10 visible `SW_SHOWNOACTIVATE` + `WS_EX_NOACTIVATE` multi-HWND: `4w=4,277 Hz` (`p50=460 us`, `drops=0`, `cursor_stolen=False`, `foreground_stolen=False`, `fg_stolen_by_self=False`); `8w=5,585 Hz` (`p50=720.90 us`, `drops=0`, `foreground_stolen=False`, `fg_stolen_by_self=False`; 1-px host cursor jitter). |
| `#1202` (`#1198`, P-14a, `4e0d8434f7b431d9031eac0695300c3bf47f271d`) | `unit_verified` | Wave 11 `virtual_desktop.rs` placement/teardown helper + tests (`7/7` `cargo test --test virtual_desktop`). |
| `#1206` (`#1199`, P-14b, `4cdf868a6c36d824b3e60c78ce07b80ae0071f50`) | `live_verified` | Wave 11 `scripts/cul_cdp_multitab_bench.py`: real Chrome on Windows 11 (`1t=517.41`, `2t=1,140.51`, `4t=4,339.36`, `8t=5,861.32 cmds/sec`, `0` errors, `per_tab_isolation_ok: true`); `unit_verified`: `11/11` pytest. |
| `#1216` (`#1212`, P-15c, `7adc59e786141dc0a62cea82bc5f62d04c1965e1`) | `docs_verified` | Wave 11 Honesty Ladder docs (merged). |
| `#1218` (`#1211`, P-15b, `91cf7db47873bccbf88af46813544eb68669565e`) | `live_verified` | Wave 12 real Chrome multi-tab CDP benchmark: `16t=3,579.21`, `32t=3,557.74 cmds/sec`, `0` errors, `per_tab_isolation_ok=true` (merged). |
| `#1217` (`#1210`, P-15a, **MERGED** `52f540ba0c2f750c5b173527c6ef2e07b95baef6`) | `live_verified` | Wave 12 virtual desktop placement/teardown: `foreground_stolen=false desktop_switched=false teardown_ok=true has_no_activate=true` (Wave 1–12 37/37 complete!). |
| `#1222` (sniper hotfix, `c96ce79476993c1f7672f1c2aa314add13eb0d8e`) | `unit_verified` | Removed `sys.path.insert` from `scripts/cul_cdp_multitab_bench.py` (merged). |
| `#1231` (`#1225`, P-16c, `672211082addb34d194b9b47940601f7ce044000`) | `docs_verified` | Wave 12 docs + `/research-plan` scout docs (merged). |
| `#1232` (`#1223`, P-16a, `4220c65fa08d469f7ca2a169c6016cca88187c0f`) | `unit_verified` | `scripts/cul_research_scout.py` parallel multi-tab CDP web research scout (`6 passed`, merged). |
| `#1233` (`#1224`, P-16b, `aba84cba749b4c207c4462aab2812ca707e7a363`) | `unit_verified` | `scripts/cul_jev_parser.py` Jev System-1 semantic parser & evidence filter (`5 passed`, merged). |

## 7. `/research-plan` Phase 1 Ghost Hands+Jev Scout

Phase 1 read-only scouts in `/research-plan` gather and compress multi-tab web research by invoking `scripts/cul_research_scout.py` and piping the captured page payloads through `scripts/cul_jev_parser.py`:

```text
Phase 1 scout -> scripts/cul_research_scout.py -> scripts/cul_jev_parser.py -> compressed research brief
```

Wave 14 runs the first real live multi-tab web research + Jev compression dogfood pass.

### Related Persistent Mega-Epics

- `[MEGA-EPIC Q]` (`#1226`) — Ghost Hands Dogfooding (parallel CDP web research, Jev semantic parsing, visual QA)
- `[MEGA-EPIC R]` (`#1227`) — Superhuman Foom Lab
