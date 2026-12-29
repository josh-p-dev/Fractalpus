# Fractalpus Capabilities & Roadmap (v5.6.2)

> **Single Source of Truth** for what is **Live Today in v5.6.2** versus what is **Planned on the Roadmap**. Deterministically synced via `python -B scripts/sync_living_docs.py --write` (zero network calls in CI).

---

<!-- FRACTALPUS:AUTOGEN:START -->
## Live Today (v5.6.2)

| Capability | What It Does & Why It's Powerful | Just Tell Your Agent... | Exact Command |
| :--- | :--- | :--- | :--- |
| **Unified `18`-Crate Native Blood Core (`fractalpus-native/`)** | Dual-mode native Blood (`v0.0.23`, typed `needs`/`fails` effects) across hooks, bus/comms, SmartScripts JIT, architect AST scanner, bi-temporal memory, quality gates, wire mesh, board/leases, oracle RSI (`NativeParetoOracle`), octopus brain, and MCP — SHA-256 3-OS release binaries with fail-closed Python fallback (`LIVE_VERIFIED` dual-mode cutover). | *"Check native Blood cutover status or run the Pareto oracle gate."* | `fractalpus native-cutover status` |
| **3-Layer Anti-Brick Shield** | Pure-stdlib Bucket-A hook law, `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py`), atomic A/B plugin staging with auto-rollback, and out-of-band watchdog (`fractalpus/autopilot/daemon_supervisor.py`) (`UNIT_VERIFIED` / `LIVE_VERIFIED` canary). | *"Run hook isolation diagnostics and verify plugin staging safety."* | `python -B -m fractalpus.hook_isolation_canary --plugin-root . --strict --json` |
| **Living MCP Server, C5 Arrival Tablets & Day-0 Awakening** | Zero-dep local MCP stdio server (`roots/list` workspace auto-resolution, unified Octopus tool surface), `<3s` `init --auto` stack profiling, C5 Arrival Tablets, and universal `.ops/capability_ledger.jsonl` telemetry (`LIVE_VERIFIED`). | *"Start the Living MCP server, profile this repo, or inspect arrival tablets."* | `fractalpus mcp serve` / `fractalpus init --auto` |
| **Sharded CoS Pool & Dual-Engine Cross-Harness Verification** | Sharded multi-LLM Chief-of-Staff pool (`fractalpus ship-sharded`) with atomic PR leases plus strictly opt-in cross-harness peer review (`codex` / `gpt-6.3-astra`; disabled by default — never blocks users without Codex) and Honesty-Ladder receipts (`LIVE_VERIFIED` opt-in). | *"Inspect sharded CoS pool leases or run opt-in cross-harness verification."* | `fractalpus ship-sharded status` / `fractalpus peer-review run --scope pr` |
| **Cellular Kernel, Procedural Cerebellum & Live Organ Audit** | Self-registering cellular CLI/bus/organ-probe architecture (`10` registered organ probes), Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Contention Radar, and `fractalpus exorcise` brownfield repo cleanup. | *"Run the cellular Amdahl scan, organ wiring audit, or exorcise stale drift."* | `fractalpus architect` / `fractalpus exorcise` |
| **SmartScripts v2 Hybrid DAG & Frontier Eval Arena** | Deterministic-first SmartScript v2 Hybrid DAG executor, Layer-4 Sleep Autophagy & Entropy Reaper, and 3-Axis Non-Ceiling Frontier Eval Arena with Honesty Ladder receipts. | *"Run the cellular architecture audit or SmartScripts v2 DAG pipeline."* | `fractalpus architect` / `fractalpus script list` |
| **Project Ghost Hands (MAX CUL v4)** | 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + Pragmatic 3-Substrate stack (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`) + Autonomic Tier A/B policy + **Hard Privacy Rail** (private local captures only; public repo contains approved synthetic artwork/SVGs only). | *"Drive desktop apps or parallel browsers with Ghost Hands under Tier A/B safety rails."* | `fractalpus hands status` / `fractalpus cul status` |
| **Config-Driven Model Routing (`fractalpus.config.json`)** | Live default tiers: L0 `gemini-4-neon-xhigh`, L1 `gemini-helium-high`, L2 `gemini-helium-medium`, L3 `gemini-helium-medium`, Worker `gemini-helium-low` (`shift_budgets`: L0 `150/175`, L1–L3 `150/175` turns) with auto-transmission gears (`eco` / `cruise` / `high` / `overdrive`). | *"Inspect active model tiers and auto-transmission gear routing."* | `fractalpus models show` / `fractalpus gear show` |
| **Sleep Consolidation & Living Brain Engine** | Auto-graveyard antibody injection, cognitive-trace to `$0` local SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation. | *"Run sleep consolidation and inspect recent graveyard antibodies."* | `fractalpus rsi cycle` / `fractalpus script list` |
| **RepoGraph Co-Change Disjoint Wave Planner & Box-A/Box-Z Tournament** | Incremental AST + co-change wave planner (`0` file overlaps) paired with Box-A/Box-Z speculative patch tournaments for safe parallel execution. | *"Plan disjoint parallel waves from the RepoGraph co-change index."* | `fractalpus status` / `fractalpus capabilities --json` |
| **Auto-CUL Visual PR Gate & MAX CUL v4 Offline Replay Lab** | Deterministic-first UI automation (`fractalpus/cul/`), Rust `crates/fractalpus-cul/` Win32/DXGI binaries, Playwright visual QA, and offline static `docs/cul/Fractalpus-CUL-Lab.html`. | *"Run the CUL visual QA gate or offline replay validator."* | `fractalpus cul visual-qa` / `node docs/cul/check.mjs --self-test` |
| **Hosted `jev-1.16.0` Auto-Transmission (default-ON) + `$0` Local Deterministic Tiers** | Hosted HTTPS API (`https://api.typesafe.ai`, model `jev-1.16.0`, `gear_state.auto_transmission` default-ON, with deterministic offline parity) for sub-200ms triage and vision; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [JEV-SETUP.md](./guide/JEV-SETUP.md). | *"Check hosted Jev API configuration or run deterministic offline parity."* | `fractalpus jev calibrate` / `fractalpus doctor --json` |
| **Unlimited Parallelism (`#unlimited` / `null` Default)** | Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1: null`, `max_parallel_l2_per_l1: null`, `max_workers_per_l2: null`, `max_parallel_l3_per_l2: null`, `max_subagents_per_l3: null`). Bounded only by disjoint file ownership and host resources. | *"Fan out all disjoint specialist slices without artificial slot caps."* | `fractalpus capabilities --json` |
| **Strict 4-Tier Parallel Specialists & 1-Hop Sniper Fast Path** | Hierarchical **L0 -> L1 -> L2 -> Mode A L3 -> Native `/swarm`** orchestration with strictly disjoint file ownership and isolated git worktrees, plus a coupling-based 1-hop sniper fast path for isolated/single-subsystem fixes (`#unlimited` — no file-count cap). | *"Spin up specialist workers on disjoint files, or use a 1-hop sniper for isolated fixes."* | `fractalpus dispatch --help` / `fractalpus bus launch-sniper` |
| **Automatic Context & Shift Rotation (`5x16` DRY PCP)** | Tracks token/turn budgets (`150/175` turns sub-L0, `150/175` turns L0), rotates stale shifts losslessly via `SHIFT_HANDOFF.md`/`.json`, and renders canonical Post-Compaction Prompts (**PCP `5x16`** matrix: 5 levels x 16 roles). | *"Check shift budgets and rotate to a fresh shift with a lossless handoff."* | `fractalpus pcp render` |
| **Living RSI & Hash-Sealed Receipts** | Closed-loop self-improvement (`fractalpus/rsi/`) with SHA-256 / HMAC-sealed holdout receipts (`fractalpus/holdout_gate.py`) and `SingularityArena` regression gating. | *"Check RSI status and verify hash-sealed holdout receipts."* | `fractalpus rsi status` / `fractalpus doctor --json` |
| **GitHub Issues & Project v2 Coordination** | Syncs Epics, native Sub-Issues, `level:L0..L3` labels, PR-closing links, and GitHub Project v2 status columns directly from the CLI. | *"Sync this epic and its sub-issues with the GitHub Project board."* | `fractalpus board sync` / `fractalpus project-sync` |
| **Cross-Family Peer Review (Strictly Opt-In)** | External `peer_sniper`, **Codex**, and **Claude Code** reviewers are disabled by default (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`) — zero silent external API calls. See [PEER-REVIEWERS.md](./reference/PEER-REVIEWERS.md). | *"Only if explicitly opted in, run a cross-family peer review on this PR diff."* | `fractalpus review --cross-family` |
| **Dad-Mode CLI & Live Probes (`149` Commands, Honesty Ladder)** | Single-command health, repair, and `LIVE_VERIFIED` capability probes across `149` top-level CLI commands, `29` bundled skills, `76` scripts, and `10` registered organ probes (`fractalpus status`, `doctor --fix`, `capabilities --verify-live`). | *"Check repo status, auto-fix safe drift, and run live capability probes."* | `fractalpus status` / `fractalpus doctor --fix` / `fractalpus capabilities --verify-live` |

---

## Planned Roadmap

Items below are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones — they are **not** yet shipped as default-on `v5.6.2` capabilities:

- **`v5.x / Future` — Downstream-Validated Unlocks & Consent-Gated Federation**: Hardware/Build Resource Leases (`gpu-render` / compiler locks), Non-Intrusive Child Milestones, Multimodal Visual/Audio QA Gates, Typed Cross-Lane Schema Contracts, and Consent-Gated Domain-Pack Federated Tablets / multi-repo federation.

For full milestone details, Mermaid roadmap graph, and architectural invariants, see [ROADMAP.md](./ROADMAP.md).
<!-- FRACTALPUS:AUTOGEN:END -->

---

## Ground-Truth Runtime Defaults (`fractalpus.config.json`)

Runtime defaults live in [`fractalpus.config.json`](../fractalpus.config.json) (release wheel: `releases/download/v5.6.2/fractalpus-5.6.2-py3-none-any.whl`; latest: `https://github.com/josh-p-dev/Fractalpus/releases/latest`):

- **Sniper Fast Path:** Coupling-based 1-hop sniper fast path (`#unlimited` — no arbitrary file-count cap).
- **Live Model Defaults (`fractalpus.config.json`):** `l0`: `gemini-4-neon-xhigh`, `l1`: `gemini-helium-high`, `l2`: `gemini-helium-medium`, `l3`: `gemini-helium-medium`, `l3_subagent` / `worker` / `subagent`: `gemini-helium-low`, `peer_sniper`: `gpt-6.3-astra` (disabled by default; opt-in only).
- **Shift Budgets (`fractalpus.config.json`):** `150/175` turns (`900/1050` steps); `yellow_transcript_mb` / `red_transcript_mb`: `1.5` / `2.5`; `pcp_rotation_compactions`: `1`.
- **Universal Banned Model Substrings:** `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen`.
- **Pragmatic 3-Substrate Architecture:** Python orchestrator + native Blood hooks/kernel (`fractalpus-native/`, subtractive parity cutover, fail-closed Python fallback) + Rust `crates/fractalpus-cul/` for Win32/DXGI. Experimental Mojo is losslessly archived at git tag `archive/experimental-mojo`.
- **Honesty-Ladder `docs/FOOM_RECEIPT.md` State:** `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED**; 12-cluster live holdout **FALSIFIED** (`e < 20`).
- **Evidence Standard:** Verify capabilities with live or offline command receipts (`fractalpus status`, `fractalpus doctor --json`, `fractalpus capabilities --verify-live`) rather than unverified multipliers or stale static counts.

## Documentation Navigation

- **Docs Hub:** [README.md](./README.md)
- **Guides:** [guide/README.md](./guide/README.md)
- **Reference:** [reference/README.md](./reference/README.md)
- **Research Archive:** [archive/research/README.md](./archive/research/README.md)
- **Canonical Docs:** [ARCHITECTURE.md](./ARCHITECTURE.md) · [AGENT-SETUP.md](./AGENT-SETUP.md) · [ROADMAP.md](./ROADMAP.md) · [CHANGELOG.md](../CHANGELOG.md) · [llms.txt](../llms.txt)
