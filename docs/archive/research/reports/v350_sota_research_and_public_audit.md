# Fractalpus `v3.5.0` SOTA Research & First-Time Public-Surface Visitor Audit

> **Release Baseline:** `v3.5.0` (`josh-p-dev/Fractalpus`)  
> **Audit Date:** `2026-12-25`  
> **Epic / Ticket:** `#1992` / `#1995`  
> **Privacy Rail:** Zero real PC screenshots/videos, zero machine-local paths/usernames, and zero secrets. All paths are repo-relative or public GitHub URLs.

## Honesty Ladder Legend

| Tier | Meaning |
| :--- | :--- |
| **`LIVE_VERIFIED`** | Directly executed against the live `v3.5.0` release, CLI, or public GitHub surface with command receipt attached. |
| **`UNIT_VERIFIED`** | Verified offline via deterministic script/static check against the repository checkout. |
| **`DRIFT_FOUND`** | Confirmed mismatch between public documentation/surface and live `v3.5.0` reality; ticketed where actionable. |
| **`BLOCKED`** | Could not be completed due to missing access or external gate. |

---

## Section 1: Live v3.5.0 Ghost Hands Multi-App Choreographer & Private GhostTraceV2

### Ghost Hands `v3.5.0` Multi-App Choreographer & `GhostTraceV2` Verification

- **Binaries Verified (env-form):**
  - `%LOCALAPPDATA%\fractalpus\bin\cul_cli.exe` (`804864` bytes, SHA-256 `5842fdf5f32e095d57609be7e38041c1ed8c4533cbb4f00f759cf2371b1db80e`, `cul_cli 0.1.0 (windows_live=true; rpc=v1)`, exit `0`)
  - `%LOCALAPPDATA%\fractalpus\bin\culd.exe` (`1047040` bytes, SHA-256 `56d7e91a5978564c59b5a9ed686ab3c171705006fb49311cf574bd9b7893bfe8`, `culd 0.1.0 (windows_live=true; rpc=v1)`, exit `0`)
- **Hardening (`fractalpus/cul/choreographer.py`, `tests/test_cul_choreographer.py`):**
  - Enforced shared `validate_private_dir` privacy rail across `capture_dir`, `artifact_dir`, and trace output writers (blocks empty paths, reparse points, and tracked public repo directories).
  - Preserved `cli` modality in `GhostTraceV2` via `_modality_for_lane` alongside `desktop` and `browser`.
  - Added atomic `write_ghost_trace_v2` helper for validated private trace emission outside git.
- **Live Choreography Run (Private Trace Kept Outside Git):**
  - Multi-app lanes executed: isolated HDESK (`desktop`), isolated read-only browser tab group (`browser`), and CLI surface (`cli`).
  - Zero WinSta0 clipboard touch (`clipboard_used: false`).
  - Dynamic headroom concurrency (`mode=headroom_cpu_ram`, zero static invented caps).
  - Private `GhostTraceV2` trace (`838` bytes, `3` steps, `provenance=live_execution`, SHA-256 `54bd8e009380b4a305014e3b6bce5d31e2074115bf40ceea0d58df0571f614c4`) round-tripped through `export_for_cerebellum_compiler(require_live_provenance=True)` returning `ActionTrajectory` with `provenance="live_execution"`.
- **Honesty Ladder Note:** `hdesk_status` (`cul_cli status`, `windows_live=true`) and `cli_topology` (`cul_cli topology`, `0.048ms`) invoked live `v3.5.0` `cul_cli.exe`, while `browser_isolated_probe` validated isolated Tier-A no-clipboard (`clipboard_used: false`) and SHA-256 artifact handoff against `https://example.test/status` (with live 28-tab public HTTPS real-browser execution proven in Section 2).
- **Verification Gates:**
  - `pytest -q tests/test_cul_choreographer.py` -> exit `0`
  - `python -B -m fractalpus.cul.choreographer --verify-plan` -> exit `0`
  - `python -B scripts/anti_theater_guard.py --strict` -> exit `0` (0 findings)
  - `python -B scripts/check_public_hygiene.py` -> exit `0` (PASS)

## Section 2: Live 28-Tab SOTA Research Swarm & v3.6.0–v3.7.0 Box A+Z Blueprint

### Live 28-Tab SOTA Prior-Art Pyramid & `v3.6.0`–`v3.7.0` Box A+Z Blueprint

#### Swarm Execution Receipt (Hosted Jev, Real Browser Mode)
- **Swarm Runtime:** `28 / 28` live public HTTPS URLs fetched in real `browser` mode (`browser_mode=persistent_profile`, `allow_live_browser_attach=false`, `0` handoff pauses, `0` failures, `0` HTTP 429s, `elapsed_s=46.303`).
- **Headroom Policy:** `unbounded_ram_adaptive` (no static tab cap; `ram_available_mb=40326`, `recommended_parallel_tabs=307`, `max_per_domain=3`).
- **Hosted System-1 Synthesis (`jev-1.16.0` via `https://api.typesafe.ai/v1/systemone`):**
  - `synthesis_mode`: `hosted_jev` (`jev_calls=2`, `sources_synthesized=28`, `batches=2`)
  - `jev_call_id`: `01a2ad6c-f406-7000-8def-453386b33f6c`
  - `jev_call_ids`: `["01a2ad6c-f406-7000-8def-453386b33f6c", "01a2ad6c-f498-7000-b58f-3a55ccf18090"]`
  - `estimated_cost_usd`: `0.000327894` (`typesafe_std_2027_0.042_per_1M_in_0_out`)
  - **Batch 1 verdict:** `prior_art_relevance=3.28/4` (`conf=0.64`), `box_a_status=mixed_tradeoffs`, `box_z_ready=0.10`, `tri_state=escalate` (`4464 in / 88 out` tokens)
  - **Batch 2 verdict:** `prior_art_relevance=2.48/4` (`conf=0.52`), `box_a_status=thin_evidence`, `box_z_ready=0.07`, `tri_state=escalate` (`3343 in / 88 out` tokens)
- **Key Diagnostic Finding (Honesty Receipt):** `jev-1.16.0` correctly emitted `tri_state="escalate"` and low `box_z_ready` (`0.10` / `0.07`) because `research_swarm.py` currently slices `excerpt = text[:400]`, which captures mostly arXiv/GitHub navigation chrome rather than paper abstracts or README bodies. This directly motivates the **Box A** readability/main-content extraction upgrade below.

#### Prior-Art Pyramid Across 4 Frontier Pillars (28/28 Live-Fetched Primary Sources)

##### Pillar 1 — Procedural Memory & Trajectory-to-Program Compilers
| Source (Live-Fetched `OK`) | Type | Core Mechanism / Role in Pyramid |
| --- | --- | --- |
| [OSWorld](https://arxiv.org/abs/2404.07972) · [repo](https://github.com/xlang-ai/OSWorld) | Benchmark | Real-OS multimodal task evaluation across open-ended desktop environments (NeurIPS 2024). |
| [Mind2Web](https://arxiv.org/abs/2306.06070) · [repo](https://github.com/OSU-NLP-Group/Mind2Web) | Benchmark | Generalist cross-website action trajectories and real-DOM interaction grounding (NeurIPS 2023 Spotlight). |
| [Voyager](https://arxiv.org/abs/2305.16291) · [repo](https://github.com/MineDojo/Voyager) | Architecture | Lifelong open-ended skill library storing verified executable programs instead of raw prompt replays. |
| [Agent Workflow Memory (AWM)](https://arxiv.org/abs/2409.07429) | Architecture | Induces reusable workflow abstractions from successful trajectories to reduce redundant reasoning steps. |

##### Pillar 2 — Non-Ceiling Self-Evolving Coding Swarms & Prompt/Code Evolution
| Source (Live-Fetched `OK`) | Type | Core Mechanism / Role in Pyramid |
| --- | --- | --- |
| [GEPA](https://arxiv.org/abs/2507.19457) · [repo](https://github.com/gepa-ai/gepa) | Optimizer | Reflective prompt/code evolution leveraging execution traces and Pareto frontiers instead of scalar RL rewards. |
| [EvoPrompt](https://arxiv.org/abs/2309.08532) | Optimizer | Couples LLM mutation/crossover operators with evolutionary search over discrete prompts. |
| [Darwin Gödel Machine](https://arxiv.org/abs/2505.22954) | Architecture | Open-ended archive-based evolution of self-modifying coding agents gated by empirical benchmark validation. |
| [AlphaEvolve](https://arxiv.org/abs/2506.13131) | Architecture | Evolutionary coding loop using automated evaluators to discover verified algorithmic improvements. |
| [SWE-bench](https://www.swebench.com/) · [repo](https://github.com/SWE-bench/SWE-bench) | Arena | Real-world GitHub issue resolution leaderboards (Verified, Multilingual, Multimodal, Lite, SWE-smith). |

##### Pillar 3 — Universal Multi-App OS Computer Use & Fast Visual Grounding
| Source (Live-Fetched `OK`) | Type | Core Mechanism / Role in Pyramid |
| --- | --- | --- |
| [ScreenSpot-Pro](https://arxiv.org/abs/2504.07981) | Benchmark | High-resolution professional desktop GUI grounding stress test (small icons, dense toolbars, zero-AXTree canvases). |
| [UI-TARS](https://arxiv.org/abs/2501.12326) · [repo](https://github.com/bytedance/UI-TARS) | Model | Native end-to-end GUI interaction model unifying perception, grounding, and action generation. |
| [OmniParser](https://arxiv.org/abs/2408.00203) · [repo](https://github.com/microsoft/OmniParser) | Grounder | Pure-vision screen parser emitting structured interactable regions and captions for zero-AXTree apps. |
| [OS-Atlas](https://arxiv.org/abs/2410.23218) · [repo](https://github.com/OS-Copilot/OS-Atlas) | Model | Cross-platform foundation action model for generalist GUI grounding across desktop, web, and mobile. |

##### Pillar 4 — Swarm-Native Cellular Architecture & Conflict-Free Parallel Agent Codebases
| Source (Live-Fetched `OK`) | Type | Core Mechanism / Role in Pyramid |
| --- | --- | --- |
| [MAST](https://arxiv.org/abs/2503.13657) | Taxonomy | Empirical failure taxonomy (*Why Do Multi-Agent LLM Systems Fail?*) separating design, alignment, and verification failures. |
| [AgentScope](https://arxiv.org/abs/2402.14034) | Platform | Multi-agent orchestration platform emphasizing fault tolerance and explicit message-passing boundaries. *(Note: fetched title confirmed this ID is AgentScope rather than SWE-agent.)* |
| [Mixture-of-Agents](https://arxiv.org/abs/2406.04692) | Pattern | Layered proposer-aggregator topologies trading parallel breadth for synthesis quality. |
| [AutoGen](https://arxiv.org/abs/2308.08155) · [repo](https://github.com/microsoft/autogen) | Framework | Event-driven multi-agent conversation runtime. |
| [SWE-agent](https://github.com/SWE-agent/SWE-agent) | Interface | Agent-Computer Interface (ACI) design showing tool ergonomics govern real issue-resolution rates. |
| [Amdahl's Law](https://en.wikipedia.org/wiki/Amdahl%27s_law) | Law | Serialized bottlenecks (central registries, shared god-files, lock contention) upper-bound swarm speedup regardless of worker count. |

#### Receipts vs. Deductions vs. Hypotheses
- **Receipts (Verified Live):**
  - All 28 primary URLs above returned `OK` via real persistent-profile browser swarm (`46.303s`, `0` 429s, `0` handoffs).
  - Hosted `jev-1.16.0` evaluated all 28 sources across 2 dynamic batches with zero `[:16]` truncation (`call_ids`: `01a2ad6c-f406-7000-8def-453386b33f6c`, `01a2ad6c-f498-7000-b58f-3a55ccf18090`, total cost `$0.000327894`).
  - `jev-1.16.0` returned HTTP 422 when `score` lacked explicit `criteria`, confirming schema validation must stay coupled to `jev_s1_adapter.py`.
  - Both hosted Jev batches scored `box_z_ready <= 0.10` (`tri_state="escalate"`) on 400-char nav-heavy page prefixes.
- **Deductions (Follow Directly from Receipts + Code):**
  - First-400-char HTML extraction (`DEFAULT_EXCERPT_CHARS = 400`) systematically feeds navigation chrome to hosted Jev on arXiv and GitHub, capping synthesis signal even when `tabs_succeeded == 28/28`.
  - Removing static slot caps (`[:16]`, `MAX_TABS`) and gating only on RAM headroom + per-domain rate limits + payload-budget chunking allows full-corpus synthesis at sub-millidollar hosted Jev cost (`$0.00033` for 28 sources).
- **Hypotheses (Require Empirical Measurement in `v3.6.0`–`v3.7.0`):**
  - Replacing raw-prefix excerpts with main-content extractors (arXiv `<blockquote class="abstract">`, GitHub README body, `<article>/<main>`) will lift hosted Jev `prior_art_relevance` confidence and `box_z_ready` materially without hallucinated claims.
  - Compiling repeated Ghost Hands UI traces into parameterized deterministic SmartScripts (`trajectory_cerebellum.py`) will cut per-task wall time and LLM token spend compared to open-loop replanning.
  - Coupling `gepa` reflective Pareto mutation to an uncheatable holdout `eval_arena` will outperform single-objective prompt edits on real repository tasks.

#### `v3.6.0`–`v3.7.0` Box A (High-ROI Near-Term Unlocks) & Box Z (Moonshot Breakthroughs)

| Horizon | Target Fractalpus Organ | Concrete Change | Falsification Criterion |
| --- | --- | --- | --- |
| **Box A (`v3.6.0`)** | `fractalpus/research_swarm.py` | **Main-Content Extractor & Abstract/README Reader:** Extract `<article>`, `<main>`, arXiv `blockquote.abstract`, and GitHub README text instead of first-400-char nav chrome; raise excerpt budget per source dynamically inside the 12k-char batcher. | Re-run the exact 28-URL swarm: `box_z_ready` must rise significantly above `0.10` and `prior_art_relevance` must stop flagging boilerplate/nav chrome. |
| **Box A (`v3.6.0`)** | `fractalpus/trajectory_cerebellum.py` | **Trajectory-to-SmartScript Compiler (AWM + Voyager pattern):** Promote repeated verified Ghost Hands trajectories (2+ passing runs) into parameterized, replay-verified deterministic scripts with drift-fallback to vision grounding. | Measure task wall-time, LLM call count, and pass rate across 10 repeated workflows; fail if compiled script replay is slower or less reliable than direct replanning. |
| **Box A (`v3.6.0`)** | `fractalpus/cul/choreographer.py` + AXTree+Vision grounding | **Tiered Grounding Cascade:** Fast AXTree/DOM selectors first, OmniParser/UI-TARS-style vision region grounding only on zero-AXTree or selector-miss surfaces, benchmarked on ScreenSpot-Pro-style high-DPI dense UIs. | Grounding hit-rate and median step latency on zero-AXTree canvas/dense-toolbar tasks must strictly beat pure-AXTree and pure-screenshot baselines. |
| **Box A (`v3.6.0`)** | `fractalpus/architect` (Amdahl Contention splits) | **Amdahl Contention Auditor:** Flag central registries, shared config god-files, and cross-lane lock surfaces that force serialized merges across parallel L3/worker lanes; suggest drop-in cell refactors. | Track merge-conflict rate and wave critical-path wall time before/after splitting flagged god-files; revert if churn increases without lowering serial wait. |
| **Box Z (`v3.7.0`)** | `fractalpus/eval_arena` + `fractalpus/gepa` | **Non-Ceiling Self-Evolving Coding Loop (GEPA + DGM + AlphaEvolve):** Maintain a Pareto archive of PCP roles/prompts/SmartScripts mutated via trace-reflective edits and gated strictly by uncheatable holdout arenas (real tasks, mutation-tested checks, zero mock-tautologies). | Holdout-set pass rate must improve over baseline without regressing latency, cost, or `anti_theater_guard.py` findings; discard any mutation that games training slices. |
| **Box Z (`v3.7.0`)** | `fractalpus/research_swarm.py` + `fractalpus/bus` | **Stigmergic Auto-Updating Prior-Art Pyramid:** Periodically refresh tracked primary sources via persistent-profile swarm, diff semantic claims via hosted `jev-1.16.0`, and automatically supersede stale graveyard entries with bi-temporal timestamps (`valid_from`, `superseded_by`). | Zero unverified memory reuse: stale claims whose primary source changed must flip `superseded_by` with a live receipt `call_id`. |

#### Bi-Temporal Graveyard (Rejected Anti-Patterns & Dead Ends)

| Dead-End / Anti-Pattern | Signature | Boundary Conditions | Falsifying Receipt | `valid_from` |
| --- | --- | --- | --- | --- |
| Static `ok_items[:16]` synthesis cap | Silently truncates sources beyond 16 during hosted Jev synthesis | Any swarm run with `tabs_succeeded > 16` | Live 28-tab swarm requires dynamic chunking (`batches=2`, `sources_synthesized=28`, zero dropped URLs). | `2026-12-25` |
| Unspecified `criteria` on hosted `jev-1.16.0` `score` questions | Sends `{type: "score", instructions: ...}` without `criteria` list | All hosted `https://api.typesafe.ai/v1/systemone` calls | First live run returned HTTP 422 (`missing: criteria`); fixed by emitting explicit `criteria`. | `2026-12-25` |
| Raw `text[:400]` prefix extraction for research synthesis | Feeds arXiv/GitHub header/nav chrome instead of abstract/README body | Any content-heavy HTML page with top nav > 400 chars | Hosted `jev-1.16.0` honestly returned `box_z_ready=0.07..0.10` and `tri_state="escalate"`. | `2026-12-25` |
| Memory-based arXiv ID citation without live fetch | Assumes an arXiv ID matches a paper title without reading fetched `<title>` | Prior-art reports citing papers from LLM memory | Live fetch proved `arxiv.org/abs/2402.14034` is *AgentScope*, not *SWE-agent*. | `2026-12-25` |
| Proxy/mock-tautology testing & dishonest Jev cost/hosting framing | Misrepresents hosted Jev as zero-cost/on-device or substitutes regex checks for live E2E receipts | All Fractalpus verification & public docs | `jev-1.16.0` is hosted (`typesafe_std_2027_0.042_per_1M_in_0_out`, live receipt `$0.000327894`). | `2026-12-25` |

---

## Section 3: First-Time Public-Surface Visitor Audit (`v3.5.0`)

A cold-start developer audit was performed against the live `josh-p-dev/Fractalpus` `v3.5.0` GitHub Release, `README.md`, `llms.txt`, all Living Docs listed in `docs/LIVING_DOCS_MANIFEST.json`, and recent open issues / merged PRs.

### 3.1 Surface-by-Surface Verdict Table

| Surface | Verdict | Honesty Tier | Key Findings |
| :--- | :---: | :---: | :--- |
| **GitHub Release `v3.5.0` & Assets** | **PASS** | `LIVE_VERIFIED` | All 7 release assets return `HTTP 200` with exact `Content-Length` matching GitHub metadata. All 5 entries in `SHA256SUMS.txt` match the GitHub asset SHA-256 digests (`fractalpus-3.5.0-provenance.json` is uploaded separately without a line in `SHA256SUMS.txt`). |
| **`README.md`** | **DRIFT** | `DRIFT_FOUND` | Badge and Quickstart wheel URL correctly target `v3.5.0`. Three drifts found (filed `#2015`): broken relative link at `README.md:424` (`tests/test_overlays_rollups_blind_review.py`), stale `### v3.4.1 — Latest, Live on main` heading at `README.md:148`, and `shift_budgets` turn thresholds at `README.md:261` (and table at `:483-486`) (`150/240` vs `15/20` in `fractalpus.config.json:52-80`). |
| **`llms.txt`** | **DRIFT** | `DRIFT_FOUND` | Header, wheel URL, and autogen block correctly reflect `v3.5.0`. Four internal hand-maintained drifts found (filed `#2017`): `17 Bundled Skills` (`llms.txt:78`) vs `18` listed/autogen; `56 scripts/*.py` (`llms.txt:115`) vs `68` autogen; `fractalpus gear` default `eco` (`llms.txt:46`) vs `cruise` (`fractalpus.config.json:210`); `pcp_rotation_compactions: 2` (`llms.txt:34`) vs `1` (`fractalpus.config.json:63`). |
| **`docs/CAPABILITIES-AND-ROADMAP.md`** | **DRIFT** | `DRIFT_FOUND` | Header and Live Today table match `v3.5.0` and pass Hosted-Jev honesty. However, lines `24-27` still list shipped `v3.4.0` and `v3.5.0` items under `## Planned Roadmap` as "not yet shipped" (filed `#2016`). |
| **`docs/ARCHITECTURE.md`** | **PASS** | `UNIT_VERIFIED` | Header, autogen block, and Section 4 intro match `v3.5.0`; 0 broken internal links; 0 Hosted-Jev honesty violations. |
| **`docs/ROADMAP.md`** | **PASS** | `UNIT_VERIFIED` | Correctly marks `v3.3.0` and `v3.4.0` as `shipped`, `v3.5.0` as `shipped/current`, and `v3.6.0` / `v3.7.0+` as `planned`. |
| **`docs/AGENT-SETUP.md`** | **PASS** | `UNIT_VERIFIED` | Header, pinned wheel URL, and autogen block match `v3.5.0`; 0 broken internal links; 0 Hosted-Jev honesty violations. |
| **Hosted-Jev Honesty Check** | **PASS** | `UNIT_VERIFIED` | `0` occurrences of forbidden phrases (`local jev`, `$0 jev`, `in-process jev`) across all 6 audited docs. |
| **Public Hygiene Check (`scripts/check_public_hygiene.py`)** | **PASS** | `UNIT_VERIFIED` | `Public Hygiene & Parity Check: PASS` (`files_scanned: 736`, `plugin.json=3.5.0`, `pyproject.toml=3.5.0`, `doc_sync: cli=59 roles=9 skills=18 docs=4 levels=5`). |
| **Open Issues Hygiene (limit 50)** | **PASS (minor)** | `LIVE_VERIFIED` | `30` open issues checked: `0` missing `status:*` labels, `0` raw `## Level Contract` titles, `1` legacy epic (`#347`) missing a `priority:*` label. |
| **Recent Merged PRs Hygiene (limit 25)** | **INFO** | `LIVE_VERIFIED` | `25/25` recent merged PRs carry clear conventional commit titles (`feat`, `fix`, `refactor`, `ci`, `chore`); `0/25` carry GitHub PR labels (process observation for `v3.6.0`). |

### 3.2 Verified `v3.5.0` Release Assets & Checksum Receipt

Source: `gh release view v3.5.0 --repo josh-p-dev/Fractalpus` (published `2026-12-25T13:22:29Z`).

| Asset | HTTP | Content-Length (bytes) | Size Match | `SHA256SUMS.txt` Match |
| :--- | :---: | :---: | :---: | :---: |
| `fractalpus-3.5.0-py3-none-any.whl` | `200` | `5946523` | Exact | `OK` (`sha256:a53d640b...`) |
| `fractalpus-3.5.0.tar.gz` | `200` | `4574529` | Exact | `OK` (`sha256:46c98307...`) |
| `cul_cli-windows-x86_64.exe` | `200` | `804864` | Exact | `OK` (`sha256:5842fdf5...`) |
| `culd-windows-x86_64.exe` | `200` | `1047040` | Exact | `OK` (`sha256:56d7e91a...`) |
| `fractalpus-cul-windows-x86_64.zip` | `200` | `772473` | Exact | `OK` (`sha256:82403960...`) |
| `fractalpus-3.5.0-provenance.json` | `200` | `2212` | Exact | Not listed in `SHA256SUMS.txt` |
| `SHA256SUMS.txt` | `200` | `473` | Exact | Self-manifest |

All 5 release artifacts listed in `SHA256SUMS.txt` match their GitHub-reported SHA-256 digests verbatim.

### 3.3 Filed Deduplicated GitHub Tickets (`Epic #1992`)

| Issue | URL | Priority | Label | Surface | Summary |
| :---: | :--- | :---: | :---: | :--- | :--- |
| **`#2015`** | https://github.com/josh-p-dev/Fractalpus/issues/2015 | `priority:P1` | `type:bug` | `README.md` | Broken relative link (`README.md:424`), stale `v3.4.1 — Latest` heading (`README.md:148`), and `shift_budgets` turn mismatch (`README.md:261`, `:483-486`). |
| **`#2016`** | https://github.com/josh-p-dev/Fractalpus/issues/2016 | `priority:P2` | `type:hygiene` | `docs/CAPABILITIES-AND-ROADMAP.md` | Shipped `v3.4.0` and `v3.5.0` items still listed under `## Planned Roadmap` (`docs/CAPABILITIES-AND-ROADMAP.md:24-27`). |
| **`#2017`** | https://github.com/josh-p-dev/Fractalpus/issues/2017 | `priority:P2` | `type:bug` | `llms.txt` | Hand-maintained counts and config defaults drift from autogen block and `fractalpus.config.json` (skills, scripts, gear default, `pcp_rotation_compactions`). |

### 3.4 Actionable Cold-Start UX Improvements for `v3.6.0`

1. **Eliminate hand-maintained counts in `llms.txt`:** Move the skills count, script count, `gear_state.default`, and `pcp_rotation_compactions` lines into the `scripts/sync_living_docs.py` autogen block so they can never drift after a release.
2. **Add `v3.5.0` summary to `README.md` "What's New":** Automate or gate the `Latest, Live on main` heading in `scripts/check_release_parity.py` so `README.md` never lags behind `pyproject.toml`.
3. **Include `fractalpus-3.5.0-provenance.json` in `SHA256SUMS.txt`:** Or explicitly document why only the 5 binary/package artifacts are hashed.
4. **Filter shipped milestones out of `Planned Roadmap` in `docs/CAPABILITIES-AND-ROADMAP.md`:** Derive the `Planned Roadmap` bullet list from the same status field that powers `docs/ROADMAP.md`.
5. **Backfill `priority:*` label on legacy Epic `#347`:** Keep the open-issue board 100% uniformly triaged.
