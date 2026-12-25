---
name: pcp
description: Inspect, pin, or render the DRY Role + LevelN Post-Compaction Prompt (PCP) matrix (discovered dynamically from pcp/levels/*.md x pcp/roles/*.md) auto-injected on CHECKPOINT compactions.
---

# `/pcp` — DRY PCP Engine (`pcp/levels/*.md` x `pcp/roles/*.md`)

Compiled by `<PLUGIN_ROOT>/scripts/pcp_engine.py` with `fractalpus.config.json` placeholders: `{{MODEL_L0}}`, `{{MODEL_L1}}`, `{{MODEL_L2}}`, `{{MODEL_L3}}`, `{{MODEL_L3_SUBAGENT}}`, `{{MODEL_WORKER}}`, `{{MODEL_SUBAGENT}}`, `{{MODEL_PEER_SNIPER}}`, `{{MAX_PARALLEL_L3_PER_L2}}`, `{{MAX_SUBAGENTS_PER_L3}}`, `{{BANNED_MODELS}}`.

## 1. Dynamic Stack (`pcp/levels/*.md` x `pcp/roles/*.md`, Strict 4-Tier)
`L0 -> L1 -> L2 -> Top-Level Mode A L3 -> Native /swarm Atomic Workers & Subagents`.
1. **Base (`pcp/base.md`):** Canonical rules (with `rules/AGENTS.md`).
2. **Levels (`pcp/levels/{l0,l1,l2,l3,worker}.md`):**
   - `l0`: Executive; `launch-one --level L1`; cross-model triangulation.
   - `l1`: Coordinator; `launch-one --level L2`; `SHIFT_HANDOFF.md` + `DONE.json`.
   - `l2`: Lead; `launch-one --level L3 --auto-role-layer`; `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0` (zero direct product edits, native `/swarm` workers, or `invoke_subagent(research)` at L0/L1/L2 — bus manifest fan-out only).
   - `l3`: Deepest tier (hard `L4+` ceiling); Mode A (`{{MODEL_L3}}`, `--parent-issue`, `--owned-glob`); Mode B subagents (`{{MAX_SUBAGENTS_PER_L3}}`, `{{MODEL_L3_SUBAGENT}}`); `#unlimited` (`null`) default parallelism, `topology.sniper_max_files: 20`.
   - `worker`: `/swarm` specialist/subagent (spawned ONLY by L3); disjoint files; anti-monkey-paw.
3. **Roles (`pcp/roles/*.md`, dynamically discovered)** + `.ops/pcp/{levels,roles}/*.md`.
4. **Project (`<repo>/.ops/pcp/project.md`):** Stamped by `fractalpus init --auto` (config: `fractalpus config`).
5. **Card (`pcp_card.json`):** Minted by `fractalpus bus launch`/`launch-one` in `<ops_runtime_dir>/shifts/<cid>.json` (override: `<artifactDirectoryPath>/scratch/pcp_card.json`; default: `L0/coordinator`).

Fleet (Push-First Comms v2): `fractalpus bus status --manifest <p> --tree` | `send` (`@l0`, `@cos`, `@parent`, `#pr-ready`) | `directory` | `inbox` | `done` | `rebind --manifest <p> --parent-cid <CID>` | `retire --conversation-id <CID> --archive`. Singleton watchdog: `fractalpus autopilot` / `supervisor-daemon` (`120s` nudge -> `240s` parent alert); `hooks/stop_push_hook.py` safety net.

## 2. Hook (`hooks/pcp_recovery_hook.py`)
`PreInvocation`: O(1) offset check -> `{}` normally; injects PCP on `CHECKPOINT #1`; adds `[SHIFT_ROTATION_TRIGGER]` at `shift_budgets.pcp_rotation_compactions`+.

## 3. CLI (`scripts/pcp_engine.py`)
No top-level `fractalpus` PCP subcommand yet:
```bash
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" inspect --cwd "<repo>" --conversation-id "<CID>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" pin "<note>" --cwd "<repo>" --conversation-id "<CID>" --artifact-dir "<DIR>" # --remove N|--clear
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" init --level L3 --role builder --slot "<s>" --conversation-id "<CID>" --artifact-dir "<DIR>" --cwd "<repo>" --pin "<note>"
python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" render --format codex --level worker --role skeptic --cwd "<repo>"
```
