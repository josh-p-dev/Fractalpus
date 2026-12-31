---
name: fractalpus
description: >-
  Start a dedicated pinned Fractalpus [L0] project lead from any normal chat —
  handles first-time setup if needed, recovers intent, aligns with you, and fans
  out parallel work.
---

# `[fractalpus](slashCommand;fractalpus)` — Start a Pinned `[L0]` Project Lead

Use `[fractalpus](slashCommand;fractalpus)` (or `[fractalpus](slashCommand;fractalpus) <goal>`) from any normal chat to bootstrap a dedicated, pinned `[L0]` Fractalpus project lead that owns the mission end-to-end and fans out parallel work.

## 0. First-Run Mini-Onboarding & Durable Preferences

1. Check saved preferences and parse any natural-language request:
   ```bash
   fractalpus skill-config get fractalpus --repo-root . --json
   fractalpus skill-config parse-nl fractalpus --prompt "<user text>" --repo-root . --json
   ```
2. On first run (`onboarded == false`), when key choices aren't specified, or when the user asks to reconfigure, run **1–2 crisp rounds** of Antigravity's native **`ask_question`** multiple-choice UI (write-ins supported via Antigravity's built-in `"Other"` option):
   - **Kickoff mode:** `(Recommended) Align first (recover intent & interview before editing)` | `Direct goal (start executing immediately on the given goal)`
   - **Bootstrap chat cleanup:** `(Recommended) Auto-archive this bootstrap chat after [L0] handoff` | `Keep this bootstrap chat open`
3. Persist choices durably:
   ```bash
   fractalpus skill-config set fractalpus --scope repo --mark-onboarded --json-patch '<json>'
   ```
   *(On repeat runs, apply saved defaults seamlessly and honor one-off natural-language overrides without nagging.)*

## 1. Check Repo Readiness (Zero-Friction Bootstrap)

1. Check whether `.ops/fractalpus.json` exists in the current workspace.
2. **If missing (first-time setup in this repo):**
   - Walk the user through interactive setup so they can pick an autonomy profile (`careful`, `balanced`, `high`, or `ultra-aggro`) and per-feature toggles:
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
- **If the user ran bare `[fractalpus](slashCommand;fractalpus)` with no extra text:**
  - **Existing repository with code/history:** Instruct the spawned `[L0]` to run `[recover-intent](slashCommand;recover-intent)` plus parallel read-only scouts to map real repo state vs. gaps, then interview the user via `[grill-me](slashCommand;grill-me)` to lock the exact vision before writing code.
  - **Empty / greenfield repository:** Instruct the spawned `[L0]` to run `[grill-me](slashCommand;grill-me)` to capture vision, architecture, and definition of done before writing code.
- **Ghost Hands + Watchable Preview (Auto-Engaged by Default):**
  - Whenever the goal involves a desktop application, creative app (DAW, 3D, design, video), or live web UI / visual QA surface, `[fractalpus](slashCommand;fractalpus)` automatically engages **Ghost Hands** + **Watchable Preview** by default — no manual slash command required.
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
- Uses the repository's configured `models.l0` and injects `[goal](slashCommand;goal)` mode on line 1.
- Defaults `--slot` to `l0` and `--title` from `--goal` (or `[L0] Fractalpus Project Lead` when no goal string is passed).
- Does **not** require a pre-existing GitHub `--epic` / `--issue` when bootstrapping a fresh mission.

## 4. Confirm, Hand Off, and Clean Up

1. Verify the new `[L0]` started cleanly (`RUN_STATE_RUNNING` or a `[HANDOFF_ACK]` message received back in this bootstrap chat).
2. Reply with a crisp, friendly handoff message containing a **direct clickable conversation link**:
   - `[Open Pinned L0](conversation://<new-cid>)`
3. Offer to archive this bootstrap chat cleanly once the user has switched into their new pinned `[L0]`.
