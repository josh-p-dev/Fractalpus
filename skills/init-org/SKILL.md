---
name: init-org
description: >-
  Bootstrap Fractalpus Layer-2 cartridge into any repo: lean AGENTS.md,
  .ops/MISSION.json, .ops/CURRENT.md, .ops/fractalpus.json, .codex/ bridge,
  interactive unlimited-default parallelism setup, and default-ON Ghost Hands privacy rails.
---

# `/init-org` — Zero-Touch Day-0 Awakening & Layer-2 Cartridge Bootstrap

Awaken any writable repository in `<3s` with spotless `git status`, full 4-System Yin-Yang cross-wiring, Rev-80 Helium-First Lean Gearing, and default-ON Ghost Hands privacy rails — without duplicating plugin prose (`pcp/base.md`, `rules/AGENTS.md` stay canonical).

## Zero-Touch Day-0 Awakening (`<3s`, Spotless `git status` — Rev 82 Autonomic Brain, Zero Babysitting)
Day-0 Awakening wires Fractalpus's **Autonomic Brain** defaults (`adaptive_routing.mode: "active"`, `gear_state.auto_transmission: true`, `autopilot.enabled: true`, Push-First Comms v2, self-triggering `$0` SmartScripts, and proactive brownfield detection) so the user never has to babysit or manually pilot Fractalpus:
```bash
fractalpus init --auto                                    # <3s stack-aware bootstrap via `fractalpus stack-profile`
python -B -m fractalpus.octopus_bootstrap.day0 --repo . --json
fractalpus playbook sync --json                           # generates/syncs `.ops/CAPABILITY_PLAYBOOK.md`
fractalpus config                                         # inspect/update unified config
fractalpus preset balanced
fractalpus models set --l0 gemini-4-neon-xhigh --l1 gemini-helium-high --l2 gemini-helium-medium --l3 gemini-helium-medium --l3-subagent gemini-helium-low --worker gemini-helium-low
```
**Flagship Defaults (`fractalpus.config.json`, Rev 80 Helium-First Lean `cruise`):** `L0=gemini-4-neon-xhigh` (`Gemini Neon (XHigh)` / `Orchestrator (Neon)`), `L1=gemini-helium-high`, `L2=gemini-helium-medium`, `L3=gemini-helium-medium`, `l3_subagent/worker/subagent=gemini-helium-low`, `#unlimited` parallelism (`null` across all tiers). **Banned:** `flash_lite, flash-lite, claude, anthropic, opus, sonnet, haiku, hydrogen`. `peer_sniper_enabled: false` (strictly opt-in with 1-pass cap).

What Day-0 Awakening (`awaken_repo_day0`) automatically executes in `<3s`:
1. **Clean `git status` BEFORE writing anything:** Calls `ensure_ops_git_excluded()` to append `.ops/` and capture patterns to `.git/info/exclude` so working trees stay 100% clean even in downstream repos where `.gitignore` is untouched.
2. **Polyglot Stack Profile & Contention Radar:** Runs `fractalpus stack-profile` (Python, Rust, TypeScript, Godot, Blood) + cognitive complexity profile + budget-bounded `fractalpus architect scan`.
3. **`$0` Stack-Native SmartScripts & C5 Arrival Tablet:** Idempotently seeds verified `$0` SmartScripts (`pulse`, `pre-pr-verify`, `py-test`, `py-lint`, `rust-check`, `rust-test`, `ts-typecheck`, `ts-test`, `godot-headless-check`) into `.ops/smartscripts/`, writes the bounded `<4KB` **C5 Arrival Tablet**, verifies Living MCP & native Blood S0 readiness, and enforces consent-gated federation defaults.
4. **Live Capability Playbook:** Runs `fractalpus playbook sync` to generate `.ops/CAPABILITY_PLAYBOOK.md` dynamically from live CLI commands and MCP tools (zero hardcoded snapshots, zero host-local paths).

## Proactive Brownfield Intake (`/recover-intent` + `/exorcise`)
Whenever dropped into a **brownfield repo** (existing code, git history, or prior agent prompt/rule history such as `CLAUDE.md`, `.cursorrules`, `.windsurfrules`, `.cursor/rules`, `.clinerules`, `GEMINI.md`, `.github/copilot-instructions.md`, or local prompt logs):
1. **Surface `/recover-intent`:** Recover the human's original intent via brownfield prompt archaeology, generate a **public/private-airlocked sanitized blueprint** (zero raw personal prompts or secrets), verify gaps against live code, and pipe approved work into `fractalpus gh-portal plan`.
2. **Surface `/exorcise` (`fractalpus exorcise`):** Separate real engineering invariants from AI-invented dogma, laundered hedges, or shrunk scope, compost cruft losslessly, and launch strictly disjoint rescue lanes (`fractalpus architect cones`).

## Rev-80 Helium-First Lean Gearing & Zero-Carbon Shipped Defaults
Model tiers are configured in one place (`.ops/fractalpus.json` overriding `fractalpus.config.json`). **Zero Carbon models** are shipped or recommended anywhere in default routing (`cruise` default):

| Tier | Default Model (`cruise`) | Dynamic Gear Range (`eco`..`overdrive`) | Role |
| :--- | :--- | :--- | :--- |
| **L0** | **`gemini-4-neon-xhigh`** | `gemini-4-neon-xhigh` (**0 Carbon**) | Executive strategy, ground truth, cross-shift coordination |
| **L1** | **`gemini-helium-high`** | `gemini-helium-medium`..`gemini-4-neon-high` | Domain coordinator (`chief_of_staff` ops + L2 dispatch) |
| **L2** | **`gemini-helium-medium`** | `gemini-helium-low`..`gemini-4-neon-low` (ceiling `gemini-4-neon-medium`) | Scoped feature coordinator (Mode A L3 dispatch) |
| **L3** | **`gemini-helium-medium`** | `gemini-helium-low`..`gemini-helium-medium` (ceiling `gemini-4-neon-low`) | Deepest coordinator spawning native `/swarm` workers |
| **L4 / Workers / Subagents** | **`gemini-helium-low`** | `gemini-helium-low`..`gemini-helium-medium` | Disjoint leaf authors, investigators, verifiers |

- **Banned Models (Universal):** `flash_lite, flash-lite, claude, anthropic, opus, sonnet, haiku, hydrogen`. `peer_sniper_enabled: false` (strictly opt-in with 1-pass cap).
- **`<400K` 4-Tier Shift Rotation:** `shift_budgets` triggers lossless rotation well below context degradation (`red_context_pct: 0.36` of `1.0M` = `360K < 400K`, `pcp_rotation_compactions: 1`) across `L0 -> L1 -> L2 -> Mode A L3 -> Native /swarm` (`fractalpus bus launch-one` + `retire --archive`).
- **Uncapped Embedded S2 & Active S1:** OpenRouter `deepseek/deepseek-v4.1-flash-1214:floor` (`provider.sort="price"`, **ZERO `max_tokens`**, **ZERO `effort="none"`**, **ZERO `$1`/`$25` USD caps**) + hosted `jev-1.16.0` (`https://api.typesafe.ai`, `adaptive_routing.mode: "active"`, `gear_state.auto_transmission: true`, never `shadow_mode=True`).

## Polyglot & Interactive `#unlimited` Parallelism Onboarding
Unbounded `#unlimited` effective parallelism — bounded *only* by strict AST disjointness (`fractalpus architect cones`) and real RAM/CPU/429 backpressure — is Fractalpus's core superpower. Arbitrary slot caps (`HARD_CAP_*`, `MAX_WORKERS`) starve fan-out for zero safety gain. During onboarding, **always ask** whether the user accepts **`unlimited` (`null`) across all 6 concurrency keys — EXTREMELY HIGHLY RECOMMENDED (default)** — or needs explicit numeric limits `<N>` for a strict hardware/API budget:

```bash
# Interactive onboarding (recommends unlimited concurrency + Ghost Hands + keys)
python -B -m fractalpus.polyglot_onboard --repo . --interactive
python -B scripts/quick_onboard.py --repo . --interactive

# Non-interactive explicit unlimited flags
python -B -m fractalpus.polyglot_onboard --repo . \
  --max-parallel-l1 unlimited \
  --max-parallel-l2-per-l1 unlimited \
  --max-parallel-l3-per-l2 unlimited \
  --max-subagents-per-l3 unlimited \
  --max-workers-per-l2 unlimited \
  --default-max-l2-per-l1 unlimited
```

| Config Key | Default | CLI Flag |
| :--- | :--- | :--- |
| `topology.max_parallel_l1` | `null` (`unlimited`) | `--max-parallel-l1` |
| `topology.max_parallel_l2_per_l1` | `null` (`unlimited`) | `--max-parallel-l2-per-l1` |
| `topology.max_parallel_l3_per_l2` | `null` (`unlimited`) | `--max-parallel-l3-per-l2` |
| `topology.max_subagents_per_l3` | `null` (`unlimited`) | `--max-subagents-per-l3` |
| `topology.max_workers_per_l2` | `null` (`unlimited`) | `--max-workers-per-l2` |
| `planning.default_max_l2_per_l1` | `null` (`unlimited`) | `--default-max-l2-per-l1` |

## Autonomic Default-ON Ghost Hands & Immutable Bucket-A Privacy Rails
Onboarding stamps `ghost_hands` enabled by default in `.ops/fractalpus.json` and enforces capture/secret exclusions in `.gitignore` and `.git/info/exclude`:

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

- **Tier A (`tier_a_autonomous: true`):** Autonomous, hyper-parallel isolated browser/desktop actuation for observation, verification, and non-destructive QA.
- **Tier B (`tier_b_require_human_confirm: true`):** Fail-closed human confirmation before payments, external posts/messages, destructive mutations, or login/MFA/CAPTCHA walls.
- **Hosted-Jev Honesty:** `jev-1.16.0` invokes Typesafe's hosted HTTPS API (`https://api.typesafe.ai`) with verifiable receipts; only local deterministic tiers (Blood S0/UIA/DXGI/DOM/SmartScripts) run at `$0` local.

## Opt-In Automatic Downstream Upgrades (`auto_upgrade`) — Ask During Onboarding
During `/init-org` onboarding for downstream repos (never self-hosting `josh-p-dev/Fractalpus`), explicitly ask:
> *"Enable automatic background Fractalpus upgrades on new releases? [Recommended: Yes]"*

`auto_upgrade.enabled` defaults to `false` (strictly opt-in). If the user opts in:
```bash
fractalpus auto-upgrade enable --interval-minutes 15
# Or globally across repos:
fractalpus auto-upgrade enable --global --interval-minutes 15
```
Major semver bumps (`v5.x -> v6.0`) remain blocked unless `--allow-major` is explicitly enabled.

## 4-System Yin-Yang Keys (`/setup-keys`) — `[HIGHLY RECOMMENDED]`
Configure OpenRouter (`deepseek/deepseek-v4.1-flash-1214:floor`) + hosted Jev (`jev-1.16.0`) echo-free in one cross-OS command (`getpass.getpass()`, zero shell `read -s` traps, zero-nag persistence in `~/.fractalpus/config.json`):

```bash
fractalpus keys set --both --prompt --whitelist-recommended --verify-live
fractalpus keys whitelist --recommended --routing-mode floor
fractalpus keys status   # boolean/source check only; never prints key bytes
```

## How Downstream Agents Compose the Full Living Organism
1. **4-System Yin-Yang Stack:** Blood S0 (`<5ms` `fractalpus-native`) + hosted `jev-1.16.0` S1 (3-outcome `act`/`escalate`/`hold` + `SS-09..SS-11` perturbation checks) + uncapped Embedded S2 (`deepseek/deepseek-v4.1-flash-1214:floor` via `fractalpus intel`, `fractalpus compose` Auto-Composer `smartscript.v2`, and `HyperSquadRunner`) + Frontier `L0–L4` Swarm (`fractalpus bus launch --manifest` / `wave_compile` / 1-hop `launch-sniper`).
2. **Ghost Hands (`MAX CUL v4`):** `fractalpus hands` / `fractalpus cul` (isolated desktop + parallel real-browser actuation; Tier-A autonomous, Tier-B human confirm).
3. **Board, Intake & Sharded Delivery:** `/recover-intent` -> `fractalpus gh-portal` -> `fractalpus architect cones` -> `fractalpus board` -> `fractalpus ship-sharded` (`@cos-1..@cos-N`).
4. **Quality & Media:** `fractalpus verify-falsify`, `fractalpus deliverable-qa verify` (`DeliverableQAReceiptV1`), `fractalpus humanizer investigate`, and `fractalpus podcast produce`.

## Manual Cartridge Checklist & Live Verification
Never silently delete existing `AGENTS.md` safety rules; migrate and verify coverage first.
1. **`<repo>/AGENTS.md` (`<= 4.5 KB`):** Cross-harness kernel pointing to `pcp/base.md`, `rules/AGENTS.md`, and `.ops/fractalpus.json`.
2. **`<repo>/.ops/fractalpus.json`:** Minimal overlay (`models`, `banned_models`, `topology` with `sniper_max_files: 20`, `l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`, `ghost_hands`, `shift_budgets`, `safety_rails`). Push-First Comms v2 (`send_message` / `fractalpus bus send`, zero polling loops, singleton `fractalpus autopilot`).
3. **`.ops/MISSION.json`, `.ops/CURRENT.md` (`<= 80` lines), `.ops/pcp/project.md` (`<= 1.5 KB`), `.ops/CAPABILITY_PLAYBOOK.md`, `.gitignore`, `.ops/.gitignore`.**
4. **`.codex/` bridge:** Copy `templates/codex_run_hook.py` -> `.codex/run_hook.py` and `templates/codex_hooks.json` -> `.codex/hooks.json` (UTF-8 no BOM; zero hardcoded usernames).
5. **Verify Live:** Run `fractalpus status`, `fractalpus doctor --fix`, `fractalpus capabilities --verify-live`, and `fractalpus playbook status --json`. Confirm zero leaked secrets/local paths, clean `git status`, `.gitignore`/`.git/info/exclude` capture protection, and open a feature-branch PR.
