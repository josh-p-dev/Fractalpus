---
name: fractalpus
description: >-
  Start a dedicated pinned Fractalpus [L0] project lead from any normal chat —
  runs an emergent repo-grounded interview via emergent_interview and
  ask_question, handles first-time setup if needed, recovers intent, and fans
  out parallel work.
---

# [fractalpus](slashCommand;fractalpus) — Start a Pinned `[L0]` Project Lead

Use [fractalpus](slashCommand;fractalpus) (or `[fractalpus](slashCommand;fractalpus) <goal>`) from any normal chat to bootstrap a dedicated, pinned `[L0]` Fractalpus project lead that owns the mission end-to-end and fans out parallel work.

## 0. Context Inspection, Emergent Interview & Durable Preferences

> **Zero Static Menus Rule:** Never present a hardcoded kickoff menu. Ground every question in live repository state, existing `.ops/` configuration, and the user's prompt.

1. Check saved preferences and parse any natural-language overrides:
   ```bash
   fractalpus skill-config get fractalpus --repo-root . --json
   fractalpus skill-config parse-nl fractalpus --prompt "<user text>" --repo-root . --json
   ```
2. Run the emergent adaptive interview via `fractalpus/skill_prefs/emergent_interview.py`:
   - Call `inspect_project_context` to detect live repo readiness (`.ops/fractalpus.json`, git history, brownfield vs. greenfield topology, active branches, and UI/desktop surfaces).
   - On first run (`onboarded == false`), when key kickoff choices are ambiguous, or when the user asks to reconfigure, call `generate_emergent_interview` with the inspected context to synthesize only the high-signal questions needed for this launch (for example: align-first vs. direct-goal kickoff, bootstrap chat archive behavior, and whether to run brownfield intent recovery first).
   - Call `render_ask_question_payload` and present the tailored choices via native `ask_question` (users can always pick `"Other"` to supply custom directives).
   - Call `build_parameterized_execution_spec` to lock the launch parameters into an executable spec.
3. Persist durable choices when applicable:
   ```bash
   fractalpus skill-config set fractalpus --scope repo --mark-onboarded --json-patch '<json>'
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## 1. Check Repo Readiness (Zero-Friction Bootstrap)

1. Check whether `.ops/fractalpus.json` exists in the current workspace.
2. **If missing (first-time setup in this repo):**
   - Walk the user through interactive setup (or invoke [init-org](slashCommand;init-org)) so they can pick an autonomy profile (`careful`, `balanced`, `high`, or `ultra-aggro`) and per-feature toggles:
     ```bash
     fractalpus init --interactive
     ```
   - Confirm `fractalpus doctor --repo .` passes before spawning `[L0]`.
3. **If already initialized:**
   - Run a quick `fractalpus doctor --repo .` check.
   - If minor drift is reported, repair it automatically with `fractalpus doctor --fix` without blocking the launch.

## 2. Capture the Human's Goal Cleanly

- **If the user provided a goal (`[fractalpus](slashCommand;fractalpus) <goal>`):**
  - Carry their exact words verbatim into the `[L0]` launch via `--goal "<exact user words>"` (or a brief file for rich multi-paragraph missions).
- **If the user ran bare [fractalpus](slashCommand;fractalpus) with no extra text:**
  - **Existing repository with code/history:** Instruct the spawned `[L0]` to run [recover-intent](slashCommand;recover-intent) plus parallel read-only scouts to map real repo state vs. gaps, then interview the user via [grill-me](slashCommand;grill-me) to lock the exact vision before writing code.
  - **Empty / greenfield repository:** Instruct the spawned `[L0]` to run [grill-me](slashCommand;grill-me) to capture vision, architecture, and definition of done before writing code.
- **Ghost Hands + Watchable Preview (Auto-Engaged by Default):**
  - Whenever the goal involves a desktop application, creative app (DAW, 3D, design, video), or live web UI / visual QA surface, [fractalpus](slashCommand;fractalpus) automatically engages [ghost-hands](slashCommand;ghost-hands) + **Watchable Preview** by default — no manual slash command required.
  - **Tier-A autonomous execution** runs across isolated HDESKs and browser tab groups with per-lane lease isolation so parallel agents never collide on windows or tabs.
  - **Tier-B human pause** automatically halts per-tab/action for explicit human confirmation on logins, MFA, CAPTCHAs, payments, or destructive mutations.

## 3. Spawn an Official Pinned `[L0]` Conversation

Launch the dedicated `[L0]` using the repo's configured `models.l0` and active `ANTIGRAVITY_PROJECT_ID`:

```bash
fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --goal "<user goal or bootstrap directive>"
```

For rich multi-paragraph missions, write a brief file and pass `--brief-file`:

```bash
fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --brief-file .ops/briefs/l0_mission.md
```

What `launch-one --level L0` handles automatically:
- Pins the new `[L0]` conversation (`annotations.pinned=true`).
- Uses the repository's configured `models.l0` and injects [goal](slashCommand;goal) mode on line 1.
- Defaults `--slot` to `l0` and `--title` from `--goal` (or `[L0] Fractalpus Project Lead` when no goal string is passed).
- Does **not** require a pre-existing GitHub `--epic` / `--issue` when bootstrapping a fresh mission.

## 4. Confirm, Hand Off, and Clean Up

1. Verify the new `[L0]` started cleanly (`RUN_STATE_RUNNING` or a `[HANDOFF_ACK]` message received back in this bootstrap chat).
2. Reply with a crisp, friendly handoff message containing a **direct clickable conversation link**:
   - `[Open Pinned L0](conversation://<new-cid>)`
3. Offer to archive this bootstrap chat cleanly once the user has switched into their new pinned `[L0]`.

## 1-Tap Contextual Handoffs
Offer only the next steps relevant to the user's launch state using native auto-invoke syntax:
- [guide](slashCommand;guide) — Open the interactive Fractalpus command & workflow navigator.
- [init-org](slashCommand;init-org) — Configure autonomy profiles, feature toggles, and `.ops/fractalpus.json` for this repo.
- [brainstorm](slashCommand;brainstorm) — Run a 5-lens Box A+Z divergent ideation swarm before locking a mission.
- [mega-plan](slashCommand;mega-plan) — Turn a clear mission into a frozen, disjoint GitHub Epic & Sub-Issue roadmap.
- [megaswarm](slashCommand;megaswarm) — Fan out parallel multi-agent execution immediately on a scoped goal.
- [recover-intent](slashCommand;recover-intent) — Mine repo-scoped prompt history to recover original goals and gaps.
- [status](slashCommand;status) — Inspect live repository, branch, PR, and `.ops/` operational state.
