---
name: fractalpus
description: >-
  Start a dedicated pinned Fractalpus [L0] project lead from any normal chat —
  runs a quick repo-grounded 3-question interview, handles non-interactive
  first-time setup if needed, and spawns your [L0] lead.
---

# [fractalpus](slashCommand;fractalpus) — Start a Pinned `[L0]` Project Lead

Use [fractalpus](slashCommand;fractalpus) (or `[fractalpus](slashCommand;fractalpus) <goal>`) from any normal chat to launch a dedicated, pinned `[L0]` project lead that owns your mission end-to-end and fans out parallel work.

**Works out of the box at `$0`:** No API keys or paid add-ons are required to start. If you ever want optional hosted vision or extra model routing later, you can run [setup-keys](slashCommand;setup-keys) anytime.

## 1. Quick Repo Check & 3-Question Interview

Before running anything, take a fast look at the current workspace (whether `.ops/fractalpus.json` exists, git history, primary stack, and whether the user already provided a `<goal>`).

Ask **one** crisp, repo-grounded 3-question `ask_question` interview (skip any question the user already answered in their prompt, and never show a generic static menu):

1. **Mission & Starting Style:** Confirm the user's goal (or, if they ran bare [fractalpus](slashCommand;fractalpus), whether to start by recovering existing repo intent with [recover-intent](slashCommand;recover-intent) + [grill-me](slashCommand;grill-me), or jump straight into a new feature).
2. **Autonomy Profile (if `.ops/fractalpus.json` is missing):** Offer `balanced` *(recommended — unlimited parallelism, Ghost Hands on, safe defaults)*, `careful` *(conservative 2-slot parallelism)*, `high` *(adds background autopilot)*, or `ultra-aggro` *(full overdrive)*.
3. **Launch Preferences:** Confirm any repo-relevant extras (for example, enabling [ghost-hands](slashCommand;ghost-hands) for web/desktop UI work, or archiving this bootstrap chat once `[L0]` is running).

> *Agent execution:* Ground and render this interview with `fractalpus.skill_prefs.emergent_interview` (`inspect_project_context` -> `generate_emergent_interview` -> `render_ask_question_payload` -> `build_parameterized_execution_spec` via `ask_question`).

## 2. Non-Interactive Repo Setup (If Needed)

Agents run in non-TTY shells — **never** run `--interactive` commands.

- **If `.ops/fractalpus.json` is missing:** Initialize immediately using the user's chosen profile and flags:
  ```bash
  fractalpus init --autonomy <profile> --yes --auto
  ```
  Add any chosen toggle flags (such as `--ghost-hands` / `--no-ghost-hands`, `--autopilot`, or `--airgap`), then verify with `fractalpus doctor --repo .`.
- **If already initialized:** Run `fractalpus doctor --repo .` (and `fractalpus doctor --fix` if minor drift is reported) without blocking the launch.

## 3. Spawn the Pinned `[L0]` Project Lead

Carry the user's exact goal into a dedicated pinned `[L0]` conversation:

```bash
fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --goal "<exact user goal or bootstrap directive>"
```

For rich multi-paragraph missions, write `.ops/briefs/l0_mission.md` and pass `--brief-file`:

```bash
fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --brief-file .ops/briefs/l0_mission.md
```

- **Bare [fractalpus](slashCommand;fractalpus) with no goal text:**
  - *Existing repository with code/history:* Direct `[L0]` to run [recover-intent](slashCommand;recover-intent) to map real repo state vs. gaps, then interview the user via [grill-me](slashCommand;grill-me) before writing code.
  - *Empty / greenfield repository:* Direct `[L0]` to run [grill-me](slashCommand;grill-me) to lock vision, architecture, and definition of done first.
- **Ghost Hands (Auto-Engaged for UI/Desktop Work):** Whenever the mission touches a web UI, desktop app, or creative tool, [ghost-hands](slashCommand;ghost-hands) runs safely in isolated desktops/tab groups and automatically pauses for logins, MFA, CAPTCHAs, payments, or destructive actions.
- **Handled Automatically:** `launch-one --level L0` pins the conversation, applies the repo's configured `models.l0`, injects [goal](slashCommand;goal) mode on line 1, and does not require a pre-existing GitHub epic or issue.

## 4. Confirm & Hand Off

1. Verify the new `[L0]` started cleanly (`RUN_STATE_RUNNING` or a `[HANDOFF_ACK]` message).
2. Reply with a short, friendly handoff and a clickable link:
   - `[Open Pinned L0](conversation://<new-cid>)`
3. Offer to archive this bootstrap chat once the user switches into their pinned `[L0]`.

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the user's launch state:
- [guide](slashCommand;guide) — Open the interactive Fractalpus command & workflow navigator.
- [init-org](slashCommand;init-org) — Configure autonomy profiles, feature toggles, and `.ops/fractalpus.json` for this repo.
- [setup-keys](slashCommand;setup-keys) — Optional: configure API keys for hosted vision or extra model routing.
- [brainstorm](slashCommand;brainstorm) — Run a 5-lens divergent ideation swarm before locking a mission.
- [mega-plan](slashCommand;mega-plan) — Turn a clear mission into a disjoint GitHub Epic & Sub-Issue roadmap.
- [megaswarm](slashCommand;megaswarm) — Fan out parallel multi-agent execution immediately on a scoped goal.
- [recover-intent](slashCommand;recover-intent) — Mine repo-scoped prompt history to recover original goals and gaps.
- [status](slashCommand;status) — Inspect live repository, branch, PR, and `.ops/` operational state.
