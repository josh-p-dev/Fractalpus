# Fractalpus Roadmap (`v5.6.2`) — `josh-p-dev/Fractalpus`

> Living roadmap synchronized deterministically from repository state via `python -B scripts/sync_living_docs.py --write` (zero network calls in CI).

<!-- FRACTALPUS:AUTOGEN:START -->
## Milestone Progress

| Release | Codename / Focus | State | Highlights |
| :--- | :--- | :--- | :--- |
| **`v4.0.0`** | **"FOOM" (Full Octopus Online Moment)** | Shipped | Unified `18`-crate 3-OS `fractalpus-native` static binary with SHA-256 verification and fail-closed Python fallback, Living MCP workspace targeting (`roots/list`), 3-Layer Anti-Brick Shield (`python -I -S -B` hook isolation canary, atomic A/B rollback, watchdog), silent `CREATE_NO_WINDOW` Windows subprocesses, and Real-RSI closed-loop evaluator cure. |
| **`v5.0.0`** | **"Sovereign Yin-Yang Native-First"** | Shipped | Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Per `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`). |
| **`v5.6.2`** | **Current Gen-2 Release Baseline** | **Shipped (Current)** | Active `v5.6.2` baseline (`149` CLI commands, `16` PCP roles, `29` skills, `18` native Blood crates; L0 `gemini-4-neon-xhigh`, L1 `gemini-helium-high`, L2 `gemini-helium-medium`, L3 `gemini-helium-medium`, Worker `gemini-helium-low`, coupling-based 1-hop sniper fast path). |
| **`v5.x / Future`** | **Downstream-Validated Unlocks & Consent-Gated Federation** | Planned | Hardware/Build Resource Leases (`gpu-render` / compiler locks), Non-Intrusive Child Milestones, Multimodal Visual/Audio QA Gates, Typed Cross-Lane Schema Contracts, and Consent-Gated Domain-Pack Federated Tablets / multi-repo federation. |

## Roadmap Graph

```mermaid
flowchart LR
    V4X["v4.x: FOOM - 18 Blood Crates, Anti-Brick Shield and Living MCP (josh-p-dev/Fractalpus)"]
    V50["v5.0: Pragmatic 3-Substrate (Python + Blood + Rust CUL)"]
    VCUR["v5.6.2: Current Gen-2 Living Organism Baseline"]
    VFUT["v5.x / Future: Resource Leases, QA Gates and Consent-Gated Federation"]

    V4X --> V50
    V50 --> VCUR
    VCUR --> VFUT
```

## Active Strategic Epics & Offline Provenance

- **`v4.x` — "FOOM" (Shipped):** Unified `18`-crate 3-OS `fractalpus-native` static binary (`v0.0.23`, SHA-256 verified via `scripts/dual_mode_dispatch.py`, Pareto verdict gating via `fractalpus/native_cutover/dispatcher.py` + `oracle_gate.py`, fail-closed Python fallback), Living MCP Server (`roots/list`), silent `CREATE_NO_WINDOW` Windows subprocesses, 3-Layer Anti-Brick Shield, Sharded CoS Pool, and Real-RSI evaluator cure.
- **`v5.0` — "Sovereign Yin-Yang Native-First" (Shipped):** Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel with subtractive parity cutover + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`). Honesty Ladder (`docs/FOOM_RECEIPT.md`): `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).
- **Unlimited Parallelism (`#unlimited` / `null` default):** Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`); bounded only by disjoint ownership and host resources, plus coupling-based 1-hop sniper fast path.
- **Hosted `jev-1.16.0` API vs `$0` Local Deterministic Tiers:** `jev-1.16.0` runs via the hosted HTTPS API (`https://api.typesafe.ai`, strictly optional with deterministic offline parity). Only local deterministic tiers (UIA, DXGI, DOM, SmartScripts) execute at `$0` local.
- **Hard Privacy Rail (Project Ghost Hands):** Real desktop and browser captures stay strictly local and private; the public repository contains approved synthetic artwork and sanitized SVGs only.
- **Offline Deterministic CI Parity (`josh-p-dev/Fractalpus`):** Synced offline with zero network calls via `python -B scripts/sync_living_docs.py --write`.
<!-- FRACTALPUS:AUTOGEN:END -->

---

## Downstream-Validated Unlocks & Authoritative Config Notes

- **`v4.x / Future` — Downstream-Validated Unlocks & Consent-Gated Federation:**
  - **Hardware/Build Resource Leases** (`gpu-render` / compiler locks) for contended host accelerators and build toolchains.
  - **Non-Intrusive Child Milestones** for clean wave tracking without noisy board churn.
  - **Multimodal Visual/Audio QA Gates** for automated media and rendering regression checks.
  - **Typed Cross-Lane Schema Contracts** to prevent payload drift across parallel specialist lanes.
  - **Consent-Gated Domain-Pack Federated Tablets** and opt-in multi-repo federation.
- **Authoritative Runtime Defaults ([`fractalpus.config.json`](../fractalpus.config.json)):**
  - **Sniper Fast Path:** Coupling-based 1-hop sniper fast path (`#unlimited` — no arbitrary file-count cap).
  - **Model Defaults (`fractalpus.config.json`):** `l0`: `gemini-4-neon-xhigh`, `l1`: `gemini-helium-high`, `l2`: `gemini-helium-medium`, `l3`: `gemini-helium-medium`, `l3_subagent` / `worker` / `subagent`: `gemini-helium-low`, `peer_sniper`: `gpt-6.3-astra` (disabled by default; opt-in only).
  - **Shift Budgets (`fractalpus.config.json`):** `150/175` turns (`900/1050` steps); `pcp_rotation_compactions`: `1`.
  - **Universal Banned Substrings:** `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen`.
  - **Pragmatic 3-Substrate Architecture:** Python orchestrator + native Blood hooks/kernel (`fractalpus-native/`) + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`.

## Documentation Navigation

- **Docs Hub:** [README.md](./README.md)
- **Guides:** [guide/README.md](./guide/README.md)
- **Reference:** [reference/README.md](./reference/README.md)
- **Research Archive:** [archive/research/README.md](./archive/research/README.md)
- **Canonical Docs:** [CAPABILITIES-AND-ROADMAP.md](./CAPABILITIES-AND-ROADMAP.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [AGENT-SETUP.md](./AGENT-SETUP.md) · [CHANGELOG.md](../CHANGELOG.md) · [llms.txt](../llms.txt)
