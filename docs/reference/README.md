# Technical Reference (`docs/reference/`)

Active architecture specifications, ADRs, verification gates, and subsystem technical references. For operational playbooks, see [docs/guide/](../guide/README.md). For historical wave logs, experiment writeups, and receipts, see [docs/archive/research/](../archive/research/README.md).

---

## Core Architecture, ADRs & Philosophy

- [ADR-001-v3-living-organism-sloc-budget.md](ADR-001-v3-living-organism-sloc-budget.md) — v3.0.0 living organism SLOC & anti-bloat budget
- [ORIGIN_AND_PHILOSOPHY.md](ORIGIN_AND_PHILOSOPHY.md) — Origin & design philosophy
- [STRATEGIC_CONTINUITY.md](STRATEGIC_CONTINUITY.md) — Cold-start & compaction continuity contract
- [OPS_LIFECYCLE.md](OPS_LIFECYCLE.md) — Ops lifecycle, L0 guard & CI router
- [live_control_plane_wiring.md](live_control_plane_wiring.md) — Live control-plane wiring
- [MODEL_GEARING_CONFIG.md](MODEL_GEARING_CONFIG.md) — Model gearing & mutable ban configuration
- [PEER-REVIEWERS.md](PEER-REVIEWERS.md) — Cross-family peer reviewers
- [POLYGLOT_ONBOARD.md](POLYGLOT_ONBOARD.md) — Cold polyglot onboarding
- [PRIVACY-AIRGAP.md](PRIVACY-AIRGAP.md) — Privacy & airgap mode
- [rotation-resilience.md](rotation-resilience.md) — Rotation resilience
- [budget_ledger_and_resilience.md](budget_ledger_and_resilience.md) — Budget ledger & resilience
- [consumer_auto_upgrade_and_compounding.md](consumer_auto_upgrade_and_compounding.md) — Consumer auto-upgrade & compounding
- [UPGRADE-AND-MIGRATION.md](UPGRADE-AND-MIGRATION.md) — Upgrade & migration guide
- [UPGRADING.md](UPGRADING.md) — Upgrading Fractalpus

## Topology, Multi-Agent Coordination & Comms

- [HETERARCHY_TOPOLOGY.md](HETERARCHY_TOPOLOGY.md) — Heterarchy decision-lease topology (`--topology heterarchy`)
- [HETERARCHY_REPLAY.md](HETERARCHY_REPLAY.md) — Heterarchy decision log replay
- [DISPATCH_TOPOLOGY_ROUTER.md](DISPATCH_TOPOLOGY_ROUTER.md) — Dispatch-time topology router (superseded)
- [TOPOLOGY_RACE.md](TOPOLOGY_RACE.md) — Three-way topology race CLI
- [LIVE_TOPOLOGY_RACE.md](LIVE_TOPOLOGY_RACE.md) — Live 3-way topology race harness
- [speculative_race.md](speculative_race.md) — Speculative race runner
- [ADAPTIVE-VELOCITY-SPINE.md](ADAPTIVE-VELOCITY-SPINE.md) — Adaptive velocity spine
- [fractalwire_agent_comms.md](fractalwire_agent_comms.md) — FractalWire (`FWP`) agent-to-agent wire protocol
- [blackboard_collective_iq.md](blackboard_collective_iq.md) — Collective IQ blackboard & causal graveyard
- [MULTI-MANIFEST-BUS-DX.md](MULTI-MANIFEST-BUS-DX.md) — Multi-manifest bus DX & ergonomics
- [STIGMERGIC-BUS-ECONOMICS.md](STIGMERGIC-BUS-ECONOMICS.md) — Stigmergic bus economics
- [STIGMERGY-WORKFLOW-COMPILER.md](STIGMERGY-WORKFLOW-COMPILER.md) — Stigmergy workflow compiler
- [COSWARM_ZERO_TRUST.md](COSWARM_ZERO_TRUST.md) — Coswarm zero-trust contributor/PR policy gate
- [world_contract_pivot_quorum.md](world_contract_pivot_quorum.md) — World contract, pivot controller & quorum policy
- [SHIFT_BRIEF_CACHE.md](SHIFT_BRIEF_CACHE.md) — Shift brief cache
- [COMPILED_OPS_SKILLS.md](COMPILED_OPS_SKILLS.md) — Compiled ops skills
- [SMARTSCRIPTS-FLEET-OPS.md](SMARTSCRIPTS-FLEET-OPS.md) — Fleet-ops SmartScripts
- [smartscripts_engine.md](smartscripts_engine.md) — SmartScripts engine

## Jev System-1 & Visual Perception

- [JEV-SYSTEM1-ROUTER.md](JEV-SYSTEM1-ROUTER.md) — Jev System-1 router & bounded visual self-repair
- [JEV_LIVE_INTEGRATION.md](JEV_LIVE_INTEGRATION.md) — Hosted `jev-1.16.0` live integration
- [JEV_HOT_LOOP.md](JEV_HOT_LOOP.md) — JEV hot loop (`PostToolUse` spooled output filtering)
- [JEV_SYSTEM1_GATES.md](JEV_SYSTEM1_GATES.md) — Jev System-1 gates
- [JEV_TILE_SEARCH_AND_SPOOL.md](JEV_TILE_SEARCH_AND_SPOOL.md) — Jev tile search & spooled keep-filter
- [jev_visual_pyramid.md](jev_visual_pyramid.md) — Jev visual pyramid
- [jev_watch.md](jev_watch.md) — JEV watch daemon

## Ghost Hands

- [THERE_IS_NO_SPOON_ARCHITECTURE.md](THERE_IS_NO_SPOON_ARCHITECTURE.md) — World state & action channel architecture
- [cul_element_store_and_bridge.md](cul_element_store_and_bridge.md) — Element store, native bridge & tiered scheduler
- [cul_compounding_visual_qa.md](cul_compounding_visual_qa.md) — Compounding visual QA engine
- [CUL_COUNTERFACTUAL_GAUNTLET.md](CUL_COUNTERFACTUAL_GAUNTLET.md) — Counterfactual browser gauntlet
- [CUL_LIVE_COUNTERFACTUAL_REGRESSION.md](CUL_LIVE_COUNTERFACTUAL_REGRESSION.md) — Live counterfactual regression suite
- [cul_merge_radar_verifier.md](cul_merge_radar_verifier.md) — Merge radar Ghost Hands verifier
- [browser_farm_plan.md](browser_farm_plan.md) — Browser farm plan

## Verification, Guards & Merge Train

- [ANTI_THEATER_GUARD.md](ANTI_THEATER_GUARD.md) — Anti-theater guard
- [borax_anti_stub_enforcer.md](borax_anti_stub_enforcer.md) — Borax anti-stub enforcer
- [ELEGANCE_GATE.md](ELEGANCE_GATE.md) — Elegance gate
- [MUTATION_GATE.md](MUTATION_GATE.md) — Mutation gate
- [JUDGE_MUTATION_SUITE.md](JUDGE_MUTATION_SUITE.md) — Judge mutation suite
- [PROOF-CARRYING-VERIFIER.md](PROOF-CARRYING-VERIFIER.md) — Proof-carrying verifier
- [behavioral_crosscheck.md](behavioral_crosscheck.md) — Behavioral cross-check
- [evidence_capsule.md](evidence_capsule.md) — Evidence capsule extractor
- [repo_graph_and_symbol_guard.md](repo_graph_and_symbol_guard.md) — Repository code graph, symbol guard & fact cards
- [symbol_guard_live_hook.md](symbol_guard_live_hook.md) — Live symbol guard hook
- [ci_failure_triage.md](ci_failure_triage.md) — CI failure triage
- [MERGE_TRAIN_ASTRA.md](MERGE_TRAIN_ASTRA.md) — Merge train Astra audit & Jev cascade
- [TRAIN-AUTOPILOT.md](TRAIN-AUTOPILOT.md) — Train autopilot
- [overlays_rollups_and_blind_review.md](overlays_rollups_and_blind_review.md) — Overlays, rollups, baseline scoring & blind review

## RSI, Telemetry & Memory

- [RSI_ASTRA_LOOP.md](RSI_ASTRA_LOOP.md) — Operational RSI & challenger tournament
- [RSI_NORTH_STAR.md](RSI_NORTH_STAR.md) — North Star epistemic capability demo
- [SELF_HOST_LOOP.md](SELF_HOST_LOOP.md) — Self-host live activation loop
- [SHADOW-RSI-DAEMON.md](SHADOW-RSI-DAEMON.md) — Shadow RSI daemon
- [META_RSI_VITALS.md](META_RSI_VITALS.md) — Meta-RSI vitals
- [VELOCITY_TELEMETRY.md](VELOCITY_TELEMETRY.md) — Velocity telemetry
- [cognitive_profiler_trace_jit.md](cognitive_profiler_trace_jit.md) — Cognitive profiler & trace JIT
- [ASTRA_SCAR_HARVESTER.md](ASTRA_SCAR_HARVESTER.md) — Astra scar harvester
- [GRAVEYARD_RECALL.md](GRAVEYARD_RECALL.md) — Graveyard recall
- [PRIOR_ART_CONSULT.md](PRIOR_ART_CONSULT.md) — Prior-art & graveyard auto-consult
- [SLEEP-CONSOLIDATION.md](SLEEP-CONSOLIDATION.md) — Sleep consolidation & living brain engine

## Research Engines, Synthesis & Frontier Systems

- [FRONTIER-RESEARCH.md](FRONTIER-RESEARCH.md) — Frontier research & architecture blueprint (2024–2026)
- [FRONTIER-TOURNAMENT.md](FRONTIER-TOURNAMENT.md) — Frontier wave planner & speculative patch tournament
- [POSSIBILITY_FRONTIER.md](POSSIBILITY_FRONTIER.md) — Possibility frontier scanner
- [SINGULARITY-ARENA.md](SINGULARITY-ARENA.md) — Singularity Arena & friction-to-PR immune system
- [EXPERIMENT-SCIENTIST.md](EXPERIMENT-SCIENTIST.md) — Experiment scientist
- [ANYTIME-SCIENTIST.md](ANYTIME-SCIENTIST.md) — AnytimeScientist
- [AUTONOMOUS_SCIENTIST_CLI.md](AUTONOMOUS_SCIENTIST_CLI.md) — Autonomous Scientist CLI
- [ABSOLUTE-ZERO-AUTOCURRICULUM.md](ABSOLUTE-ZERO-AUTOCURRICULUM.md) — Absolute Zero (AZR) self-play autocurriculum
- [COEVOLUTION-FORGE.md](COEVOLUTION-FORGE.md) — Coevolution Forge
- [HIERARCHICAL-CEGIS.md](HIERARCHICAL-CEGIS.md) — Hierarchical CEGIS & library compression
- [INVENTION-SYNTHESIZER.md](INVENTION-SYNTHESIZER.md) — Invention synthesizer & hash-pinned executable capsules
- [CAUSAL-AGENT-REPLAY.md](CAUSAL-AGENT-REPLAY.md) — Causal agent replay
