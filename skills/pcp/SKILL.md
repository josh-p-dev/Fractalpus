---
name: pcp
description: >-
  Inspect, customize, pin breadcrumbs on, or render your 5x8 DRY Role + LevelN
  Post-Compaction Prompt (PCP). Automatically injected on context CHECKPOINT
  compactions via PreInvocation (escalating to [SHIFT_ROTATION_TRIGGER] at
  pcp_rotation_compactions+) and auto-minted by fractalpus bus on shift spawns.
---

# `/pcp` — 5x8 DRY Role + LevelN Post-Compaction Prompt Engine

Never lose your role, level contract, hard constraints, or live mid-shift breadcrumbs when a conversation hits context compaction — and never force the Founder to set post-compaction prompts manually.

---

## 1. How the 5x8 DRY Composable Stack Works

Every post-compaction prompt is compiled on the fly by `<PLUGIN_ROOT>/scripts/pcp_engine.py` from reusable layers with config-driven placeholders (`{{MODEL_L0}}`, `{{MODEL_L1}}`, `{{MODEL_L2}}`, `{{MODEL_L3}}`, `{{MODEL_L3_SUBAGENT}}`, `{{MODEL_WORKER}}`, `{{MODEL_SUBAGENT}}`, `{{MODEL_PEER_SNIPER}}`, `{{MAX_PARALLEL_L3_PER_L2}}`, `{{MAX_SUBAGENTS_PER_L3}}`, `{{BANNED_MODELS}}`) populated straight from `fractalpus.config.json`:

1. **Universal Base (`<PLUGIN_ROOT>/pcp/base.md`):** Honesty Ladder, Founder supremacy, Box A + Box Z ambition, zero LLM polling loops, read-back verification, universal safety rails, and config-driven model routing.
2. **5 Level-N Contracts (`<PLUGIN_ROOT>/pcp/levels/{l0,l1,l2,l3,worker}.md`):**
   - `l0`: Board-facing executive; protect Founder SNR; spawn independent L1 conversations via `fractalpus bus launch-one --level L1`; cross-model triangulation.
   - `l1`: Mission/domain coordinator; manage L2 constellation via `fractalpus bus launch-one --level L2` + seal `SHIFT_HANDOFF.md` + `DONE.json`.
   - `l2`: Scoped coordinator/lead; spawns independent L3 conversations (`fractalpus bus launch-one --level L3 --auto-role-layer`) or leaf `/swarm` workers (`models.worker`); respects `l2_direct_edit_soft_limit` and `l2_enforce_mode`.
   - `l3`: Deepest independent conversation tier (hard L4+ ceiling); Mode A top-level L3 (`{{MODEL_L3}}`) with inherited `--parent-issue` and strict `--owned-glob`; optional Mode B atomic subagents (max `{{MAX_SUBAGENTS_PER_L3}}`, `{{MODEL_L3_SUBAGENT}}`) with mandatory read-only verifier separation.
   - `worker`: Intra-conversation `/swarm` specialist or atomic subagent; strict disjoint file ownership; anti-monkey-paw verification.
3. **8 Role Lenses (`<PLUGIN_ROOT>/pcp/roles/{architect,builder,chief_of_staff,coordinator,integrator,researcher,skeptic,verifier}.md`):** Reusable lenses (plus optional repo additions under `<repo>/.ops/pcp/{levels,roles}/*.md`).
4. **Optional Project Overlay (`<repo>/.ops/pcp/project.md`):** Project-specific stack locks, compute/path rules, and domain quality bars stamped by `fractalpus init` / `/init-org`.
5. **Live Shift Card + Dynamic Pins (`pcp_card.json`):** Auto-minted by `fractalpus bus launch` / `launch-one` (indexed by `conversationId` under `<ops_runtime_dir>/shifts/<cid>.json` or `<repo>/.ops/shifts/<cid>.json`, with conversation-private overrides in `<artifactDirectoryPath>/scratch/pcp_card.json`). Manual interactive chats with no card cleanly default to `L0 / coordinator`.

*Tip:* Inspect the live 4-tier fleet tree with `fractalpus bus status --manifest <path> --tree`, rebind children after rotation with `fractalpus bus rebind --manifest <path> --parent-cid <NEW_CID>`, and retire completed shifts with `fractalpus bus retire --conversation-id <CID> --archive`.

---

## 2. Automatic Compaction Recovery (`hooks/pcp_recovery_hook.py`)

`hooks.json` registers `pcp_recovery_hook.py` on `PreInvocation`:

- **Normal calls (no new `SYSTEM` `CHECKPOINT` `status=="DONE"` in `transcript.jsonl`):** O(1) stat + incremental byte-offset check -> returns `{}` (`0` injected tokens).
- **First call after `CHECKPOINT #1`:** Injects the compiled DRY PCP via `PreInvocationHookResult` (`injectSteps -> systemMessage`), then immediately debounces to `{}` on the next call.
- **First call after `shift_budgets.pcp_rotation_compactions`+ (configurable in `fractalpus.config.json`):** Injects the compiled DRY PCP **PLUS** `[SHIFT_ROTATION_TRIGGER]` (*"Excellent work. Your shift is over. The mission continues."*), prompting a clean `/shift-handoff`.

---

## 3. Agent & Founder CLI Commands (`scripts/pcp_engine.py`)

> **Note:** No dedicated top-level PCP subcommand exists on the `fractalpus` CLI yet. Use the verified `python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py"` entrypoint below.

### Inspect Active Shift Card & Token Budget
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" inspect --cwd "<repo>" --conversation-id "<CID>"
```

### Pin a Live Mid-Shift Breadcrumb (Survives Compaction!)
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" pin "Waiting on L1-A and L1-B Shift 2; keep tracked repo read-only" \
  --cwd "<repo>" --conversation-id "<CID>" --artifact-dir "<ARTIFACT_DIR>"
```
*(Pass `--remove 1` to drop a pin or `--clear` to reset pins.)*

### Initialize / Change Your Role or Level Mid-Session
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" init \
  --level L3 --role builder --slot "scoped_slice" \
  --conversation-id "<CID>" --artifact-dir "<ARTIFACT_DIR>" --cwd "<repo>" \
  --pin "Branch feat/my-change; verify zero leaks before closeout"
```

### Render DRY PCP Directly for Codex / Peer Sniper Briefs
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" render --format codex --level worker --role skeptic --cwd "<repo>"
```
Prepend or embed that compiled block in any `scripts/invoke_astra_portable.py` audit prompt so both harnesses share the exact same DRY org + project invariants!
