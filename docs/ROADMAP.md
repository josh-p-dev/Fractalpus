# Fractalpus Roadmap (`v5.9.0`) — `josh-p-dev/Fractalpus`

> Living roadmap synchronized deterministically from repository state via `python -B scripts/sync_living_docs.py --write` (zero network calls in CI).

<!-- FRACTALPUS:AUTOGEN:START -->
## Milestone Progress

| Release | Codename / Focus | State | Highlights |
| :--- | :--- | :--- | :--- |
| **`v4.0.0`** | **"FOOM" (Full Octopus Online Moment)** | Shipped | Unified `19`-crate 3-OS `fractalpus-native` static binary with SHA-256 verification and fail-closed Python fallback, Living MCP workspace targeting (`roots/list`), 3-Layer Anti-Brick Shield (`python -I -S -B` hook isolation canary, atomic A/B rollback, watchdog), silent `CREATE_NO_WINDOW` Windows subprocesses, and Real-RSI closed-loop evaluator cure. |
| **`v5.0.0`** | **"Sovereign Yin-Yang Native-First"** | Shipped | Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Per `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`). |
| **`v5.9.0`** | **3-OS Native Ghost Hands & Gen-2 Release Baseline** | **Shipped (Current)** | Active `v5.9.0` baseline (`174` CLI commands, `16` PCP roles, `29` skills, `19` native Blood crates; 3-OS native Ghost Hands; L0 `gemini-4-neon-xhigh`, L1 `gemini-helium-high`, L2 `gemini-helium-medium`, L3 `gemini-helium-medium`, Worker `gemini-helium-low`, coupling-based 1-hop sniper fast path). |
| **`v6.5.0`** | **Autonomic Self-Driving Loop** | Planned | Closed-loop autonomous wave execution, self-healing CI and merge-train v2, adaptive gear transmission, non-intrusive child milestones, and zero-babysitting shift rotations. |
| **`v6.6.0`** | **Ghost Hands Unleashed (1,000+ Hz)** | Planned | Ultra-low-latency 3-OS native desktop and browser perception/actuation at 1,000+ Hz, hardware-accelerated capture, multimodal visual/audio QA gates, and hyper-parallel isolated session lanes. |
| **`v6.7.0`** | **Multi-Repo Federation & Adoption** | Planned | Consent-gated Domain-Pack Federated Tablets, cross-repo wave coordination, Hardware/Build Resource Leases (`gpu-render` / compiler locks), and frictionless org onboarding. |
| **`v7.0.0`** | **Pure-Blood S0 `<50ms` Core** | Planned | Full native Blood System-0 kernel and hook cutover targeting `<50ms` deterministic latency, typed cross-lane schema contracts, and zero-overhead local verification. |

## Roadmap Graph

```mermaid
flowchart LR
    V4X["v4.x: FOOM - 19 Blood Crates, Anti-Brick Shield and Living MCP (josh-p-dev/Fractalpus)"]
    V50["v5.0: Pragmatic 3-Substrate (Python + Blood + Rust Ghost Hands)"]
    VCUR["v5.9.0: 3-OS Native Ghost Hands & Gen-2 Baseline"]
    V65["v6.5.0: Autonomic Self-Driving Loop"]
    V66["v6.6.0: Ghost Hands Unleashed (1,000+ Hz)"]
    V67["v6.7.0: Multi-Repo Federation & Adoption"]
    V70["v7.0.0: Pure-Blood S0 <50ms Core"]

    V4X --> V50
    V50 --> VCUR
    VCUR --> V65
    V65 --> V66
    V66 --> V67
    V67 --> V70
```

## Active Strategic Epics & Offline Provenance

- **`v4.x` — "FOOM" (Shipped):** Unified `19`-crate 3-OS `fractalpus-native` static binary (`v0.0.23`, SHA-256 verified via `scripts/dual_mode_dispatch.py`, Pareto verdict gating via `fractalpus/native_cutover/dispatcher.py` + `oracle_gate.py`, fail-closed Python fallback), Living MCP Server (`roots/list`), silent `CREATE_NO_WINDOW` Windows subprocesses, 3-Layer Anti-Brick Shield, Sharded CoS Pool, and Real-RSI evaluator cure.
- **`v5.0` — "Sovereign Yin-Yang Native-First" (Shipped):** Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel with subtractive parity cutover + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`). Honesty Ladder (`docs/FOOM_RECEIPT.md`): `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).
- **Unlimited Parallelism (`#unlimited` / `null` default):** Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`); bounded only by disjoint ownership and host resources.
- **Coupling & Risk-Based Intelligence Routing:** Topology selection (1-hop sniper fast path vs. strict 4-tier `L0 -> L1 -> L2 -> L3 -> /swarm`) is decided by task coupling, blast radius, and risk — never by arbitrary integer file-count cutoffs.
- **Hosted `jev-1.16.0` API vs `$0` Local Deterministic Tiers:** `jev-1.16.0` runs via the hosted HTTPS API (`https://api.typesafe.ai`, strictly optional with deterministic offline parity). Only local deterministic tiers (UIA, DXGI, DOM, SmartScripts) execute at `$0` local.
- **Hard Privacy Rail (Project Ghost Hands):** Real desktop and browser captures stay strictly local and private; the public repository contains approved synthetic artwork and sanitized SVGs only.
- **Offline Deterministic CI Parity (`josh-p-dev/Fractalpus`):** Synced offline with zero network calls via `python -B scripts/sync_living_docs.py --write`.

## Authoritative Runtime Defaults ([`fractalpus.config.json`](../fractalpus.config.json))

- **Model Defaults:** `l0`: `gemini-4-neon-xhigh`, `l1`: `gemini-helium-high`, `l2`: `gemini-helium-medium`, `l3`: `gemini-helium-medium`, `l3_subagent` / `worker` / `subagent`: `gemini-helium-low`, `peer_sniper`: `gpt-6.3-astra` (disabled by default; opt-in only).
- **Topology Routing:** Intelligence-driven by coupling and blast radius (`#unlimited` / `null` concurrency caps across all tiers; zero file-count heuristics).
- **Shift Budgets:** `150/175` turns (`900/1050` steps); `pcp_rotation_compactions`: `1`.
- **Universal Banned Substrings:** `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen`.
- **Pragmatic 3-Substrate Architecture:** Python orchestrator + native Blood hooks/kernel (`fractalpus-native/`) + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`.
<!-- FRACTALPUS:AUTOGEN:END -->

---

## Documentation Navigation

- **Docs Hub:** [README.md](./README.md)
- **Guides:** [guide/README.md](./guide/README.md)
- **Reference:** [reference/README.md](./reference/README.md)
- **Research Archive:** [archive/research/README.md](./archive/research/README.md)
- **Canonical Docs:** [CAPABILITIES-AND-ROADMAP.md](./CAPABILITIES-AND-ROADMAP.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [AGENT-SETUP.md](./AGENT-SETUP.md) · [CHANGELOG.md](../CHANGELOG.md) · [llms.txt](../llms.txt)
