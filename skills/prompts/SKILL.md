---
name: prompts
description: Save reusable @prompt templates and sticky shift reminders. (Fractalpus)
---

# [prompts](slashCommand;prompts) — Reusable `@prompt` Vault & Sticky Shift Reminders (`PCP`)

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

One unified hub for saving reusable `@prompt:<Name>` templates into the Prompt Vault and arming sticky post-compaction reminders that automatically survive context compactions and shift rollovers via `hooks/pcp_recovery_hook.py`.

> **Encoding:** All Prompt Vault files, anchors, and skill docs are stored as **BOM-less UTF-8 with `\n` (LF) line endings**.

## 0. Live Repo & Learned Prefs Inspection First

Before asking any questions, inspect live vault/anchor state and `.ops/skill_prefs.json`:

```bash
fractalpus skill-config get prompts --repo-root . --json
fractalpus prompt list
```

When invoked with no arguments, use `fractalpus/skill_prefs/emergent_interview.py` and `preference_learner` (`inspect_project_context` -> `generate_emergent_interview` -> `render_ask_question_payload`) to open an adaptive **`ask_question`** drawer with `(Recommended)` options grounded in live vault entries and active anchors:
- **Browse / Edit / Delete `@prompt:<Name>` templates** (including built-in presets `@prompt:AmbitionMaxx`, `@prompt:AntiMonkeyPaw`, `@prompt:StrictVerifier`).
- **Arm / Edit / Swap / Pause / Resume / Clear** the active sticky post-compaction reminder (displaying scope `conversation` vs. `repo-default`, status, and live `compactions_survived` count).

---

## 1. Save & Manage Reusable `@prompt:<Name>` Templates

Always prefer `--file` or `--stdin` for multi-line prompts (zero inline shell escaping hacks):

```bash
# Multi-line from file (recommended)
fractalpus prompt save "<Name>" --file "<temp.md>"

# Stream from stdin
fractalpus prompt save "<Name>" --stdin < "<temp.md>"

# Short single-line prompt
fractalpus prompt save "<Name>" --text "<verbatim text>"

# Preserve literal syntax without slash-link normalization
fractalpus prompt save "<Name>" --file "<temp.md>" --raw

# Bulk-import a local folder of prompts
fractalpus prompt import "<path/to/Prompts>"

# Inspect or remove templates
fractalpus prompt get "<Name>"
fractalpus prompt delete "<Name>"
```

Expected inline confirmation:
```text
Saved to @prompt:<Name> · ~N tok · Available immediately
```

### Antigravity-Native Prompt Craft Standards
1. **Auto-Invoke Slash Links:** Use `[<cmd>](slashCommand;<cmd>)` everywhere a saved prompt invokes a slash command (never dead backticked `` `/<cmd>` `` or bare `/<cmd>`).
2. **Modular Composition:** Reference `@prompt:<Name>` instead of duplicating boilerplate.
3. **Dense, Sharp, Executable:** Crisp triggers, Box A+Z ambition, and objective live-verification bars (exact command receipts and exit codes).

---

## 2. Arm Sticky Post-Compaction Reminders (`PCP`)

Arm inline text or a Prompt Vault anchor so it survives context compaction and shift rollover automatically with zero manual hook-juggling:

- **Inline reminder:** Keep changes strictly scoped to the target fix and verify live with command receipts before replying.
- **Vault anchor:** Reference `@prompt:<Name>` plus an optional short mission anchor (e.g., `@prompt:AmbitionMaxx Keep pushing until verified live`).
- **CLI inspection & pinning (for scripts / advanced users):**
  ```bash
  python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" inspect --cwd "<repo>" --conversation-id "<CID>"
  python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" pin "<note>" --cwd "<repo>" --conversation-id "<CID>" --artifact-dir "<DIR>"
  python -X utf8 "<PLUGIN_ROOT>/scripts/pcp_engine.py" audit-sandbag --cwd "<repo>"
  ```

## 3. Dry-Run & Consent Gate

Confirm before deleting an existing user-saved `@prompt:<Name>` entry, overwriting a repo-default sticky anchor, or bulk-importing a folder that replaces existing prompt names.

## 4. Fractalpus Org & SmartScripts Interop

Armed reminders compose automatically with the compiled DRY PCP matrix (`pcp/base.md` × `pcp/levels/*.md` × `pcp/roles/*.md` + `.ops/pcp/project.md`), keeping the 4-system org (Blood S0, hosted `jev-1.16.0` S1, OpenRouter `:floor` S2, Agentic S2), SmartScripts, and live verification bars pinned across compactions.

## 1-Tap Handoffs

- [ambitionmaxx](slashCommand;ambitionmaxx) — Pair `@prompt:AmbitionMaxx` with an unconstrained frontier-ambition wave.
- [anti-monkey-paw](slashCommand;anti-monkey-paw) — Pair `@prompt:AntiMonkeyPaw` with an adversarial reward-hacking audit.
- [megaswarm](slashCommand;megaswarm) — Dispatch parallel workers carrying your armed sticky reminders.
- [setup](slashCommand;setup) — Tune model presets, gear limits, and repo configuration.
- [guide](slashCommand;guide) — Explore other Fractalpus workflows.
