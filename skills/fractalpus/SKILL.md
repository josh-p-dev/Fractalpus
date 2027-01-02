---
name: fractalpus
description: Start a pinned project lead to plan, run parallel teams, and build. (Fractalpus)
---

# fractalpus — Start a Pinned `[L0]` Project Lead

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Use `fractalpus` from any chat to launch a dedicated, pinned `[L0]` project lead that owns your mission end-to-end and fans out parallel work. Behavior follows `docs/guide/EMERGENT-ONBOARDING.md`: inspect first, stay grounded in actual workspace state, keep changes explicit and reversible, and never force a scripted flow.

**Works out of the box at `$0`:** No API keys or paid add-ons are required to start. Optional hosted vision or extra model routing can be configured later via `setup` if desired.

## Read-Only Inspection & Intent Grounding

1. Inspect live workspace state read-only first: `.ops/fractalpus.json` (if present), git status and recent history, primary stack, any explicit goal passed by the user, and `.ops/skill_prefs.json` (if present).
2. Infer the user's intent from what they actually asked and what the repository contains. Do not run a questionnaire or present a fixed profile menu.
3. Ask **at most one** meaningful question only when genuine ambiguity changes what would be initialized or launched. Otherwise prefer reversible defaults derived from repo context and state them clearly.

## Explicit Consent Gate (Before Any Mutation or Launch)

Agents run in non-TTY shells — **never** run `--interactive` commands.

Before modifying repository config or spawning a pinned `[L0]`, state:
- **Exact commands** that will run (`fractalpus init ...` if `.ops/fractalpus.json` is missing, `fractalpus doctor --repo .`, and `fractalpus bus launch-one ...`)
- **Scope and affected files** (for example `.ops/fractalpus.json`, `.git/info/exclude`, minimal `AGENTS.md`, or `.ops/briefs/l0_mission.md`)
- **Consequences** (whether a new pinned conversation is created, whether repo config is written, and whether this chat stays open)

Wait for explicit scoped approval before running mutating or launch commands.

## Technical Reference: Setup & `[L0]` Launch

- **If `.ops/fractalpus.json` is missing:**
  ```bash
  fractalpus init --autonomy <profile> --yes --auto
  ```
  Append any explicitly requested toggle flags (such as `--ghost-hands`, `--no-ghost-hands`, `--autopilot`, or `--airgap`), then verify with:
  ```bash
  fractalpus doctor --repo .
  ```
- **If already initialized:** Verify without blocking the launch:
  ```bash
  fractalpus doctor --repo .
  ```
  (Run `fractalpus doctor --fix` if minor drift is reported.)
- **Spawn the Pinned `[L0]` Project Lead:**
  ```bash
  fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --goal "<exact user goal or bootstrap directive>"
  ```
  For multi-paragraph missions, write `.ops/briefs/l0_mission.md` and pass `--brief-file`:
  ```bash
  fractalpus bus launch-one --level L0 --role coordinator --allow-l0-model --brief-file .ops/briefs/l0_mission.md
  ```
- **When invoked without a goal:**
  - *Existing repository:* direct `[L0]` to inspect real repo state against gaps before writing code.
  - *Empty / greenfield repository:* direct `[L0]` to lock vision, architecture, and definition of done first.
- **Ghost Hands:** When a mission touches a web UI, desktop app, or creative tool, Ghost Hands runs in isolated desktops or tab groups and pauses automatically for logins, MFA, CAPTCHAs, payments, or destructive actions.
- **4-System Org Interop:** `launch-one --level L0` pins the conversation, applies configured `models.l0`, enables SmartScripts and goal execution on line 1, and does not require a pre-existing GitHub epic or issue.

## Confirm Launch

1. Confirm the new `[L0]` started (`RUN_STATE_RUNNING` or a `[HANDOFF_ACK]` message).
2. Share the direct link: `[Open Pinned L0](conversation://<new-cid>)`.
3. Mention that this bootstrap chat can be archived once the user switches into `[L0]`.
