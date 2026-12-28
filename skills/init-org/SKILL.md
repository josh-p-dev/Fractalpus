---
name: init-org
description: >-
  Bootstrap Fractalpus Layer-2 cartridge into any repo: lean AGENTS.md,
  .ops/MISSION.json, .ops/CURRENT.md, .ops/fractalpus.json, .codex/ bridge,
  interactive unlimited-default parallelism setup, and default-ON Ghost Hands privacy rails.
---

# `/init-org` — Bootstrap Layer-2 Cartridge

Wire any repo into Fractalpus without duplicating plugin prose (`pcp/base.md`, `rules/AGENTS.md` stay canonical).

## 1-Command CLI
```bash
fractalpus init --auto   # <3s stack-aware auto-profiler via `fractalpus stack-profile`
fractalpus config        # inspect/update unified config
fractalpus preset balanced
fractalpus models set --l0 <model> --l1 <model> --l2 <model> --l3 <model> --l3-subagent <model> --worker <model>
```
**Flagship Defaults (`fractalpus.config.json`, Rev 80 Helium-First Lean `cruise`):** `L0=gemini-4-neon-xhigh` (`Gemini Neon (XHigh)` / `Orchestrator (Neon)`), `L1=gemini-helium-high`, `L2=gemini-helium-medium`, `L3=gemini-helium-medium`, `l3_subagent/worker/subagent=gemini-helium-low`, `#unlimited` parallelism (`null` across all tiers). **Banned:** `flash_lite, flash-lite, claude, anthropic, opus, sonnet, haiku, hydrogen`. `peer_sniper_enabled: false` (strictly opt-in with 1-pass cap).

## Polyglot & Interactive Onboarding CLI
Run the polyglot onboarder or zero-friction wrapper to detect language stacks, stamp `.ops/fractalpus.json` (with `unlimited` concurrency and default-ON Ghost Hands), and update `.gitignore`:

```bash
# Interactive prompt (asks about unlimited vs. custom concurrency limits)
python -m fractalpus.polyglot_onboard --repo . --interactive
python scripts/quick_onboard.py --repo . --interactive

# Non-interactive explicit flags (use `unlimited` or a positive integer <N>)
python -m fractalpus.polyglot_onboard --repo . \
  --max-parallel-l1 unlimited \
  --max-parallel-l2-per-l1 unlimited \
  --max-parallel-l3-per-l2 unlimited \
  --max-subagents-per-l3 unlimited \
  --max-workers-per-l2 unlimited \
  --default-max-l2-per-l1 unlimited

python scripts/quick_onboard.py --repo . --dry-run \
  --max-parallel-l1 <N|unlimited> \
  --max-parallel-l2-per-l1 <N|unlimited> \
  --max-parallel-l3-per-l2 <N|unlimited> \
  --max-subagents-per-l3 <N|unlimited> \
  --max-workers-per-l2 <N|unlimited> \
  --default-max-l2-per-l1 <N|unlimited>
```

## Interactive Parallelism Onboarding Step
During onboarding, **always ask the user** whether they want:
- **`unlimited` concurrency across ALL tiers (`L1`, `L2`, `L3`, `/swarm` workers & subagents) — EXTREMELY HIGHLY RECOMMENDED (default)**, OR
- Optional custom numeric limits (`<N>`) only if they must enforce a strict API quota or hardware budget.

**Why `unlimited` is the core superpower of Fractalpus:**
Unbounded `unlimited` effective parallelism — bounded only by strict disjoint file ownership and causal independence — is the core superpower of Fractalpus. Arbitrary slot caps starve parallel fan-out, serialize independent work, introduce queue latency, and are antithetical to Fractalpus. Only set numeric caps when an external budget constraint explicitly requires throttling.

All 6 concurrency keys in `.ops/fractalpus.json` default to `null` (meaning `unlimited`):

| Config Key | Default | Meaning | CLI Flag |
| :--- | :--- | :--- | :--- |
| `topology.max_parallel_l1` | `null` (`unlimited`) | Concurrent L1 domain leads | `--max-parallel-l1` |
| `topology.max_parallel_l2_per_l1` | `null` (`unlimited`) | Concurrent L2 coordinators per L1 | `--max-parallel-l2-per-l1` |
| `topology.max_parallel_l3_per_l2` | `null` (`unlimited`) | Concurrent L3 shifts per L2 | `--max-parallel-l3-per-l2` |
| `topology.max_subagents_per_l3` | `null` (`unlimited`) | Concurrent subagents per L3 shift | `--max-subagents-per-l3` |
| `topology.max_workers_per_l2` | `null` (`unlimited`) | Concurrent `/swarm` workers per L2 | `--max-workers-per-l2` |
| `planning.default_max_l2_per_l1` | `null` (`unlimited`) | Default planned L2 fan-out per L1 | `--default-max-l2-per-l1` |

```json
{
  "topology": {
    "max_parallel_l1": null,
    "max_parallel_l2_per_l1": null,
    "max_parallel_l3_per_l2": null,
    "max_subagents_per_l3": null,
    "max_workers_per_l2": null
  },
  "planning": {
    "default_max_l2_per_l1": null
  }
}
```

## Autonomic Default-ON Ghost Hands & Hard Privacy Rails
Onboarding stamps `ghost_hands` enabled by default in `.ops/fractalpus.json`:

```json
{
  "ghost_hands": {
    "enabled": true,
    "tier_a_autonomous": true,
    "tier_b_require_human_confirm": true,
    "hard_privacy_rail": true,
    "captures_outside_git": true,
    "capture_gitignore_patterns": [
      ".ops/",
      ".ops/*key*",
      ".ops/.*key*",
      ".ops/captures/",
      "*.cul-capture.png",
      "*.cul-capture.mp4"
    ]
  }
}
```

- **Tier A (`tier_a_autonomous: true`):** Autonomous, hyper-parallel isolated browser/desktop execution for safe observation, navigation, verification, and non-destructive QA.
- **Tier B (`tier_b_require_human_confirm: true`):** Auto-pauses for explicit human confirmation before payments, external posts/messages, destructive mutations, or login/MFA/CAPTCHA walls.
- **Hard Privacy `.gitignore`:** Onboarding ensures the repository `.gitignore` excludes `.ops/`, `.ops/*key*`, `.ops/.*key*`, and raw capture artifacts (`.ops/captures/`, `*.cul-capture.png`, `*.cul-capture.mp4`), keeping captures and local keys strictly outside git history (`captures_outside_git: true`, `hard_privacy_rail: true`).
- **Hosted-Jev Honesty:** Jev Vision and System-1 triage call the hosted `jev-1.16.0` API (`https://api.typesafe.ai`) with verifiable receipts; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local.

## 4-System Yin-Yang Intelligence Keys (`OpenRouter + Jev`) — `[HIGHLY RECOMMENDED]`
Onboarding elevates **OpenRouter (`deepseek/deepseek-v4.1-flash-1214`) + Jev (`jev-1.16.0`)** together as a first-class **`[HIGHLY RECOMMENDED]`** setup step (with Automatic Transmission enabled by default: `adaptive_routing.mode: "active"`, `gear_state.auto_transmission: true`, `jev.enabled: true`, `jev.model: "jev-1.16.0"`, all 4 gears `fanout_cap: null`):

```bash
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
```

- **Cross-OS Echo-Free Safety:** Uses Python's `getpass.getpass()`, avoiding shell `read -s` differences across macOS `zsh`, Linux `bash`, and Windows `PowerShell` while never echoing secrets to stdout, logs, or shell history.
- **Automatic Orchestration:** Once configured, **Fractalpus automatically decides where, when, and how to invoke them** across hooks, SmartScripts, Auto-Composer, 1,000-mind Squads (`HyperSquadRunner`), log compaction, routing, and sleep distillation.
- **Offline Fail-Open:** If skipped or offline, Fractalpus falls back cleanly with **zero-crash offline fail-open fallback** to deterministic local heuristics.
- **Zero Secrets & Status Check:** Check `fractalpus keys status` (boolean/source check only, never prints key bytes). Never commit `~/.fractalpus/secrets.json`, `.ops/*key*`, or `.ops/.*key*`. See [`docs/guide/JEV-SETUP.md`](../../docs/guide/JEV-SETUP.md) for full details.

## How Downstream Agents Use Fractalpus's Full Power
1. **4-System Yin-Yang Stack:** `Blood S0` (`<5ms` `fractalpus-native`) + `Jev S1` (`jev-1.16.0` 3-outcome `act/escalate/hold` Legible Net & `fractalpus jev-craft`) + `Embedded DeepSeek S2` (`deepseek/deepseek-v4.1-flash-1214` via `fractalpus intel`, SmartScripts `embedded_s2`, `fractalpus compose` Auto-Composer, and `HyperSquadRunner` 100–1,000 parallel micro-minds) + `Frontier L0–L4 Swarm` (`fractalpus bus launch --manifest` & 1-hop `fractalpus bus launch-sniper`).
2. **Ghost Hands (`MAX CUL v4`):** `fractalpus cul` / `fractalpus hands` (`multitab`, `web-rag`, isolated desktop/browser actuation; Tier-A autonomous, Tier-B human confirm, captures gitignored).
3. **Living 23-Tool MCP Server & Day-0 `C5` Arrival Tablets:** `octopus_brain`, `wave_compile`, `octopus_quality`, `epistemic_tablets`, and `astra_sniper`.
4. **Shift-Left Quality, Speculative Coding Races & Media:** `fractalpus verify-falsify`, `fractalpus bon-mav race`, `fractalpus humanizer` (investigative zero-slop narrative), and `fractalpus podcast` (dual-voice zero-slop EBU R128 Kokoro audio).

## Manual / Agent-Guided Flow
### Step 1: Discover Repo Ground Truth
1. Inspect `git rev-parse --show-toplevel`, `AGENTS.md`, `GEMINI.md`, `.ops/`, `.codex/`, build/test manifests.
2. Note `$ANTIGRAVITY_PROJECT_ID` for `.ops/fractalpus.json` and `fractalpus bus`.
3. Ask the user for missing facts only: 1-2 sentence vision, active milestone, `safety_rails.forbidden_path_patterns`, and the **Interactive Parallelism Onboarding Step** choice (`unlimited` recommended default vs. custom `<N>` limits).
4. For **any brownfield repo** (existing code, stacks, or git history — whether or not it has `CLAUDE.md`, `.cursorrules`, `.windsurfrules`, `.cursor/rules`, `.clinerules`, `GEMINI.md`, or `.github/copilot-instructions.md`), recommend **`/exorcise`** (`python -B -m fractalpus.exorcist`) to work backward from the human's true UX vision and audit inherited AI limits, laundered hedges, or shrunk scope against their original dream. Note any discovered rule files strictly as helpful context, never as a gate.

### Step 2: Stamp the 5 Cartridge Files
Never silently delete existing `AGENTS.md` safety rules; migrate and verify coverage first.

1. **`<repo>/AGENTS.md` (`<= 4.5 KB`):** Compact Cross-Harness Org Kernel (Codex does not expand `@include`) pointing to `pcp/base.md`, `rules/AGENTS.md`, and `.ops/fractalpus.json` tiers (`models.l0,l1,l2,l3,l3_subagent,worker,subagent,peer_sniper`).
2. **`<repo>/.ops/fractalpus.json`:** Minimal overlay inheriting plugin `fractalpus.config.json` (project ID, `github.repo`, `github.peer_swarms`, `worktree_root`, `models`, `banned_models`, `topology` including `sniper_max_files: 20`, `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`, `planning`, `ghost_hands`, `shift_budgets`, `safety_rails`). Strict 4-tier: `L0 -> L1 -> L2 -> Mode A L3 -> Native /swarm` (`L4+` ceiling; ZERO native `invoke_subagent(research)` at L0/L1/L2, bus manifest fan-out only). Comms (Push-First v2): children push via `send_message` / `fractalpus bus send` (logical `@l0`, `@cos`, `@parent`, `#pr-ready` via `fractalpus bus directory`, durable `.ops/bus_inbox/` via `fractalpus bus inbox`, `hooks/stop_push_hook.py`); parents end turn with zero polling loops; singleton `fractalpus autopilot` (`supervisor-daemon`) monitors dead/stalled children (`120s` nudge -> `240s` parent alert).
3. **`.ops/MISSION.json`, `.ops/CURRENT.md`, `.ops/pcp/project.md`, `.gitignore`, `.ops/.gitignore`:**
   - `MISSION.json`: `status: "active"`, `scope_repo: "."`, `revision: 1`, `authorized_by: "human"`, `superseded_by: null`.
   - `CURRENT.md` (`<= 80` lines): Goal, Active Fronts, Recent Landings, Blockers, Next Decision.
   - `pcp/project.md` (`<= 1.5 KB`): Overlay for `/pcp` dynamic matrix (`pcp/levels/*.md` x `pcp/roles/*.md` discovered at runtime).
   - Repo `.gitignore`: Exclude `.ops/`, `.ops/*key*`, `.ops/.*key*`, `.ops/captures/`, `*.cul-capture.png`, `*.cul-capture.mp4`.
   - `.ops/.gitignore`: Ignore `shifts/`, `worktrees/`, and `captures/`.
4. **`.codex/` bridge:** Copy `templates/codex_run_hook.py` -> `.codex/run_hook.py` and `templates/codex_hooks.json` -> `.codex/hooks.json` (UTF-8 no BOM; no hardcoded usernames).
5. **Culture ledger (optional):** `.ops/GRAVEYARD.md`, `.ops/SCOREBOARD.md` (`/borax-party`).

### Step 3: Verify
Run `fractalpus status`, `fractalpus doctor --fix` (or `python <PLUGIN_ROOT>/hooks/session_start.py --self-test`), and `fractalpus capabilities --verify-live` for live tool readiness. Confirm zero leaked secrets/local paths, `.gitignore` covers Ghost Hands capture patterns, all 6 concurrency keys reflect the user's choice (`null` / `unlimited` by default), and open a feature-branch PR.
