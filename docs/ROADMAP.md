# Fractalpus Roadmap (`v3.8.2`) — `josh-p-dev/Fractalpus`

> Living roadmap synchronized deterministically from repository state via `python -B scripts/sync_living_docs.py --write` (zero network calls in CI).

<!-- FRACTALPUS:AUTOGEN:START -->
## Milestone Progress

| Release | Codename / Focus | State | Highlights |
| :--- | :--- | :--- | :--- |
| **`v3.4.0`** | **Project Ghost Hands (MAX CUL v4)** | Shipped | 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + Hard Privacy Rail, Hosted `jev-1.16.0` Auto-Transmission Default-ON, Runtime Organ-Activation Audit, `/exorcise`, Anti-TDD-Slop 1-Shard CI. |
| **`v3.5.0`** | **2027 Swarm-Native Cellular Architecture** | Shipped | `fractalpus architect`, Rev 37/38 Autonomic Anti-Fossilization & Layer-4 Sleep Autophagy, SmartScripts v2 Hybrid DAG, Multi-App Ghost Hands Choreographer + 3-Axis Frontier Eval Arena. |
| **`v3.6.0`** | **Self-Dogfooded Cellular Monolith Surgery** | Shipped | Cellular Monolith Surgery (`specialization_selector.py`, `fractalpus_cli.py`, `org_bus.py`), Procedural Cerebellum Auto-Compiler, Live Emergent Cracked Squads + Hosted Jev Scorer, `fractalpus architect` CLI + `init` Amdahl Scan. |
| **`v3.7.0`** | **Box A+Z Frontier Singularity** | Shipped | `research_swarm` Main-Content Extractor & Bi-Temporal Prior-Art Pyramid, Non-Ceiling Self-Evolving Pareto Archive Loop (GEPA + Darwin Gödel Machine + AlphaEvolve), Ghost Hands 3-Tier Visual Grounding Cascade, Wave 11 Monolith Surgery. |
| **`v3.8.2`** | **Rev 40 QualityMaxx & Adaptive Sniper Baseline** | **Shipped (Current)** | Rev 40 QualityMaxx model defaults (`gemini-4-neon-xhigh`/`high`/`medium`, `gemini-helium-high`/`medium`), `#unlimited` parallelism with `sniper_max_files: 20`, and strict L0–L2 research-subagent topology enforcement. |
| **`v3.9.0`** | **The Awakened & Exorcised Organism** | In Progress | Full repository exorcism & truth-sync, E3 CLI domain consolidation, Living-Docs v2 config/slash-command SSOT generation, fail-closed doc drift guards, and Honesty Ladder `LIVE_VERIFIED` organ-wiring receipts. |
| **`v4.0.0`** | **Autonomous Multi-Repo Federation** | Planned | Autonomous multi-repo fleet federation, opt-in federated knowledge tablets, cross-repo merge-train orchestration, and self-verifying release pipelines. |

## Roadmap Graph

```mermaid
flowchart LR
    V340["v3.4.0: Project Ghost Hands (MAX CUL v4 and Auto-Transmission) - josh-p-dev/Fractalpus"]
    V350["v3.5.0: Swarm-Native Cellular Architecture and SmartScripts v2"]
    V360["v3.6.0: Cellular Monolith Surgery and Procedural Cerebellum"]
    V370["v3.7.0: Box A+Z Frontier Singularity and Wave 11 Surgery"]
    V382["v3.8.2: Rev 40 QualityMaxx and Adaptive Sniper Baseline"]
    V390["v3.9.0: The Awakened and Exorcised Organism"]
    V400["v4.0.0: Autonomous Multi-Repo Federation"]

    V340 --> V350
    V350 --> V360
    V360 --> V370
    V370 --> V382
    V382 --> V390
    V390 --> V400
```

## Active Strategic Epics & Offline Provenance

- **Unlimited Parallelism (`#unlimited` / `null` default):** Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`); bounded only by disjoint ownership and host resources, plus `topology.sniper_max_files: 20`.
- **Hosted `jev-1.16.0` API vs `$0` Local Deterministic Tiers:** `jev-1.16.0` runs via the hosted HTTPS API (`https://api.typesafe.ai`, auto-transmission default-ON with deterministic offline parity). Only local deterministic tiers (UIA, DXGI, DOM, SmartScripts) execute at `$0` local.
- **Hard Privacy Rail (Project Ghost Hands / `v3.4.0+`):** Real desktop and browser captures stay strictly local and private; the public repository contains approved synthetic artwork and sanitized SVGs only.
- **Offline Deterministic CI Parity (`josh-p-dev/Fractalpus`):** Synced offline with zero network calls via `python -B scripts/sync_living_docs.py --write`.
<!-- FRACTALPUS:AUTOGEN:END -->

---

## Forward Roadmap Horizons

| Horizon | Focus | Status | Scope |
| :--- | :--- | :--- | :--- |
| **`v3.8.2`** | **Shipped Release Baseline** | **Shipped** | Current baseline (`releases/download/v3.8.2/fractalpus-3.8.2-py3-none-any.whl`). |
| **`v3.9.0`** | **Exorcism, Distilled Docs & Stability** | **Planned** | Repository-wide Exorcism waves, distilled documentation hierarchy, drift/hygiene purge, and stability hardening. |
| **`v4.0.0`** | **Next-Generation Horizon** | **Planned** | Major architectural and reliability evolution building on the `v3.9.0` baseline. |

## Authoritative Config Notes (Rev 40 QualityMaxx)

Runtime defaults in [`fractalpus.config.json`](../fractalpus.config.json) are authoritative wherever generated text above is pending refresh:

- **Sniper Fast-Path Threshold:** `topology.sniper_max_files: 20` and `adaptive_topology.sniper_max_files: 20` (note: the autogen block above still displays `10` pending a `scripts/sync_living_docs.py` update).
- **Model Defaults (Rev 40 QualityMaxx):** `l0`: `gemini-4-neon-xhigh`, `l1`: `gemini-4-neon-high`, `l2`: `gemini-4-neon-medium`, `l3`: `gemini-helium-high`, `l3_subagent` / `worker` / `subagent`: `gemini-helium-medium`, `peer_sniper`: `gemini-4-neon-medium` (disabled by default; opt-in only).
- **Universal Banned Substrings:** `flash_lite`, `flash-lite`, `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `hydrogen`.

## Documentation Navigation

- **Docs Hub:** [README.md](./README.md)
- **Guides:** [guide/README.md](./guide/README.md)
- **Reference:** [reference/README.md](./reference/README.md)
- **Research Archive:** [archive/research/README.md](./archive/research/README.md)
- **Canonical Docs:** [CAPABILITIES-AND-ROADMAP.md](./CAPABILITIES-AND-ROADMAP.md) · [ARCHITECTURE.md](./ARCHITECTURE.md) · [AGENT-SETUP.md](./AGENT-SETUP.md) · [CHANGELOG.md](../CHANGELOG.md) · [llms.txt](../llms.txt)
