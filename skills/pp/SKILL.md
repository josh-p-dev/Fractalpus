---
name: pp
description: Prepare & save reusable prompts to the Prompt Vault (@prompt:<Name>) with. Antigravity-native auto-invoke links, optional natural-language refinement, folder import, and an interactive bare /pp browser/editor. (Fractalpus)
disable-slash-command: true
---

# `pp` — Prepare & Save Reusable Prompt (`@prompt:<Name>`)

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

> **Hidden legacy skill:** Use [prompts](slashCommand;prompts) instead. Kept for hook and agent references.

Save verbatim prompts, refined intents, or entire local prompt folders into the **Prompt Vault** so they are immediately available across conversations, [prompts](slashCommand;prompts) post-compaction anchors, and agent workflows via `@prompt:<Name>`.

> **Encoding:** All Prompt Vault markdown/text files and skill documents are stored as **BOM-less UTF-8 with `\n` (LF) line endings** (no `\r\n`, no UTF-8 BOM).

## 1. Quick Save: `[pp](slashCommand;pp) <Name> <verbatim text or intent>`
Serialize a prompt immediately to `@prompt:<Name>` via `fractalpus prompt save`. **Always prefer file or stdin idioms for multi-line prompts** — never write inline `python -c` PowerShell escaping hacks.

```bash
# Preferred for multi-line prompts (no shell quoting pain)
fractalpus prompt save "<Name>" --file "<temp.md>"

# Stream from stdin (also accepts --file -)
fractalpus prompt save "<Name>" --stdin < "<temp.md>"
fractalpus prompt save "<Name>" --file - < "<temp.md>"

# Short single-line prompts
fractalpus prompt save "<Name>" --text "<verbatim text>"
fractalpus prompt save "<Name>" "<verbatim text>"

# Opt out of automatic slash-command link normalization when saving raw/literal text
fractalpus prompt save "<Name>" --file "<temp.md>" --raw
```

**Expected inline confirmation:**
```text
Saved to @prompt:<Name> · ~N tok · Available immediately
```

### Two Input Modes
1. **Verbatim text:** When the user supplies exact wording (or pastes a prompt block), save it **verbatim** (use `--raw` only when literal syntax must stay untouched).
2. **Intent (optional natural-language refinement):** When the user describes an *intent* rather than final wording (e.g., `[pp](slashCommand;pp) StrictVerifier make sure every claim has a command receipt`), refine it into a crisp, reusable instruction block adhering to the **Antigravity-Native Prompt Craft Standards** below, confirm the refined wording, and save it to `@prompt:<Name>` via `fractalpus prompt save`.

## 2. Antigravity-Native Prompt Craft Standards

Every prompt authored or refined via [pp](slashCommand;pp) **MUST** follow these rules:

1. **Auto-Invoke Slash Links (Mandatory):** Everywhere a saved prompt intends to invoke a slash command, write an Antigravity auto-invoke link in the exact form `[<cmd>](slashCommand;<cmd>)` (never prefix the target with a leading slash).
   - **Forbidden:** Dead backticked `` `/<cmd>` `` or bare `/<cmd>` in saved prompts — they render as inert text and fail to auto-invoke.
   - **Escape Hatch:** Pass `--raw` to `fractalpus prompt save` only when saving documentation or literal examples that must not be normalized.
2. **Modular Composition via `@prompt:<Name>`:** Compose complex prompts by referencing reusable vault entries (`@prompt:<Name>`) instead of duplicating boilerplate across prompts.
3. **Dense, Sharp, Executable (Zero Corporate Filler):** Ban bloated stage-by-stage filler, vague pep talks, and redundant process narration. Require:
   - **Crisp triggers** (exact condition that activates each instruction or tool).
   - **Box A+Z ambition** (complete end-to-end outcome, no artificial half-measures or premature stops).
   - **Objective live-verification bars** (exact command receipts, exit codes, and end-to-end checks required to claim done).

## 3. Folder Import: `fractalpus prompt import <folder>`
Bulk-import a local directory of reusable prompts (for example, a user's `Prompts/` folder) into the Prompt Vault:

```bash
fractalpus prompt import "<path/to/Prompts>"
```

Each imported prompt is normalized to BOM-less UTF-8 with `\n` (LF) line endings and exposed immediately as `@prompt:<Name>`.

## 4. Interactive Drawer: Bare `[pp](slashCommand;pp)` (No Arguments)
Invoking [pp](slashCommand;pp) with no arguments launches the emergent Prompt Vault browser using `fractalpus/skill_prefs/emergent_interview.py` and native `ask_question` prompts to:
- **Browse** saved `@prompt:<Name>` entries and built-in presets:
  - `@prompt:AmbitionMaxx`
  - `@prompt:AntiMonkeyPaw`
  - `@prompt:StrictVerifier`
- **Inspect** full prompt text, token estimate (`~N tok`), and source (user-saved vs. built-in preset).
- **Edit** an existing `@prompt:<Name>` entry and re-save immediately.
- **Delete** obsolete user-saved entries.

## 5. Usage Examples

```text
# Save a multi-line prompt cleanly from a file (recommended)
fractalpus prompt save StrictVerifier --file strict_verifier.md
# -> Saved to @prompt:StrictVerifier · ~42 tok · Available immediately

# Save via stdin without creating a temp file
fractalpus prompt save AntiMonkeyPaw --stdin <<'EOF'
Never game tests or hide failures behind mocks. Verify live with exact command receipts.
EOF

# Save a short single-line prompt directly
fractalpus prompt save QuickCheck --text "Run targeted pytest and quote exit code."

# Save literally without auto-invoke link normalization
fractalpus prompt save LiteralExample --file example.md --raw

# Import a folder of reusable prompts
fractalpus prompt import "./Prompts"

# Open the interactive Prompt Vault browser/editor
[pp](slashCommand;pp)

# Reuse a saved prompt directly in a post-compaction anchor
[pcp](slashCommand;pcp) @prompt:AmbitionMaxx Keep pushing until verified live
```

## 6. Prompt Vault CLI Reference
```bash
fractalpus prompt save "<Name>" --file "<temp.md>" [--raw]
fractalpus prompt save "<Name>" --stdin [--raw]
fractalpus prompt save "<Name>" --file - [--raw]
fractalpus prompt save "<Name>" --text "<text>" [--raw]
fractalpus prompt save "<Name>" "<text>" [--raw]
fractalpus prompt import "<folder>"
fractalpus prompt list
fractalpus prompt get "<Name>"
fractalpus prompt delete "<Name>"
```
