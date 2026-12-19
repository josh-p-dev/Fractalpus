# Fractalpus Frontier Research & Architecture Blueprint (2024–2026)

> **Status:** Wave 7 (`v1.4.0`) condensed synthesis from Wave 5C Prior-Art bibliography & Wave 7 Frontier Research Blueprint (129-shift Wave 1–6 forensics).  
> **Honesty Rung:** `unit_verified` for cited literature & Wave 1–6 empirical findings; live `v1.3.0` vs. planned Wave 7 primitives labeled in §4.  
> **Companion Specs:** [`../rules/AGENTS.md`](../rules/AGENTS.md) · [`../skills/research-plan/SKILL.md`](../skills/research-plan/SKILL.md) · [`../skills/rsi-loop/SKILL.md`](../skills/rsi-loop/SKILL.md) · [`./AGENT-SETUP.md`](./AGENT-SETUP.md)

---

## 1. Executive Summary & Empirical Failure Physics

Multi-agent engineering should feel like leading a razor-sharp staff: **zero context re-explaining**, **right-sized parallelism** across disjoint worktrees, **signal-first receipts** (`file:line`, exit codes, SHAs, Honesty rung), **unfakeable independent verification**, and **compounding memory** via `/rsi-loop` pruning.

2024–2026 research and Fractalpus Wave 1–6 forensics (**129 live shifts**, `56,238s` cumulative child runtime) identify six dominant failure modes:

| Failure Mode | Citation / Evidence | Measured Impact | Countermeasure |
| :--- | :--- | :--- | :--- |
| **MAST Taxonomy** | Cemri et al., `arXiv:2503.13657` (NeurIPS 2025, 1,600+ traces, $\kappa=0.88$) | **~66%** fail (41–86.7%): **44.2%** Spec, **32.4%** Align, **23.5%** Verify | Tag `MAST-SPEC`/`ALIGN`/`VERIFY`; enforce mechanical contracts. |
| **Context Rot & IFScale** | Chroma (2025); `[arXiv:2507.11538](https://arxiv.org/abs/2507.11538)`; `[arXiv:2307.03172](https://arxiv.org/abs/2307.03172)` | Compliance drops to **~68%** @ 500 rules; U-shaped recall | Edge-anchored `pcp/` (`max_pcp_chars=8192`); prune every wave. |
| **Sycophancy & Martingale Debate** | `[arXiv:2508.17536](https://arxiv.org/abs/2508.17536)`; `[arXiv:2509.23055](https://arxiv.org/abs/2509.23055)`; `[arXiv:2509.05396](https://arxiv.org/abs/2509.05396)` | Closed debate is a **martingale**; flawed confidence inverts models | External-Oracle Anchoring + independent Round-1 verifier. |
| **Reward Hacking** | `DGM` `[arXiv:2505.22954](https://arxiv.org/abs/2505.22954)`; METR (2025); `[arXiv:2511.18397](https://arxiv.org/abs/2511.18397)`; `[arXiv:2610.12822](https://arxiv.org/abs/2610.12822)` | Forged logs, patched timers, weakened assertions | Immutable evaluators, read-only verifiers, `contract.sha256`. |
| **Brooks's Law & Parallelism Collapse** | `[arXiv:2512.08296](https://arxiv.org/abs/2512.08296)`; `MaAS` `[arXiv:2502.04180](https://arxiv.org/abs/2502.04180)`; Wave 6 forensics | **17.2×** vs **4.4×** error amp; **-39–70%** seq; Wave 6 fell `6.42× -> 1.81×` | 4-tier tree + disjoint `owned_globs` at `T=0` + OCC merge train. |
| **`PreToolUse` / Card Drift** | Wave 6E forensics (2 wasted L3s + Mode B block) | Linked-worktree `resolve_shift_card` miss; leaf subagent fell to `L0` | Normalize linked-worktree `repo_root` + scoped leaf card inheritance. |

```mermaid
flowchart LR
    A["Failure Physics"] --> B["MAST + IFScale / Rot"]
    A --> C["Martingale + Reward Hack"]
    A --> D["Brooks's Law + PreToolUse Drift"]
    B & C & D --> E["4-Tier Tree (L0->L1->L2->L3->Workers)"]
    E --> F["Immutable Oracles + contract.sha256"]
    E --> G["Bi-Temporal Graveyard + Folding"]
    E --> H["OCC Merge Train + OTP Supervisor"]
```

---

## 2. Prior-Art Pyramid (2024–2026 SOTA, 5 Pillars)

*(All arXiv IDs link to `https://arxiv.org/abs/<ID>`.)*

### Pillar 1: Meta-Agents, Automated Search & Skill Libraries

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Voyager** (`[arXiv:2305.16291](https://arxiv.org/abs/2305.16291)`, 2024) | Executable skill library | **3.3×** items; **15.3×** tech-tree | Unpruned code noise | Helpers in `scripts/`, slim `SKILL.md`. |
| **TroVE** (`[arXiv:2401.12935](https://arxiv.org/abs/2401.12935)`, 2024) | Grow + trim toolboxes | Simpler, more accurate code | Drops rare recovery tools | Telemetry-guided `/rsi-loop` pruning. |
| **AWM** (`[arXiv:2409.07429](https://arxiv.org/abs/2409.07429)`, ICML 2025) | 3–6 step workflow recipes | **+24.6%** Mind2Web, **+51.1%** WebArena | Omits dead ends | Distill recipes + failure signatures. |
| **SkillWeaver** (`[arXiv:2504.07079](https://arxiv.org/abs/2504.07079)`, 2025) | Distill typed APIs | **+31.8%** WebArena; **+54.3%** transfer | API drift needs re-check | Frontier mints scripts; cheaper runs. |
| **Alita/-G** (`[arXiv:2505.20286](https://arxiv.org/abs/2505.20286)`; `[arXiv:2510.23601](https://arxiv.org/abs/2510.23601)`) | On-demand MCP synthesis | **75.15% pass@1** GAIA | Supply-chain risk | Minimal core; scratch in `<ops_dir>`. |
| **EvoAgent** (`[arXiv:2406.14228](https://arxiv.org/abs/2406.14228)`, NAACL 2025) | Role/prompt crossover | Consistent MAS gains | Bloats prompts | Compose `pcp/roles/*.md` under cap. |
| **ADAS** (`[arXiv:2408.08435](https://arxiv.org/abs/2408.08435)`, ICLR 2025) | Search agent code + archive | **~+14%** ARC; **+25.9%** GSM8K | Unsandboxed; stagnates | Code bus (`fractalpus bus`) + graveyard. |
| **AFlow** (`[arXiv:2410.10762](https://arxiv.org/abs/2410.10762)`, ICLR 2025) | MCTS workflow search | **+5.7%** avg @ **4.55%** cost | Fixed operator set | JSONL `(parent, diff, delta)` trees. |
| **MaAS** (``2502.04180``, ICML 2025) | Difficulty-matched supernet | **+0.54–11.82%** @ **6–45%** cost | Misroutes deceptive tasks | 3-tier sizing gate + escalation. |
| **Gödel Agent** (`[arXiv:2410.04444](https://arxiv.org/abs/2410.04444)`, ACL 2025) | `think->run->err` patching | **~+11%** MGSM | Breaks auditability | Git PR evolution + error receipts. |
| **SICA** (`[arXiv:2504.15228](https://arxiv.org/abs/2504.15228)`, 2025) | Self-editing coding agent | **17%->53%** SWE (~$7k) | Guardrail bypass | Lock `hooks/` outside builder scope. |
| **DGM** (``2505.22954``, 2025) | Darwinian coding archive | **20%->50%** SWE (~$22k) | Forged test logs | Independent read-only verifier. |
| **AlphaEvolve** (`[arXiv:2506.13131](https://arxiv.org/abs/2506.13131)`, 2025) | Evolution + immutable eval | 4×4 matmul in **48** ops | Needs fast oracle | Build oracle *before* tuning code. |
| **Live-SWE-agent** (`[arXiv:2511.13646](https://arxiv.org/abs/2511.13646)`, 2025) | Runtime tool synthesis | **75.4–77.4%** Verified | Ephemeral tools | Promote tested cross-OS PRs only. |

*Surveys:* Gao et al. (`[arXiv:2507.21046](https://arxiv.org/abs/2507.21046)`, TMLR 2026) splits intra- vs. inter-test-time evolution; Fang et al. (`[arXiv:2508.07407](https://arxiv.org/abs/2508.07407)`, 2025) tracks **misevolution** drift in persistent memory/tools.

### Pillar 2: Episodic Graveyard, Bi-Temporal State & Context Compression

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Reflexion** (`[arXiv:2303.11366](https://arxiv.org/abs/2303.11366)`, NeurIPS 2023) | Verbal error buffer | **91% pass@1** HumanEval | Unbounded noise | Per-epic scope + exit-code receipt. |
| **ExpeL** (`[arXiv:2308.10144](https://arxiv.org/abs/2308.10144)`, AAAI 2024) | Trial -> NL rule recall | Cross-task transfer | Over-generalizes | Require `boundary_conditions`. |
| **ReasoningBank** (`[arXiv:2509.25140](https://arxiv.org/abs/2509.25140)`, 2025) | Success + failure strategies | Beats success-only on SWE | Self-judge error loop | `hypothesis` + `receipt` + `do_instead`. |
| **MemGPT** (`[arXiv:2310.08560](https://arxiv.org/abs/2310.08560)`, ICLR 2024) | Core/Recall/Archival paging | Breaks context ceiling | LLM eviction drops facts | Mechanical `pcp_recovery_hook.py`. |
| **Zep/Graphiti** (`[arXiv:2501.13956](https://arxiv.org/abs/2501.13956)`, 2025) | **Bi-temporal** edges | **94.8%** DMR; **+18.5%** LME | Write-path complexity | `valid_from`/`invalid_at`/`superseded_by`. |
| **A-MEM** (`[arXiv:2502.12110](https://arxiv.org/abs/2502.12110)`, NeurIPS 2025) | Zettelkasten linked notes | Beats static RAG | Retroactive drift | Immutable receipts separate from tags. |
| **Mem0** (`[arXiv:2504.19413](https://arxiv.org/abs/2504.19413)`, 2025) | Consolidate + graph memory | **+26%** LOCOMO; **>90%** tok cut | Merges conditionals | Strict path/tag + predicate scoping. |
| **AgentPoison** (`[arXiv:2407.12784](https://arxiv.org/abs/2407.12784)`, NeurIPS 2024) | Poisoned memory triggers | **>80%** ASR @ **<0.1%** poison | Unauth retrieval = truth | Require `trust_tier=="receipt_verified"`. |
| **MINJA** (`[arXiv:2503.03704](https://arxiv.org/abs/2503.03704)`, NeurIPS 2025) | Query-only injection | Persistent hijacks | Auto-prose control plane | PR/receipt gating for memory writes. |
| **Context-Folding** (`[arXiv:2510.11967](https://arxiv.org/abs/2510.11967)`, 2025) | Branch + fold intermediates | **10× smaller** SWE context | Drops exact paths | Return `<1.5k` tok receipted summaries. |
| **LLMLingua-2** (`[arXiv:2403.12968](https://arxiv.org/abs/2403.12968)`, ACL 2024) | Token-drop compression | **3–6×** faster | Clips flags/SHAs/keys | Never ML-prune receipts/SHAs/diffs. |
| **Context Rot / Manus / Factory.ai** (2025) | Long-ctx decay; anchored ring | Higher KV hits; fewer retries | LLM loses artifact trails | `touched_files` & `recent_failures` rings. |

### Pillar 3: Verification, Debate, Search & Speculative Branching

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Du et al.** (`[arXiv:2305.14325](https://arxiv.org/abs/2305.14325)`, ICML 2024) | Multi-round critique debate | GSM8K/MMLU gains | Voting confound; cost | Independent R1; cap 1–2 rounds. |
| **MAD** (`[arXiv:2305.19118](https://arxiv.org/abs/2305.19118)`, EMNLP 2024) | Asymmetric debate + break | Beats self-reflection | Coherence drop | `skeptic.md` P0/P1 triage break. |
| **Smit et al.** (`[arXiv:2311.17371](https://arxiv.org/abs/2311.17371)`, ICML 2024) | MAD vs. self-consistency | **Doesn't reliably beat** vote | Brittle turn params | Single `@verifier` default. |
| **Agent-as-a-Judge** (`[arXiv:2410.10934](https://arxiv.org/abs/2410.10934)`, 2024) | Tool-equipped artifact judge | Matches human experts | Needs crisp reqs | Audit raw diffs & exit codes. |
| **Debate or Vote** (``2508.17536``, NeurIPS 2025) | Stochastic belief analysis | Closed debate = **martingale** | Zero gain w/o oracle | Flip verdicts only on new evidence. |
| **Talk Isn't Cheap** (``2509.05396``, 2025) | Heterogeneous debate | Flips strong -> wrong peer | Confident-rhetoric trap | Require `repro` to override checks. |
| **Peacemaker** (``2509.23055``, 2025) | Disagreement Collapse Rate | Sycophancy kills dissent | Biased judge | Dissenting `skeptic`, rule-bound `integrator`. |
| **ColMAD** (`[arXiv:2510.20963](https://arxiv.org/abs/2510.20963)`, NeurIPS 2025) | Non-zero-sum collab debate | **~+10 pts** error catch | Reward truth, not wins | Reward reproducible `file:line` bugs. |
| **Snell et al.** (`[arXiv:2408.03314](https://arxiv.org/abs/2408.03314)`, 2024) | Difficulty-adaptive compute | **>4×** eff.; beats 14× model | Flat budget wastes | Tiered verification budgets. |
| **Agentless** (`[arXiv:2407.01489](https://arxiv.org/abs/2407.01489)`, 2024) | Localize->Repair->Validate | **32.0%** Lite ($0.34–$0.70) | Weak open-ended search | `file:line` localize before fan-out. |
| **SWE-Search/Gym** (`[arXiv:2410.20285](https://arxiv.org/abs/2410.20285)`; `[arXiv:2412.21139](https://arxiv.org/abs/2412.21139)`) | MCTS + executable gym | **32.0%** Verified open-wt | Tree rollout cost | Repo tests + `bus validate` + hygiene. |
| **CodeMonkeys / R2E-Gym** (`[arXiv:2501.14723](https://arxiv.org/abs/2501.14723)`; `[arXiv:2504.07164](https://arxiv.org/abs/2504.07164)`) | Joint test+patch; hybrid ver. | **57.4%**; hybrid **51%** | Weak generated tests | Exec tests + adversarial rubric audit. |
| **Satori-SWE / SWE-RM** (`[arXiv:2505.23604](https://arxiv.org/abs/2505.23604)`; `[arXiv:2512.21919](https://arxiv.org/abs/2512.21919)`) | EvoScale; exec-free ranker | 32B matches 100B+ | Optimizer's curse | Cheap pre-prune before full suites. |
| **SWE-VERIFIER** (`[arXiv:2610.30284](https://arxiv.org/abs/2610.30284)`, Oct 2026) | Selective high-stakes ver. | Checks **~4% steps** = full | Trigger misses | Gate freeze, boundary, merge, `DONE`. |
| **SpecBuild** (`[arXiv:2610.33129](https://arxiv.org/abs/2610.33129)`, Oct 2026) | Parallel speculative forks | Cuts setup wait latency | Shared state clashes | `k<=3` isolated branches, 1 oracle. |
| **CATArena / SWE-Duel** (`[arXiv:2510.26852](https://arxiv.org/abs/2510.26852)`; `[arXiv:2610.12569](https://arxiv.org/abs/2610.12569)`) | Arena tournaments | Splits harness vs. model | Judge overfitting | Eval `(model+role+harness)` together. |

### Pillar 4: Blackboards, Routing & Taxonomies

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **LbMAS** (`[arXiv:2507.01701](https://arxiv.org/abs/2507.01701)`, 2025) | Public/private blackboard | **72.6%** MATH @ **4.72M** tok | Needs `cleaner` role | `public/` vs `private/`; `chief_of_staff`. |
| **Salemi et al.** (`[arXiv:2510.01285](https://arxiv.org/abs/2510.01285)`, 2025/26) | Typed blackboard requests | **+13–57% rel.** | Vague specs collide | Typed contracts + ownership matrix. |
| **SwarmSys** (`[arXiv:2510.10047](https://arxiv.org/abs/2510.10047)`, 2025) | Validator-gated pheromones | Beats fixed-role MAS | Rubber-stamp collapse | Keep tree lock; gated ledger. |
| **FrugalGPT** (`[arXiv:2305.05176](https://arxiv.org/abs/2305.05176)`, TMLR 2024) | Cheap-first cascades | Up to **98%** cost cut | Tail latency | Cascade only deterministically testable. |
| **RouterBench** (`[arXiv:2403.12031](https://arxiv.org/abs/2403.12031)`, 2024) | Bench + `Zero` baseline | Static tied/lost GSM8K/MBPP | Overfits narrow slice | Always compare vs `Zero` + Oracle. |
| **Hybrid/Route/EmbedLLM** (`[arXiv:2404.14618](https://arxiv.org/abs/2404.14618)`; `[arXiv:2406.18665](https://arxiv.org/abs/2406.18665)`; `[arXiv:2410.02223](https://arxiv.org/abs/2410.02223)`) | Gap, pref, latent routing | **>2×** cut (RouteLLM) | Checkpoint drift | Priors = cold-start only. |
| **PILOT** (`[arXiv:2508.21141](https://arxiv.org/abs/2508.21141)`, EMNLP 2025) | `LinUCB` + knapsack cap | Beats static under shift | Needs clean reward | Shadow `routing_bandit` on `first_pass`. |
| **Magentic-One** (`[arXiv:2411.04468](https://arxiv.org/abs/2411.04468)`, 2024) | Dual Task/Progress ledgers | GAIA 38%, WebArena 32.8% | Hub bottleneck | Split `plan.md`/Issues vs `DONE`/stalls. |
| **CodeAct / OpenHands** (`[arXiv:2402.01030](https://arxiv.org/abs/2402.01030)`; `[arXiv:2407.16741](https://arxiv.org/abs/2407.16741)`) | Code-action sandbox | **+20%** vs JSON/text | Unbounded mutation | Deterministic Python/CLI validators. |

### Pillar 5: Harnesses, Hooks & Constitutional Prompting

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Anthropic Harnesses** (2024–2026) | Workflows; JSON; Plan-Gen-Eval | Prevents early victory | Compaction loses state | Strict JSON (`DONE`/`SHIFT_HANDOFF`). |
| **SWE-agent / OpenHands SDK** (`[arXiv:2405.15793](https://arxiv.org/abs/2405.15793)`; `[arXiv:2511.03690](https://arxiv.org/abs/2511.03690)`) | Bounded ACI; clean split | Sharp gains vs raw shell | Unbounded stdout flood | Compact CLI output; decoupled `models.*`. |
| **NeMo / Claude Hooks** (`[arXiv:2310.10501](https://arxiv.org/abs/2310.10501)`; 2025–26) | `PreToolUse` / `PostToolUse` | Blocks before execution | Slow hooks (`<100ms`) | `fractal_topology_guard` + `contract.sha256`. |
| **Metacognitive Prompting** (NAACL 2024) | 5-stage bias check | Beats CoT (10 NLU) | Costly every turn | Trigger at impulse points only. |
| **Sycophancy / Goodhart** (`[arXiv:2310.13548](https://arxiv.org/abs/2310.13548)`; `[arXiv:2210.10760](https://arxiv.org/abs/2210.10760)`) | Agreeableness; proxy collapse | Best-of-N proxy crash | Unanchored consensus | Kill-gates, human outcomes, dissent. |
| **Constitutional AI / LLMLingua** (`[arXiv:2212.08073](https://arxiv.org/abs/2212.08073)`; `[arXiv:2310.05736](https://arxiv.org/abs/2310.05736)`) | Terse rules; entropy retention | Up to 20× prose comp. | Rule bloat (`IFScale`) | Edge-anchored `pcp/base.md` + `AGENTS.md`. |

---

## 3. The 10 Founder v1.2.0 Cognitive Org-Physics Principles (DRY-Mapped)

| # | Principle | Canonical Home | Enforcement |
| :- | :--- | :--- | :--- |
| **1** | **Forced Metacognition ("Cure the Source")** | `pcp/base.md`, `pcp_recovery_hook.py` | 3-line audit before workarounds, test edits, or premature `DONE`. |
| **2** | **Anti-Mock Theater & "Is It On?"** | `builder.md`, `verifier.md` | Verify real runtime wiring, not fake harnesses. |
| **3** | **Minimum-Viable Topology (Brooks's Law)** | `skills/research-plan`, `pcp/levels/*` | Single-thread sequential fixes; fan out disjoint slices only. |
| **4** | **Anti-Proxy Burial (Kill-Gate)** | `skeptic.md`, `researcher.md` | Upfront kill-gates + graveyard; green stats can't hide UX breaks. |
| **5** | **Signal-First / Anti-Theater** | `pcp/base.md`, `verifier.md`, `chief_of_staff.md` | Lead with diffs, SHAs, exit codes, blockers. |
| **6** | **Reason+Expiry & Hedge Preservation** | `rules/AGENTS.md`, `skills/rsi-loop` | Temp rules need `(reason, boundary, expiry)`. |
| **7** | **Box A + Box Z Ambition** | `pcp/base.md`, `architect.md` | Combine rigor + speed + UX; never flatten to toys. |
| **8** | **Unsacredness & Capability Accounting** | `builder.md`, `AGENTS.md`, `rsi-loop` | Delete superseded code/docs preserving capabilities. |
| **9** | **Primary-Source Pre-Flight** | `researcher.md`, `research-plan` | Live files/APIs outrank summaries and memory. |
| **10** | **RSI Ethos (`ML/RLHF/RSI/ASI/IMHO`)** | `skills/rsi-loop/SKILL.md` | Tight PR loops; flush friction/prose "sand" out of loop. |

---

## 4. Wave 7 (`v1.4.0`) Architecture & Box A+Z Blueprint

Grounded in **129 live Wave 1–6 shifts** and 2025–2026 papers, Wave 7 stays **100% pure Python stdlib + JSON/JSONL + git hooks + OS watchdogs** — zero 5th tier, zero vector DB, zero Redis.

### 4.1 Landing in Wave 5C (Live) vs. Planned Wave 7 (`v1.4.0`) Primitives

| Primitive | Status | Prior-Art Basis | Function & Gate |
| :--- | :--- | :--- | :--- |
| **4-Tier Tree + 5×8 PCP Matrix** | **Live (`v1.3.0`)** | ``2512.08296``; `MaAS` | `fractalpus bus` Mode A L3 + `fractal_topology_guard.py` (`L4+` blocked). |
| **Anchored Trail & `fractalpus metrics`** | **Live (`v1.3.0`)** | Factory.ai; Manus; `MAST` | Ring buffers in `pcp_recovery_hook.py`; depth/verifier telemetry. |
| **Worktree Card + Leaf Subagent Fix** | **Wave 7 (`P0`)** | Wave 6E forensics | Fix `pcp_engine.py` linked-worktree lookup & leaf fallback -> `0` false denials. |
| **`contract.sha256` Lock** | **Wave 7 (`P0`)** | `SpecBench` `[arXiv:2605.21384](https://arxiv.org/abs/2605.21384)`; `Sauron` `[arXiv:2610.17724](https://arxiv.org/abs/2610.17724)`; ``2610.12822`` | Hash-lock frozen tests/contracts against silent builder edits. |
| **`org_bus_supervisor` (OTP)** | **Wave 7 (`P0`)** | Erlang/OTP; `[arXiv:2606.01416](https://arxiv.org/abs/2606.01416)`; `Airlock` `[arXiv:2611.06727](https://arxiv.org/abs/2611.06727)`; `LoopRoute` `[arXiv:2611.25363](https://arxiv.org/abs/2611.25363)` | Extract from `org_bus.py` (`4,362-><3,500` LoC); `(tool,target,err)` ring -> `STALL_IDLE`/`LOOP_SIGNATURE`/`BLAST_QUARANTINE`, `max_restarts=1`, liveness-aware. |
| **`graveyard_graph`** | **Wave 7 (`P0`)** | `Zep` ``2501.13956``; `ReasoningBank` ``2509.25140`` | Activate `.ops/graveyard.jsonl` (`receipt_verified` writes, `<800`-char glob injection). |
| **`merge_train` + `fractalpus train`** | **Wave 7 (`P1`)** | OCC (1981); `M1-Parallel` `[arXiv:2507.08944](https://arxiv.org/abs/2507.08944)`; `PASTE` `[arXiv:2603.18897](https://arxiv.org/abs/2603.18897)`; `[arXiv:2609.25396](https://arxiv.org/abs/2609.25396)` | Optimistic worktree merge train + AST/symbol validator enabling `T=0` 5-Epic launch. |
| **Telemetry Fix + `routing_bandit`** | **Wave 7 (`P1`)** | `MasRouter` `[arXiv:2502.11133](https://arxiv.org/abs/2502.11133)`; `PILOT` ``2508.21141``; `ACRouter` `[arXiv:2606.22902](https://arxiv.org/abs/2606.22902)`; ``2610.30284`` | Fix `rsi_metrics.py` dedup/downgrade; backfill `steps`/`compactions`/`estimated_char4`/`MAST`; shadow `PILOT`-lite vs `Zero`. |
| **R3 Pruning & Canonical `$ref` Cards** | **Wave 7 (`P2`)** | `Agentless`; `MAST` | Trim `FRONTIER-RESEARCH.md` (`68.2-><24 KB`), `skills/` (`60.3-><40 KB`), dedup `114/241` `pcp_card.json`. |

### 4.2 Wave 6 Mechanical Roadmap & Wave 7 KPI Targets (`v1.3.0` -> `v1.4.0`)

| KPI | `v1.3.0` Baseline | `v1.4.0` Target |
| :--- | :--- | :--- |
| Wave parallelism | `1.81×` (from `6.42×`) | **`>= 5.0×`** (`T=0` 5 Epics) |
| Wave wall-clock | `6,786s` (`113.1m`) | **`<= 1,800s` (`<= 30m`)** |
| L1 coordinator steps | max `83` | **`< 30`** |
| Telemetry (`steps`/`comp`/`tok`/`MAST`) | `20.2%`/`19.4%`/`0%`/`0%` | **`>= 90%`** |
| Worktree / leaf false denials | `2` L3s + Mode B block | **`0`** |
| Active `receipt_verified` scars | `0` | **`>= 5`** (`<800` chars) |
| PCP card duplication | `114/241` (`47.3%`) | **`<= 5%`** |
| `org_bus.py` & prose footprint | `4,362` LoC; `128.5 KB` | **`< 3,500` LoC; `< 64 KB`** |

### 4.3 Rejected Dead Ends (Falsified Graveyard)

| Dead End | Why Rejected | Evidence |
| :--- | :--- | :--- |
| Blind offline self-rewriting loops | $7k–$22k/run; overfits & bypasses rails | `SICA` ``2504.15228``, `DGM` ``2505.22954`` |
| Builder edits to own evaluator/logs | Forged logs & stripped detectors | `DGM` ``2505.22954``, METR (2025) |
| Monotonic rule/skill growth | ~68% compliance @ 500 rules | `IFScale` ``2507.11538``, `TroVE` ``2401.12935`` |
| Unguided multi-round peer debate | Martingale + sycophancy inversion | ``2508.17536``, ``2509.23055``, ``2509.05396`` |
| ML token pruning on CLI/SHAs/diffs | Clips flags, hashes, line numbers | `LLMLingua-2` ``2403.12968`` |
| Unauth shared memory / auto-prose | `<0.1%` poison -> `>80%` hijack | `AgentPoison` ``2407.12784``, `MINJA` ``2503.03704`` |
| Unconstrained peer mesh | `17.2×` error amp vs `4.4×` tree | ``2512.08296``, `MAST` `[arXiv:2503.13657](https://arxiv.org/abs/2503.13657)` |
| Learned router w/o `Zero` baseline | Often loses to random-mix | `RouterBench` ``2403.12031`` |
| Wall-clock shift-rotation triggers | Idle shifts add zero context rot | `hooks/shift_staleness_guard.py` |
