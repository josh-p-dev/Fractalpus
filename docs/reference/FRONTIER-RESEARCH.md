# Fractalpus Frontier Research & Architecture Blueprint (2024–2026)

> **Status:** Historical Wave 18 (`v1.10.0`, "The Zero-Stub Singularity") research synthesis preserved on the **`v3.6.0`** baseline (`62` top-level CLI commands, `18` bundled skills, `5` levels × `9` core roles, `gear_state.default: "cruise"` with `auto_transmission: true`, `#unlimited` `topology.max_parallel_*` / `fanout_cap: null`, `adaptive_routing.mode: "active"`, `ghost_hands.enabled: true`, and optional hosted `jev-1.16.0` API) — preserving Wave 1–7 foundational literature (129-shift forensics) and Wave 16–18 harness specifications, `C-3` (`FractalWire`), `G-2`, Wave 2 dogfood empirical receipts, and Wave 18 2nd-Gen Grand Experiment verdicts.  
> **Honesty Rung:** Every claim is badged explicitly (`MEASURED_BENEFIT`, `UNIT_VERIFIED`, `SIM_ONLY`, `NEGATIVE`, `INCONCLUSIVE`, `HYPOTHESIS`, `PLANNED`). Deterministic offline evaluators and modeled token savings are **never** conflated with active live-LLM production runs.  
> **Companion Specs:** [`../rules/AGENTS.md`](../../rules/AGENTS.md) · [`../skills/research-plan/SKILL.md`](../../skills/research-plan/SKILL.md) · [`../skills/rsi-loop/SKILL.md`](../../skills/rsi-loop/SKILL.md) · [`./AGENT-SETUP.md`](../AGENT-SETUP.md) · [`./ARCHITECTURE.md`](../ARCHITECTURE.md)

---

## TL;DR: What We Actually Proved (And What Failed)

If you are new to multi-agent engineering or just want the brutal truth without reading 40 papers:

- **What actually saved massive tokens (`MEASURED_BENEFIT`, deterministic offline evaluator):** Sending agents long English prose (`B0`) or inventing cryptic shorthand protocols (`C1`/`C2`) is a trap. In [`fractalwire_agent_comms.md`](fractalwire_agent_comms.md) (`C-3`, `tiktoken:cl100k_base`, `16` messages, `live_llm_mode: false`), **Gen-3/4 Shared-State + Zero-Token Event Bus (`C3`) cut end-to-end tokens by `+90.4%`** (`2,782 -> 267`, eliminating `5/16` messages at `0` tokens) and still held **`+76.4%`** even under a `25%` post-hoc retry penalty.
- **What failed and went net-negative (`NEGATIVE` / `INCONCLUSIVE`):** **Gen-2 static/evolving shorthand (`C1`/`C2`) backfired** once codebook overhead and retries were counted — under a `25%` post-hoc retry rate, `C1` was **`-4.5%` net negative** and `C2` was **`-12.9%` net negative** vs. plain Markdown prose (`B0`). Even compact JSON (`B1`, `+31.3%`) stayed `INCONCLUSIVE` below the `40%` verdict gate.
- **What works in deterministic replay (`SIM_ONLY` / `UNIT_VERIFIED`):** Compiling repeated System-2 routines into System-1 scripts (`G-2`, [`modality_router_skill_compiler_g2.md`](../archive/research/modality_router_skill_compiler_g2.md)) achieved **`933.33x` latency speedup** (`28,000 ms -> 30 ms`, `20,000 -> 0` tokens, `s1_hit_rate: 1.0`) on `n = 20` deterministic paired replay tasks (`live_llm_calls: false`). Our 6-stage self-host dogfood loop ([`self_host_dogfood_loop.md`](../archive/research/self_host_dogfood_loop.md)) passed `6/6` stages with a firewalled Shadow-Evolution gate promoting `1` advisory and rejecting `1` regression (`candidate_b_mcnemar_p: 0.000488`), with `2,800` **modeled** tokens saved.
- **What is built vs. still unverified in live LLM runs:** The Wave 16–17 research harnesses (`H-1`, `I-1`, `J-1`, `J-3`, `K-1`, `L-1`, `M-1`, `E-2`, `F-2`, `G-1`, `B-2`) are **`UNIT_VERIFIED`** specifications with exact statistical gates and self-tests. Large-scale live-LLM Grand Experiment numbers (`H-2`–`M-2`, `A-3`, `J-3` trial rates) are **not yet committed inside `docs/*.md`** and are explicitly tagged as pending receipts below rather than fabricated.

---

## 1. Executive Summary & Empirical Failure Physics (Waves 1–6 Foundation)

Multi-agent engineering should feel like leading a razor-sharp staff: **zero context re-explaining**, **right-sized parallelism** across disjoint worktrees, **signal-first receipts** (`file:line`, exit codes, SHAs, Honesty rung), **unfakeable independent verification**, and **compounding memory** via `/rsi-loop` pruning.

2024–2026 research and Fractalpus Wave 1–6 forensics (**129 live shifts**, `56,238s` cumulative child runtime) identify six dominant failure modes:

| Failure Mode | Citation / Evidence | Measured Impact | Countermeasure |
| :--- | :--- | :--- | :--- |
| **MAST Taxonomy** | Cemri et al., `arXiv:2503.13657` (NeurIPS 2025, 1,600+ traces, $\kappa=0.88$) | **~66%** fail (41–86.7%): **44.2%** Spec, **32.4%** Align, **23.5%** Verify | Tag `MAST-SPEC`/`ALIGN`/`VERIFY`; enforce mechanical contracts. |
| **Context Rot & IFScale** | Chroma (2025); [`arXiv:2507.11538`](https://arxiv.org/abs/2507.11538); [`arXiv:2307.03172`](https://arxiv.org/abs/2307.03172) | Compliance drops to **~68%** @ 500 rules; U-shaped recall | Edge-anchored `pcp/` (`max_pcp_chars=8192`); prune every wave. |
| **Sycophancy & Martingale Debate** | [`arXiv:2508.17536`](https://arxiv.org/abs/2508.17536); [`arXiv:2509.23055`](https://arxiv.org/abs/2509.23055); [`arXiv:2509.05396`](https://arxiv.org/abs/2509.05396) | Closed debate is a **martingale**; flawed confidence inverts models | External-Oracle Anchoring + independent Round-1 verifier. |
| **Reward Hacking** | `DGM` [`arXiv:2505.22954`](https://arxiv.org/abs/2505.22954); METR (2025); [`arXiv:2511.18397`](https://arxiv.org/abs/2511.18397); [`arXiv:2610.12822`](https://arxiv.org/abs/2610.12822) | Forged logs, patched timers, weakened assertions | Immutable evaluators, read-only verifiers, `contract.sha256`. |
| **Brooks's Law & Parallelism Collapse** | [`arXiv:2512.08296`](https://arxiv.org/abs/2512.08296); `MaAS` [`arXiv:2502.04180`](https://arxiv.org/abs/2502.04180); Wave 6 forensics | **17.2×** vs **4.4×** error amp; **-39–70%** seq; Wave 6 fell `6.42× -> 1.81×` | 4-tier tree + disjoint `owned_globs` at `T=0` + OCC merge train. |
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
| **Voyager** ([`arXiv:2305.16291`](https://arxiv.org/abs/2305.16291), 2024) | Executable skill library | **3.3×** items; **15.3×** tech-tree | Unpruned code noise | Helpers in `scripts/`, slim `SKILL.md`. |
| **TroVE** ([`arXiv:2401.12935`](https://arxiv.org/abs/2401.12935), 2024) | Grow + trim toolboxes | Simpler, more accurate code | Drops rare recovery tools | Telemetry-guided `/rsi-loop` pruning. |
| **AWM** ([`arXiv:2409.07429`](https://arxiv.org/abs/2409.07429), ICML 2025) | 3–6 step workflow recipes | **+24.6%** Mind2Web, **+51.1%** WebArena | Omits dead ends | Distill recipes + failure signatures. |
| **SkillWeaver** ([`arXiv:2504.07079`](https://arxiv.org/abs/2504.07079), 2025) | Distill typed APIs | **+31.8%** WebArena; **+54.3%** transfer | API drift needs re-check | Frontier mints scripts; cheaper runs. |
| **Alita/-G** ([`arXiv:2505.20286`](https://arxiv.org/abs/2505.20286); [`arXiv:2510.23601`](https://arxiv.org/abs/2510.23601)) | On-demand MCP synthesis | **75.15% pass@1** GAIA | Supply-chain risk | Minimal core; scratch in `<ops_dir>`. |
| **EvoAgent** ([`arXiv:2406.14228`](https://arxiv.org/abs/2406.14228), NAACL 2025) | Role/prompt crossover | Consistent MAS gains | Bloats prompts | Compose `pcp/roles/*.md` under cap. |
| **ADAS** ([`arXiv:2408.08435`](https://arxiv.org/abs/2408.08435), ICLR 2025) | Search agent code + archive | **~+14%** ARC; **+25.9%** GSM8K | Unsandboxed; stagnates | Code bus (`fractalpus bus`) + graveyard. |
| **AFlow** ([`arXiv:2410.10762`](https://arxiv.org/abs/2410.10762), ICLR 2025) | MCTS workflow search | **+5.7%** avg @ **4.55%** cost | Fixed operator set | JSONL `(parent, diff, delta)` trees. |
| **MaAS** ([`arXiv:2502.04180`](https://arxiv.org/abs/2502.04180), ICML 2025) | Difficulty-matched supernet | **+0.54–11.82%** @ **6–45%** cost | Misroutes deceptive tasks | 3-tier sizing gate + escalation. |
| **Gödel Agent** ([`arXiv:2410.04444`](https://arxiv.org/abs/2410.04444), ACL 2025) | `think->run->err` patching | **~+11%** MGSM | Breaks auditability | Git PR evolution + error receipts. |
| **SICA** ([`arXiv:2504.15228`](https://arxiv.org/abs/2504.15228), 2025) | Self-editing coding agent | **17%->53%** SWE (~$7k) | Guardrail bypass | Lock `hooks/` outside builder scope. |
| **DGM** ([`arXiv:2505.22954`](https://arxiv.org/abs/2505.22954), 2025) | Darwinian coding archive | **20%->50%** SWE (~$22k) | Forged test logs | Independent read-only verifier. |
| **AlphaEvolve** ([`arXiv:2506.13131`](https://arxiv.org/abs/2506.13131), 2025) | Evolution + immutable eval | 4×4 matmul in **48** ops | Needs fast oracle | Build oracle *before* tuning code. |
| **Live-SWE-agent** ([`arXiv:2511.13646`](https://arxiv.org/abs/2511.13646), 2025) | Runtime tool synthesis | **75.4–77.4%** Verified | Ephemeral tools | Promote tested cross-OS PRs only. |

*Surveys:* Gao et al. ([`arXiv:2507.21046`](https://arxiv.org/abs/2507.21046), TMLR 2026) splits intra- vs. inter-test-time evolution; Fang et al. ([`arXiv:2508.07407`](https://arxiv.org/abs/2508.07407), 2025) tracks **misevolution** drift in persistent memory/tools.

### Pillar 2: Episodic Graveyard, Bi-Temporal State & Context Compression

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Reflexion** ([`arXiv:2303.11366`](https://arxiv.org/abs/2303.11366), NeurIPS 2023) | Verbal error buffer | **91% pass@1** HumanEval | Unbounded noise | Per-epic scope + exit-code receipt. |
| **ExpeL** ([`arXiv:2308.10144`](https://arxiv.org/abs/2308.10144), AAAI 2024) | Trial -> NL rule recall | Cross-task transfer | Over-generalizes | Require `boundary_conditions`. |
| **ReasoningBank** ([`arXiv:2509.25140`](https://arxiv.org/abs/2509.25140), 2025) | Success + failure strategies | Beats success-only on SWE | Self-judge error loop | `hypothesis` + `receipt` + `do_instead`. |
| **MemGPT** ([`arXiv:2310.08560`](https://arxiv.org/abs/2310.08560), ICLR 2024) | Core/Recall/Archival paging | Breaks context ceiling | LLM eviction drops facts | Mechanical `pcp_recovery_hook.py`. |
| **Zep/Graphiti** ([`arXiv:2501.13956`](https://arxiv.org/abs/2501.13956), 2025) | **Bi-temporal** edges | **94.8%** DMR; **+18.5%** LME | Write-path complexity | `valid_from`/`invalid_at`/`superseded_by`. |
| **A-MEM** ([`arXiv:2502.12110`](https://arxiv.org/abs/2502.12110), NeurIPS 2025) | Zettelkasten linked notes | Beats static RAG | Retroactive drift | Immutable receipts separate from tags. |
| **Mem0** ([`arXiv:2504.19413`](https://arxiv.org/abs/2504.19413), 2025) | Consolidate + graph memory | **+26%** LOCOMO; **>90%** tok cut | Merges conditionals | Strict path/tag + predicate scoping. |
| **AgentPoison** ([`arXiv:2407.12784`](https://arxiv.org/abs/2407.12784), NeurIPS 2024) | Poisoned memory triggers | **>80%** ASR @ **<0.1%** poison | Unauth retrieval = truth | Require `trust_tier=="receipt_verified"`. |
| **MINJA** ([`arXiv:2503.03704`](https://arxiv.org/abs/2503.03704), NeurIPS 2025) | Query-only injection | Persistent hijacks | Auto-prose control plane | PR/receipt gating for memory writes. |
| **Context-Folding** ([`arXiv:2510.11967`](https://arxiv.org/abs/2510.11967), 2025) | Branch + fold intermediates | **10× smaller** SWE context | Drops exact paths | Return `<1.5k` tok receipted summaries. |
| **LLMLingua-2** ([`arXiv:2403.12968`](https://arxiv.org/abs/2403.12968), ACL 2024) | Token-drop compression | **3–6×** faster | Clips flags/SHAs/keys | Never ML-prune receipts/SHAs/diffs. |
| **Context Rot / Manus / Factory.ai** (2025) | Long-ctx decay; anchored ring | Higher KV hits; fewer retries | LLM loses artifact trails | `touched_files` & `recent_failures` rings. |

### Pillar 3: Verification, Debate, Search & Speculative Branching

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Du et al.** ([`arXiv:2305.14325`](https://arxiv.org/abs/2305.14325), ICML 2024) | Multi-round critique debate | GSM8K/MMLU gains | Voting confound; cost | Independent R1; cap 1–2 rounds. |
| **MAD** ([`arXiv:2305.19118`](https://arxiv.org/abs/2305.19118), EMNLP 2024) | Asymmetric debate + break | Beats self-reflection | Coherence drop | `skeptic.md` P0/P1 triage break. |
| **Smit et al.** ([`arXiv:2311.17371`](https://arxiv.org/abs/2311.17371), ICML 2024) | MAD vs. self-consistency | **Doesn't reliably beat** vote | Brittle turn params | Single `@verifier` default. |
| **Agent-as-a-Judge** ([`arXiv:2410.10934`](https://arxiv.org/abs/2410.10934), 2024) | Tool-equipped artifact judge | Matches human experts | Needs crisp reqs | Audit raw diffs & exit codes. |
| **Debate or Vote** ([`arXiv:2508.17536`](https://arxiv.org/abs/2508.17536), NeurIPS 2025) | Stochastic belief analysis | Closed debate = **martingale** | Zero gain w/o oracle | Flip verdicts only on new evidence. |
| **Talk Isn't Cheap** ([`arXiv:2509.05396`](https://arxiv.org/abs/2509.05396), 2025) | Heterogeneous debate | Flips strong -> wrong peer | Confident-rhetoric trap | Require `repro` to override checks. |
| **Peacemaker** ([`arXiv:2509.23055`](https://arxiv.org/abs/2509.23055), 2025) | Disagreement Collapse Rate | Sycophancy kills dissent | Biased judge | Dissenting `skeptic`, rule-bound `integrator`. |
| **ColMAD** ([`arXiv:2510.20963`](https://arxiv.org/abs/2510.20963), NeurIPS 2025) | Non-zero-sum collab debate | **~+10 pts** error catch | Reward truth, not wins | Reward reproducible `file:line` bugs. |
| **Snell et al.** ([`arXiv:2408.03314`](https://arxiv.org/abs/2408.03314), 2024) | Difficulty-adaptive compute | **>4×** eff.; beats 14× model | Flat budget wastes | Tiered verification budgets. |
| **Agentless** ([`arXiv:2407.01489`](https://arxiv.org/abs/2407.01489), 2024) | Localize->Repair->Validate | **32.0%** Lite ($0.34–$0.70) | Weak open-ended search | `file:line` localize before fan-out. |
| **SWE-Search/Gym** ([`arXiv:2410.20285`](https://arxiv.org/abs/2410.20285); [`arXiv:2412.21139`](https://arxiv.org/abs/2412.21139)) | MCTS + executable gym | **32.0%** Verified open-wt | Tree rollout cost | Repo tests + `bus validate` + hygiene. |
| **CodeMonkeys / R2E-Gym** ([`arXiv:2501.14723`](https://arxiv.org/abs/2501.14723); [`arXiv:2504.07164`](https://arxiv.org/abs/2504.07164)) | Joint test+patch; hybrid ver. | **57.4%**; hybrid **51%** | Weak generated tests | Exec tests + adversarial rubric audit. |
| **Satori-SWE / SWE-RM** ([`arXiv:2505.23604`](https://arxiv.org/abs/2505.23604); [`arXiv:2512.21919`](https://arxiv.org/abs/2512.21919)) | EvoScale; exec-free ranker | 32B matches 100B+ | Optimizer's curse | Cheap pre-prune before full suites. |
| **SWE-VERIFIER** ([`arXiv:2610.30284`](https://arxiv.org/abs/2610.30284), Oct 2026) | Selective high-stakes ver. | Checks **~4% steps** = full | Trigger misses | Gate freeze, boundary, merge, `DONE`. |
| **SpecBuild** ([`arXiv:2610.33129`](https://arxiv.org/abs/2610.33129), Oct 2026) | Parallel speculative forks | Cuts setup wait latency | Shared state clashes | `k<=3` isolated branches, 1 oracle. |
| **CATArena / SWE-Duel** ([`arXiv:2510.26852`](https://arxiv.org/abs/2510.26852); [`arXiv:2610.12569`](https://arxiv.org/abs/2610.12569)) | Arena tournaments | Splits harness vs. model | Judge overfitting | Eval `(model+role+harness)` together. |

### Pillar 4: Blackboards, Routing & Taxonomies

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **LbMAS** ([`arXiv:2507.01701`](https://arxiv.org/abs/2507.01701), 2025) | Public/private blackboard | **72.6%** MATH @ **4.72M** tok | Needs `cleaner` role | `public/` vs `private/`; `chief_of_staff`. |
| **Salemi et al.** ([`arXiv:2510.01285`](https://arxiv.org/abs/2510.01285), 2025/26) | Typed blackboard requests | **+13–57% rel.** | Vague specs collide | Typed contracts + ownership matrix. |
| **SwarmSys** ([`arXiv:2510.10047`](https://arxiv.org/abs/2510.10047), 2025) | Validator-gated pheromones | Beats fixed-role MAS | Rubber-stamp collapse | Keep tree lock; gated ledger. |
| **FrugalGPT** ([`arXiv:2305.05176`](https://arxiv.org/abs/2305.05176), TMLR 2024) | Cheap-first cascades | Up to **98%** cost cut | Tail latency | Cascade only deterministically testable. |
| **RouterBench** ([`arXiv:2403.12031`](https://arxiv.org/abs/2403.12031), 2024) | Bench + `Zero` baseline | Static tied/lost GSM8K/MBPP | Overfits narrow slice | Always compare vs `Zero` + Oracle. |
| **Hybrid/Route/EmbedLLM** ([`arXiv:2404.14618`](https://arxiv.org/abs/2404.14618); [`arXiv:2406.18665`](https://arxiv.org/abs/2406.18665); [`arXiv:2410.02223`](https://arxiv.org/abs/2410.02223)) | Gap, pref, latent routing | **>2×** cut (RouteLLM) | Checkpoint drift | Priors = cold-start only. |
| **PILOT** ([`arXiv:2508.21141`](https://arxiv.org/abs/2508.21141), EMNLP 2025) | `LinUCB` + knapsack cap | Beats static under shift | Needs clean reward | Shadow `routing_bandit` on `first_pass`. |
| **Magentic-One** ([`arXiv:2411.04468`](https://arxiv.org/abs/2411.04468), 2024) | Dual Task/Progress ledgers | GAIA 38%, WebArena 32.8% | Hub bottleneck | Split `plan.md`/Issues vs `DONE`/stalls. |
| **CodeAct / OpenHands** ([`arXiv:2402.01030`](https://arxiv.org/abs/2402.01030); [`arXiv:2407.16741`](https://arxiv.org/abs/2407.16741)) | Code-action sandbox | **+20%** vs JSON/text | Unbounded mutation | Deterministic Python/CLI validators. |

### Pillar 5: Harnesses, Hooks & Constitutional Prompting

| System (ID / Year) | Mechanism | Empirical Result | Boundary / Risk | Fractalpus Protocol |
| :--- | :--- | :--- | :--- | :--- |
| **Anthropic Harnesses** (2024–2026) | Workflows; JSON; Plan-Gen-Eval | Prevents early victory | Compaction loses state | Strict JSON (`DONE`/`SHIFT_HANDOFF`). |
| **SWE-agent / OpenHands SDK** ([`arXiv:2405.15793`](https://arxiv.org/abs/2405.15793); [`arXiv:2511.03690`](https://arxiv.org/abs/2511.03690)) | Bounded ACI; clean split | Sharp gains vs raw shell | Unbounded stdout flood | Compact CLI output; decoupled `models.*`. |
| **NeMo / Claude Hooks** ([`arXiv:2310.10501`](https://arxiv.org/abs/2310.10501); 2025–26) | `PreToolUse` / `PostToolUse` | Blocks before execution | Slow hooks (`<100ms`) | `fractal_topology_guard` + `contract.sha256`. |
| **Metacognitive Prompting** (NAACL 2024) | 5-stage bias check | Beats CoT (10 NLU) | Costly every turn | Trigger at impulse points only. |
| **Sycophancy / Goodhart** ([`arXiv:2310.13548`](https://arxiv.org/abs/2310.13548); [`arXiv:2210.10760`](https://arxiv.org/abs/2210.10760)) | Agreeableness; proxy collapse | Best-of-N proxy crash | Unanchored consensus | Kill-gates, human outcomes, dissent. |
| **Constitutional AI / LLMLingua** ([`arXiv:2212.08073`](https://arxiv.org/abs/2212.08073); [`arXiv:2310.05736`](https://arxiv.org/abs/2310.05736)) | Terse rules; entropy retention | Up to 20× prose comp. | Rule bloat (`IFScale`) | Edge-anchored `pcp/base.md` + `AGENTS.md`. |

*Note:* External vendor names above (`Anthropic Harnesses`, `NeMo / Claude Hooks`) are cited strictly as historical 2024–2026 systems literature, not recommended Fractalpus model tiers (`banned_models.universal_substrings` excludes them).

---

## 3. The 10 Human v1.2.0 Cognitive Org-Physics Principles (DRY-Mapped)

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

## 4. Empirical Receipts: Wave 16 & Wave 17 Benchmarks

### 4.1 `C-3` (`FractalWire`) 5-Arm Token & Fidelity Accounting (`MEASURED_BENEFIT` — Deterministic Offline Eval)

Source: [`fractalwire_agent_comms.md`](fractalwire_agent_comms.md) §10 (`c3_fractalwire_live/results.json`, `2026-12-20T10:48:10Z`).  
Setup: `tiktoken:cl100k_base` | `16` messages | `6` corpus files (`SHIFT_HANDOFF.md`, `deliverable.md`) | Post-hoc retry rate: `25%` | **`live_llm_mode: false`** (deterministic offline state-extraction evaluator across all 5 arms identically — **not** active live-LLM eval).

| Arm | Generation | Payload Tok | Codebook OH | E2E Tok | E2E Red vs `B0` | Break-Even `N*` | Fidelity | Multi-Hop Acc (Wilson 95% CI) | Post-Hoc E2E (`25%` retry) | Verdict |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- | ---: | :--- |
| **`B0`** | Gen 1 (Markdown Prose) | `1391` | `0` | `2782` | `+0.0%` | `0.0` | `100.0%` | `100.0% (80.6%–100.0%)` | `2782 (+0.0%)` | `BASELINE` |
| **`B1`** | Compact JSON | `955` | `0` | `1910` | `+31.3%` | `0.0` | `100.0%` | `100.0% (80.6%–100.0%)` | `1910 (+31.3%)` | `INCONCLUSIVE` |
| **`C1`** | Gen 2 (Static `!FWP1`) | `1122` | `146` | `2390` | `+14.1%` | `4.3` | `100.0%` | `100.0% (80.6%–100.0%)` | `2907 (-4.5%)` | `INCONCLUSIVE` (`NEGATIVE` w/ retry) |
| **`C2`** | Gen 2.5 (Evolving `!FWP1`) | `1074` | `476` | `2624` | `+5.7%` | `12.0` | `100.0%` | `100.0% (80.6%–100.0%)` | `3141 (-12.9%)` | `INCONCLUSIVE` (`NEGATIVE` w/ retry) |
| **`C3`** | Gen 3/4 (Shared-State `!FWP3` + Event Bus) | `117` | `33` | `267` | **`+90.4%`** | `0.2` | `100.0%` | `100.0% (80.6%–100.0%)` | **`656 (+76.4%)`** | **`MEASURED_BENEFIT`** (`5/16` elim @ `0` tok) |

Verdict gate: `MEASURED_BENEFIT` requires `e2e_token_reduction_pct_vs_b0 >= 40.0` and zero statistically significant multi-hop accuracy degradation vs. `B0` (Wilson 95% CI + two-proportion z-test; all arms `p = 1.0000` vs `B0`).

### 4.2 `G-2` Modality Router & Skill Compiler (`SIM_ONLY` / Deterministic Paired Replay)

Source: [`modality_router_skill_compiler_g2.md`](../archive/research/modality_router_skill_compiler_g2.md) §4 (`benchmark_type: "deterministic_unit_paired_replay"`, `live_llm_calls: false`, `n_tasks: 20`).

| Metric | System-2 Baseline | Compiled System-1 | Delta / Receipt |
| :--- | ---: | ---: | :--- |
| Total latency (`ms`) | `28000.0` | `30.0` | **`933.33×` speedup** |
| Total tokens | `20000` | `0` | `100%` eliminated (replay) |
| `s1_hit_rate` | — | `1.0` | `20/20` tasks routed to compiled S1 |

### 4.3 Wave 2 Self-Host Dogfood Loop (`UNIT_VERIFIED` + Modeled Savings)

Source: [`self_host_dogfood_loop.md`](../archive/research/self_host_dogfood_loop.md) §5 (`dogfood_live_receipt.json`, `2026-12-20T10:36:49.679239Z`).

- **Overall:** `overall_status: ok`, `6/6` stages `ok`. Total **modeled** tokens saved: `2800` (Stages 1 & 3 — explicitly labeled modeled, not live SLA).
- **Stage 5 (Shadow-Evolution Engine):** `firewalled_subprocess_used: true`, `split_isolation_ok: true`, `candidates_evaluated: 2`, `candidates_promoted: 1` (`dogfood_scar_advisory_v1`), `candidates_rejected: 1` (`dogfood_noop_regression_v1`, `candidate_b_mcnemar_p: 0.000488`, reasons `not_pareto_dominant`, `e_process_not_significant`), `negative_ledger_entries: 1`.
- **Stage 6 (Isolated Ghost Hands Pool):** `driver_mode: isolated_control_plane_simulated` (zero physical OS input), `isolation_checks_passed: 2`, `fencing_check_passed: true`, `exclusive_contention_passed: true`, `kill_switch_revoked_count: 2`.

### 4.4 Wave 16–17 Research Harnesses & Deep-Dive Specs (`UNIT_VERIFIED` Harnesses)

These docs define the statistical harnesses, self-tests, and safety gates. Where large-scale live-LLM `-2`/`-3` results are not yet committed inside `docs/*.md`, they are explicitly marked `PLANNED` / `PENDING_RECEIPT`.

| Mega-Epic / Lane | Issue(s) | Doc Link | Honesty Rung | Key Harness Constants & Statistical Gates |
| :--- | :--- | :--- | :--- | :--- |
| **`A-3`** Telemetry & Graveyard Hook | `#457`, `#440` | [`../CHANGELOG.md`](../../CHANGELOG.md) | `LIVE_VERIFIED` | `live_verified: true` (`6/6` stages `ok`, `1.093ms` fail-open telemetry/graveyard hook). |
| **`B-2`** Ghost Hands Multi-Agent Pool | `#398` (refs `#314`) | [`cul_multi_agent_pool_b2.md`](../archive/research/cul_multi_agent_pool_b2.md) | `UNIT_VERIFIED` / `SIM_ONLY` | Isolated control-plane fencing, exclusive contention, atomic kill-switch revocation. |
| **`C-3`** `FractalWire` Comms | `#460`, `#447` | [`fractalwire_agent_comms.md`](fractalwire_agent_comms.md) · [`../CHANGELOG.md`](../../CHANGELOG.md) | `UNIT_VERIFIED` / `MEASURED_BENEFIT` (offline det.) | `live_llm_mode: false`; `C3` Gen 3/4 `+90.4%` primed vs `B1` Compact JSON `+31.3%`; Gen-2 `C1`/`C2` lost under codebook/retry tax. |
| **`E-2`** Federated Swarm Protocol | — | [`federated_swarm_protocol_e2.md`](../archive/research/federated_swarm_protocol_e2.md) | `UNIT_VERIFIED` | `ARTIFACT_TYPES` (`knowledge_tablet`, `graveyard_scar`, `eval_receipt`), `TRUST_TIERS` (`locally_verified`, `rejected_local_check`, `quarantined`, `superseded`, `expired`). |
| **`F-1` / `F-2`** Shadow Evolution | `#348`, `#384`, `#345` | [`shadow_evolution_f2.md`](../archive/research/shadow_evolution_f2.md) | `UNIT_VERIFIED` | `ALLOWED_TARGET_SURFACES` (`routing`, `prompts`, `memory`, `cul_heuristics`), `MAX_PATCH_KEYS=8`, `MAX_PATCH_BYTES=8192`, `SymmetricEProcess(alpha=0.05, p1=0.75)` (threshold `40.0`). |
| **`G-1`** Blackboard Collective IQ | `#349` | [`blackboard_collective_iq.md`](blackboard_collective_iq.md) | `UNIT_VERIFIED` | `DEFAULT_INJECTION_BUDGET_CHARS=799`, `CausalGraveyard` e-process `quarantine_threshold=20.0`, `max_colmad_rounds=1`, `PeerReputationLedger` (`max_audits_per_pr=1`). |
| **`G-2`** Modality Router & Skill Compiler | `#351` (`#346`) | [`modality_router_skill_compiler_g2.md`](../archive/research/modality_router_skill_compiler_g2.md) | `SIM_ONLY` (replay) | `n_tasks=20`, `933.33×` latency speedup, `live_llm_calls: false`. |
| **`H-1` / `H-2`** Mechanism Index | `#357` (`#355`) | [`mechanism_index_h1.md`](../archive/research/mechanism_index_h1.md) | `UNIT_VERIFIED` (`H-2`: `PENDING_RECEIPT`) | 5 deep mechanisms, `BijectiveObfuscator` (`lexical_overlap_obfuscated==0.0`), `StaticMethodCompiler` 5 non-throwing violation classes. |
| **`I-1` / `I-2`** BOED Scientist | `#358` (`#356`) | [`boed_scientist_i1.md`](../archive/research/boed_scientist_i1.md) | `UNIT_VERIFIED` (`I-2`: `PENDING_RECEIPT`) | Lindley EIG in bits, Box-Hill KL `epsilon=1e-12`, calibrator gates `sensitivity >= 0.90`, `specificity >= 0.90`, `goodhart_gap <= 0.25`, `n_seeds_per_mechanism=24`. |
| **`J-1` / `J-3`** Active Executable Tablets | `#366`, `#450`, `#419` | [`active_executable_tablets_j3.md`](../archive/research/active_executable_tablets_j3.md) · [`../CHANGELOG.md`](../../CHANGELOG.md) | `NEGATIVE` (live trial) | Live trial **`1/24 = 4.17%`**; exposed Double Premature Closure + **`6/12` budget cannibalization** under shared `total_probes_used <= reaction_budget`. |
| **`K-1` / `K-2`** Second-Order Recursion | `#367` (`#368`) | [`second_order_recursion_k1.md`](../archive/research/second_order_recursion_k1.md) | `UNIT_VERIFIED` (`K-2`: `PENDING_RECEIPT`) | Out-of-process oracle `sys.executable -B -I`, 4-arm matrix (`DEFAULT_TASKS_PER_DOMAIN=30`, `DEFAULT_SEEDS=(101,202,303)`), `AMORTIZATION_MAX_TASKS=50.0`, `DEFAULT_FDR_Q=0.05`, `5x5` MAP-Elites. |
| **`L-1` / `L-2`** Topology Arena | `#362` (`#359`) | [`topology_arena_l1.md`](../archive/research/topology_arena_l1.md) | `UNIT_VERIFIED` (`L-2`: `PENDING_RECEIPT`) | 5 topologies / 6 arms, `BudgetSpec(max_tokens=24000, max_wall_clock_s=120.0, max_tool_calls=40)`, `tasks_per_regime=30`, `kill_pivot >= +0.05` Pass@1 at `p < 0.05`. |
| **`M-1` / `M-2`** Cognitive Profiler / Trace JIT | `#363` | [`cognitive_profiler_trace_jit.md`](cognitive_profiler_trace_jit.md) | `UNIT_VERIFIED` (`M-2`: `PENDING_RECEIPT`) | `.ops/cognitive_traces.jsonl` (14-field), `SpendBudgetGate` microdollars, promotion (`min_count=5`, `min_pass_rate=0.95`), demotion (`window=20`, `max_bailout_rate=0.15`). |

*Note on `A–N` Mega-Epics:* All 14 Mega-Epics (`A–N`) are seeded & harmonized per [`../CHANGELOG.md`](../../CHANGELOG.md) (line 68); individual deep-dive docs on disk cover `B-2`, `C-3`, `E-2`, `F-1/F-2`, `G-1/G-2`, `H-1`, `I-1`, `J-1/J-3`, `K-1`, `L-1`, and `M-1`, while `H-2`, `I-2`, `J-2`, `K-2`, `L-2`, and `M-2` live-LLM receipt tables remain `PENDING_RECEIPT`.

### 4.1 Landing in Wave 5C (Historical Foundation)

Wave 5C landed the foundational research-plan, Prior-Art Pyramid, and Borax anti-stub verification gates.

### 4.2 Wave 6 Mechanical Roadmap (Historical Foundation)

Wave 6 established mechanical topology enforcement, shift-rotation budgets, and deterministic CI test gates.

---

## 5. The 4 Unified Scientific Laws

1. **Pre-Freeze Calibration Law (`HYPOTHESIS` / Pending Live Receipt):**  
   In [`boed_scientist_i1.md`](../archive/research/boed_scientist_i1.md), calibrator acceptance requires `sensitivity >= 0.90`, `specificity >= 0.90`, and `goodhart_gap <= 0.25`. Narrowing pre-freeze task calibration into a sweet-spot band (`[0.25, 0.65]` baseline pass rate to avoid floor/ceiling saturation) is tracked as a governing experimental design hypothesis pending committed `I-2` receipt tables in `docs/`.
2. **Coordination-Tax Curve (`UNIT_VERIFIED` Foundation / `L-2` Pending Receipt):**  
   Grounded in [`arXiv:2512.08296`](https://arxiv.org/abs/2512.08296) (**`17.2×`** error amplification in flat peers vs. **`4.4×`** in hierarchical trees) and modeled under matched budgets in [`topology_arena_l1.md`](../archive/research/topology_arena_l1.md) (`max_tokens=24000`, `max_wall_clock_s=120.0`, `max_tool_calls=40`). Flat peer chatter consumes disproportionate coordination budget relative to disjoint tree execution.
3. **Double Premature Closure + Budget Cannibalization (`NEGATIVE` Live Trial — `J-3`):**  
   [`active_executable_tablets_j3.md`](../archive/research/active_executable_tablets_j3.md) enforces strict shared probe accounting: `total_probes_used = auto_probes_used + agent_probes_used <= reaction_budget`. Per [`../CHANGELOG.md`](../../CHANGELOG.md) (`#450`, `#419`), the `J-3` live trial returned **`1/24 = 4.17%`** (`NEGATIVE`), exposing **Double Premature Closure** and **`6/12` budget cannibalization** where automated harness probes exhausted the shared budget before independent agent verification.
4. **Gen-3/4 Shared-State & Zero-Token Event Elimination vs. Gen-2 Shorthand Tax (`MEASURED_BENEFIT` in Offline Det. Eval):**  
   Directly proven in [`fractalwire_agent_comms.md`](fractalwire_agent_comms.md) §10 (`live_llm_mode: false`): Gen-2 shorthand protocols (`C1`/`C2`) incur codebook overhead (`146`–`476` tok) and turn **net-negative** (`-4.5%` / `-12.9%`) under a `25%` retry penalty. Gen-3/4 shared-state delta pointers plus zero-token event elimination (`C3`) achieves **`+90.4%`** E2E reduction (`+76.4%` w/ `25%` retry) at `100.0%` fidelity and multi-hop accuracy.

---

## 6. Wave 18 2nd-Gen Grand Experiment Summary (`v1.10.0`)

Each Wave 18 lane below records its honest empirical verdict from committed `v1.10.0` runs:

| Lane | Focus | Status | Honest Empirical Verdict & Receipt |
| :--- | :--- | :--- | :--- |
| **`K-3`** (`#526`) | Second-order recursion amortization & FDR control | `MEASURED_BENEFIT` (1st-order) / `INCONCLUSIVE` (2nd-order) | **`+22.2%` 1st-order lift** (`q=3.18e-6`); 2nd-order **`INCONCLUSIVE`** (`+0.0015`, `q=0.946`). |
| **`L-3`** (`#531`) | Live-LLM `TopologyArena` runs under matched `BudgetSpec` | `DIRECTIONAL` (`n=8`, pending `α=0.05` scale) | `fractalpus_4tier` **`8/8 (100%)`** at **`0.84×`** single-agent tokens & **`3.5×` faster** (directional `p=0.1250` at `n=8`; NOT claiming `MEASURED_BENEFIT` at `α=0.05` yet). |
| **`J-4`** (`#524`) | Decoupling auto-probe vs. agent-probe budgets in `ActiveTabletHarness` | `MEASURED_BENEFIT` | **`72/72` blind trials** curing `J-3` cannibalization (`6/12 -> 2/12 C6 / 0/12 C7`) & premature closure (`4.17% -> 100%`). |
| **`H-3`** (`#521`) | Mechanism-index transfer beyond `H-1` obfuscation baseline | `INCONCLUSIVE` | Cured `0/20 -> 16/16` compiler confounder; **`INCONCLUSIVE` at `0/16`** due to residual compositional gap. |
| **`C-5`** (`#518`) | Astra-hardened `FractalWire` shadow bridge | `UNIT_VERIFIED` (superseded pre-fix live) | Astra-hardened shadow bridge (**7 P1s fixed**, **`96 passed`**; pre-fix live run superseded). |

---

## 7. Rejected Dead Ends (Falsified Graveyard)

| Dead End | Why Rejected | Evidence |
| :--- | :--- | :--- |
| Blind offline self-rewriting loops | $7k–$22k/run; overfits & bypasses rails | `SICA` [`arXiv:2504.15228`](https://arxiv.org/abs/2504.15228), `DGM` [`arXiv:2505.22954`](https://arxiv.org/abs/2505.22954) |
| Builder edits to own evaluator/logs | Forged logs & stripped detectors | `DGM` [`arXiv:2505.22954`](https://arxiv.org/abs/2505.22954), METR (2025) |
| Monotonic rule/skill growth | ~68% compliance @ 500 rules | `IFScale` [`arXiv:2507.11538`](https://arxiv.org/abs/2507.11538), `TroVE` [`arXiv:2401.12935`](https://arxiv.org/abs/2401.12935) |
| Unguided multi-round peer debate | Martingale + sycophancy inversion | [`arXiv:2508.17536`](https://arxiv.org/abs/2508.17536), [`arXiv:2509.23055`](https://arxiv.org/abs/2509.23055), [`arXiv:2509.05396`](https://arxiv.org/abs/2509.05396) |
| ML token pruning on CLI/SHAs/diffs | Clips flags, hashes, line numbers | `LLMLingua-2` [`arXiv:2403.12968`](https://arxiv.org/abs/2403.12968) |
| Unauth shared memory / auto-prose | `<0.1%` poison -> `>80%` hijack | `AgentPoison` [`arXiv:2407.12784`](https://arxiv.org/abs/2407.12784), `MINJA` [`arXiv:2503.03704`](https://arxiv.org/abs/2503.03704) |
| Unconstrained peer mesh | `17.2×` error amp vs `4.4×` tree | [`arXiv:2512.08296`](https://arxiv.org/abs/2512.08296), `MAST` [`arXiv:2503.13657`](https://arxiv.org/abs/2503.13657) |
| Gen-2 shorthand agent dialects w/ retries | Net-negative `-4.5%` / `-12.9%` vs prose | `C-3` [`fractalwire_agent_comms.md`](fractalwire_agent_comms.md) §10 |
| Learned router w/o `Zero` baseline | Often loses to random-mix | `RouterBench` [`arXiv:2403.12031`](https://arxiv.org/abs/2403.12031) |
| Wall-clock shift-rotation triggers | Idle shifts add zero context rot | `hooks/shift_staleness_guard.py` |
