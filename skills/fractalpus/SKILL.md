---
name: fractalpus
description: Start a pinned project lead to plan, run parallel teams, and build. (Fractalpus)
---

# [fractalpus](slashCommand;fractalpus) — Start a Pinned `[L0]` Project Lead

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Use [fractalpus](slashCommand;fractalpus) (or `[fractalpus](slashCommand;fractalpus) <goal>`) from any normal chat to launch a dedicated, pinned `[L0]` project lead that owns your mission end-to-end and fans out parallel work.

**Works out of the box at `$0`:** No API keys or paid add-ons are required to start. If you ever want optional hosted vision or extra model routing later, you can run [setup](slashCommand;setup) anytime.

## 1. Live Repo & Learned Preferences Inspection First

Before running anything or asking questions, inspect live workspace context and learned user preferences:
- Read `.ops/fractalpus.json` (if present), git status/history, primary stack, and whether the user already provided a `<goal>`.
- Load durable preferences from `.ops/skill_prefs.json` via `fractalpus.skill_prefs.preference_learner` and `fractalpus.skill_prefs.emergent_interview` (`inspect_project_context` -> `generate_emergent_interview` -> `render_ask_question_payload` -> `build_parameterized_execution_spec`).

## 2. Adaptive `ask_question` Interview

Ask **one** crisp, repo-grounded `ask_question` interview (skip any question already answered in the prompt, and mark `(Recommended)` defaults derived from live repo signals + `.ops/skill_prefs.json`):

1. **Mission & Starting Style:** Confirm the user's goal (or, if they ran bare [fractalpus](slashCommand;fractalpus), offer to plan and recover existing repo intent with [plan](slashCommand;plan) *(Recommended)* or jump straight into a new feature).
2. **Autonomy Profile (if `.ops/fractalpus.json` is missing):** Offer `balanced` *(Recommended — unlimited parallelism, Ghost Hands on, safe defaults)*, `careful` *(conservative 2-slot parallelism)*, `high` *(adds background autopilot)*, or `ultra-aggro` *(full overdrive)*.
3. **Launch Preferences:** Confirm any repo-relevant extras (for example, enabling [ghost-hands](slashCommand;ghost-hands) for web/desktop UI work, or archiving this bootstrap chat once `[L0]` is running).

## 3. Explicit Dry-Run & Consent Gate (Before Setup or Launch)

Before mutating repo config or spawning a pinned `[L0]` session, summarize the exact initialization flags and launch command and confirm with the user:
- Preview `fractalpus init --autonomy <profile> --yes --auto` (only if `.ops/fractalpus.json` is missing) and the `fractalpus bus launch-one` command.
- **Agents run in non-TTY shells** — never run `--interactive` commands.

## 4. Non-Interactive Repo Setup & `[L0]` Launch

- **If `.ops/fractalpus.json` is missing:**
  ```bash
  fractalpus init --autonomy <profile> --yes --auto
  ```
  Add any chosen toggle flags (`--ghost-hands` / `--no-ghost-hands`, `--autopilot`, or `--airgap`), then verify with `fractalpus doctor --repo .`.
- **If already initialized:** Run `fractalpus doctor --repo .` (and `fractalpus doctor --fix` if minor drift is reported) without blocking the launch.
- **Spawn the Pinned `[L0]` Project Lead:**
  ```bash
  fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --goal "<exact user goal or bootstrap directive>"
  ```
  For rich multi-paragraph missions, write `.ops/briefs/l0_mission.md` and pass `--brief-file`:
  ```bash
  fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --brief-file .ops/briefs/l0_mission.md
  ```
- **Bare [fractalpus](slashCommand;fractalpus) with no goal text:**
  - *Existing repository with code/history:* Direct `[L0]` to run [plan](slashCommand;plan) to map real repo state vs. gaps before writing code.
  - *Empty / greenfield repository:* Direct `[L0]` to run [plan](slashCommand;plan) to lock vision, architecture, and definition of done first.
- **Ghost Hands (Auto-Engaged for UI/Desktop Work):** Whenever the mission touches a web UI, desktop app, or creative tool, [ghost-hands](slashCommand;ghost-hands) runs safely in isolated desktops/tab groups and automatically pauses for logins, MFA, CAPTCHAs, payments, or destructive actions.
- **4-System Org Interop:** `launch-one --level L0` pins the conversation, applies the repo's configured `models.l0`, enables SmartScripts & goal execution on line 1, and does not require a pre-existing GitHub epic or issue.

## 5. Confirm & Hand Off

1. Verify the new `[L0]` started cleanly (`RUN_STATE_RUNNING` or a `[HANDOFF_ACK]` message).
2. Reply with a short, friendly handoff and a clickable link:
   - `[Open Pinned L0](conversation://<new-cid>)`
3. Offer to archive this bootstrap chat once the user switches into their pinned `[L0]`.

## 1-Tap Contextual Handoffs
- [guide](slashCommand;guide) — Inspect your repo and recommend the best next workflow.
- [setup](slashCommand;setup) — Configure autonomy profiles, API keys, and `.ops/fractalpus.json`.
- [plan](slashCommand;plan) — Recover intent, brainstorm, and build a disjoint Epic & Sub-Issue roadmap.
- [megaswarm](slashCommand;megaswarm) — Fan out unbounded parallel worktrees on a scoped goal.
- [prompts](slashCommand;prompts) — Compose reusable SmartScripts and `@prompt:` presets.
- [swarm-status](slashCommand;swarm-status) — Inspect live repository, branch, PR, and `.ops/` state.
