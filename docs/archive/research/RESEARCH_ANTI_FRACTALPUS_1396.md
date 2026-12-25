# ADR/RFC: Anti-Fractalpus — Measured Overhead Audit & Flat Event-Sourced DAG Successor

- **Issue:** `#1396`
- **Epic:** `#1227`
- **Branch:** `research/anti-fractalpus-1396`
- **Base SHA:** `ac1c230`
- **Status:** Proposal / Red-Team Research (no production change)

---

## 1. Measured Overhead Audit

### Observed Receipts (from `ac1c230`)

| Surface | Files | Lines | Bytes | Notes |
| --- | ---: | ---: | ---: | --- |
| `pcp/` | 15 | — | 18,975 | `base.md` (1,853B), `l0.md` (2,415B), `l1.md` (2,276B), `l2.md` (2,398B), `l3.md` (1,426B), `worker.md` (666B), plus 9 role cards (505B–1,054B each) |
| `scripts/org_bus.py` | 1 | 6,371 | 297,473 | Conversation launcher, routing, and bus state |
| `scripts/org_bus_supervisor.py` | 1 | 4,831 | 212,869 | Supervision, watch, and retirement orchestration |
| `scripts/fractalpus_cli.py` | 1 | 7,439 | 344,238 | Top-level CLI surface |
| **Core bus/CLI subtotal** | **3** | **18,641** | **854,580** | Excludes additional helper modules |
| `hooks/fractal_topology_guard.py` | 1 | 4,078 | 189,850 | Tier enforcement & delegation guard |
| `hooks/session_start.py` | 1 | 1,716 | 85,221 | Session bootstrap & mission brief injection |
| `hooks/pcp_recovery_hook.py` | 1 | 1,299 | 60,977 | Post-compaction prompt recovery & rotation triggers |
| `hooks/symbol_guard_hook.py` | 1 | 1,023 | 40,905 | Symbol/AST guardrails |
| `hooks/tool_output_spooled_filter.py` | 1 | 822 | 34,378 | Output spooling and filtering |
| `hooks/dogfood_telemetry_hook.py` | 1 | 664 | 26,069 | Telemetry & graveyard capture |
| `hooks/post_tool_use.py` | 1 | 583 | 24,163 | Post-tool bookkeeping |
| `hooks/guard_universal_safety.py` | 1 | 570 | 26,902 | Safety rail checks |
| `hooks/wire_lexicon_guard.py` | 1 | 526 | 21,803 | Terminology/lexicon guard |
| `hooks/shift_staleness_guard.py` | 1 | 358 | 20,158 | Shift budget staleness checks |
| **Hooks subtotal** | **10** | **11,639** | **530,426** | Runs per-session / per-tool-call |
| **Measured total (scripts + hooks)** | **13** | **30,280** | **1,385,006** | Plus 15 `pcp/` files (18,975B) |

### Deductions

1. **Coordination tax on simple work:** Strict `L0 -> L1 -> L2 -> L3 -> worker` routing forces multiple LLM boot, prompt-injection, and handoff hops even when the actual edit is disjoint and `<4` files (the existence of the `launch-sniper` escape hatch is itself evidence of this tax).
2. **Cold-start latency & token tax:** Every tier boundary re-pays session bootstrap (`session_start.py`), topology checks (`fractal_topology_guard.py`), and PCP layer assembly (`pcp/`). Across 4 tiers, prompt overhead compounds before a single byte of code is changed.
3. **Rotation ceremony:** `pcp_recovery_hook.py` and `shift_staleness_guard.py` introduce shift-rotation choreography, handoff artifacts, and recursive archive hygiene to manage context growth caused largely by keeping multi-tier coordinators alive.
4. **Multi-registry drift surface:** 30,280 lines across `org_bus.py`, `org_bus_supervisor.py`, `fractalpus_cli.py`, and 10 hooks create multiple places where policy, topology rules, and state can diverge from live GitHub Issues/PR state.

### Rival Hypotheses (Where Current Overhead Pays for Itself)

1. **Retry-cascade prevention:** On tightly coupled, ambiguous epics, upfront tier decomposition and contract-freezing can prevent parallel workers from producing conflicting diffs that waste far more tokens in rebase/re-run loops.
2. **Context isolation:** Separate conversations prevent coordinator context pollution on long, multi-wave campaigns with many failing tests or large tool outputs.
3. **Hard safety rails:** `guard_universal_safety.py`, `fractal_topology_guard.py`, and `symbol_guard_hook.py` convert soft prompt instructions into deterministic checks, which matter more as model autonomy and swarm fan-out increase.

---

## 2. Competing Successor Architecture: Flat Event-Sourced Work-Market / DAG Scheduler

Instead of a 4-tier LLM management tree, replace middle-management LLM hops with deterministic software and an exception-only architect loop.

### Core Components

1. **Append-Only Event Log (Single Source of Truth):** One immutable stream of task events (`queued`, `leased`, `patch_submitted`, `ci_passed`, `ci_failed`, `conflict`, `escalated`, `merged`). No dual-write drift between local bus state, supervisor caches, and issue boards.
2. **Lease-Based Atomic Workers:** Stateless workers claim ready DAG nodes with expiring leases and explicit disjoint file-set locks. Workers emit patches + receipts directly; they do not spawn coordinators.
3. **Deterministic Merge / CI Daemon:** Runs tests, checks file-set disjointness, rebases/merges green PRs, and emits failure events with minimal reproducible logs.
4. **Exception-Only Architect Escalation:** An LLM architect is invoked *only* on genuine contract ambiguity, repeated lease failures, or cross-module interface conflicts — zero middle-management LLM hops on the happy path.

```mermaid
flowchart LR
    Log["Append-Only Event Log (Single Source of Truth)"]
    Sched["Deterministic DAG Scheduler (Lease + File Locks)"]
    W1["Atomic Worker A"]
    W2["Atomic Worker B"]
    W3["Atomic Worker C"]
    Merge["Deterministic Merge / CI Daemon"]
    Arch["Exception-Only Architect (Ambiguity / Conflicts Only)"]

    Log --> Sched
    Sched --> W1
    Sched --> W2
    Sched --> W3
    W1 -->|"Patch + Receipts"| Merge
    W2 -->|"Patch + Receipts"| Merge
    W3 -->|"Patch + Receipts"| Merge
    Merge -->|"merged / ci_failed"| Log
    Merge -->|"conflict / ambiguity"| Arch
    Arch -->|"Updated Contract / New DAG Nodes"| Log
```

---

## 3. Honest Trade-Off Table

| Dimension | Flat Event-Sourced DAG (Successor) | 4-Tier Fractalpus (`L0->L1->L2->L3`) | Winner |
| --- | --- | --- | --- |
| **Disjoint microtasks (`<4` files)** | Direct lease -> worker -> merge; near-zero LLM coordination overhead | Multi-hop boot and handoff unless bypassed via sniper | **Successor** |
| **Coupled ambiguous epics** | Risk of churning failed leases if DAG decomposition is underspecified | Explicit L1/L2 contract-locking reduces conflicting edits | **Fractalpus** |
| **Registry drift** | Single append-only event log; derived views only | Bus + supervisor + CLI + hooks + board can drift | **Successor** |
| **Failure isolation** | Lease expiry + stateless retry cleanly bounds worker failure | Good conversation isolation, but stalled coordinators need rotation | **Tie / Context-dependent** |
| **Human observability** | Queryable linear event stream and DAG state | Richer narrative per tier, harder to reconstruct global truth across chats | **Successor** (for state) / **Fractalpus** (for rationale) |
| **Cold-start latency** | Minimal worker prompt; no tier cascade | Pays bootstrap + PCP + topology guard per tier | **Successor** |

---

## 4. Companion Benchmark

A deterministic simulation and test suite accompany this RFC:

- **Simulator:** `benchmarks/anti_fractalpus_sim.py`
- **Tests:** `tests/test_anti_fractalpus_sim.py`
- **Usage:**
  ```bash
  python benchmarks/anti_fractalpus_sim.py --seed 42 --format text
  python benchmarks/anti_fractalpus_sim.py --seed 42 --format json
  ```

The simulator compares both architectures across two regimes:
1. **Disjoint microtask regime** — tests whether coordination tax dominates when tasks have non-overlapping file sets.
2. **Coupled ambiguous epic regime** — tests whether middle-tier contract decomposition offsets its hop tax by preventing conflict/retry cascades.

---

## 5. Migration Path & Falsification Criterion

### Reversible Pilot

Run the flat DAG scheduler strictly on **disjoint `<4`-file issue batches** (the same class of work currently pushed through `launch-sniper`), leaving coupled multi-module epics on the existing `L0->L1->L2->L3` path. Route all pilot outcomes through existing PR/CI gates so rollback is simply disabling the scheduler flag and returning to `fractalpus bus`.

### Falsification Criterion

**Kill the successor proposal** if, across a seeded benchmark run and/or a pilot of at least 20 disjoint `<4`-file tasks:
- It fails to reduce **median end-to-end latency and total coordination tokens by >= 30%** compared to Fractalpus, **OR**
- Its **conflict/retry rate exceeds Fractalpus by > 10 percentage points**, **OR**
- Any safety rail regression (forbidden path access, unverified merge, or lost task state) occurs under the reduced hook surface.
