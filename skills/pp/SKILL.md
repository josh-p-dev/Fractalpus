---
name: pp
description: Prepare & save reusable prompts to the Prompt Vault (@prompt:<Name>) with optional natural-language refinement, folder import, and an interactive bare /pp browser/editor.
---

# `[pp](slashCommand;pp)` — Prepare & Save Reusable Prompt (`@prompt:<Name>`)

Save verbatim prompts, refined intents, or entire local prompt folders into the **Prompt Vault** so they are immediately available across conversations, [pcp](slashCommand;pcp) post-compaction anchors, and agent workflows via `@prompt:<Name>`.

> **Encoding:** All Prompt Vault markdown/text files and skill documents are stored as **BOM-less UTF-8 with `\n` (LF) line endings** (no `\r\n`, no UTF-8 BOM).

## 1. Quick Save: `[pp](slashCommand;pp) <Name> <verbatim text or intent>`
Serialize a prompt immediately to `@prompt:<Name>` via `fractalpus prompt save`:

```bash
fractalpus prompt save "<Name>" "<verbatim text>"
```

**Expected inline confirmation:**
```text
Saved to @prompt:<Name> · ~N tok · Available immediately
```

### Two Input Modes
1. **Verbatim text:** When the user supplies exact wording (or pastes a prompt block), save it **verbatim** without rewriting or summarizing.
2. **Intent (optional natural-language refinement):** When the user describes an *intent* rather than final wording (e.g., `[pp](slashCommand;pp) StrictVerifier make sure every claim has a command receipt`), refine it into a crisp, reusable instruction block, confirm the refined wording, and save it to `@prompt:<Name>` via `fractalpus prompt save`.

## 2. Folder Import: `fractalpus prompt import <folder>`
Bulk-import a local directory of reusable prompts (for example, a user's `Prompts/` folder) into the Prompt Vault:

```bash
fractalpus prompt import "<path/to/Prompts>"
```

Each imported prompt is normalized to BOM-less UTF-8 with `\n` (LF) line endings and exposed immediately as `@prompt:<Name>`.

## 3. Interactive Drawer: Bare `[pp](slashCommand;pp)` (No Arguments)
Invoking [pp](slashCommand;pp) with no arguments launches the emergent Prompt Vault browser using `fractalpus/skill_prefs/emergent_interview.py` and native `ask_question` prompts to:
- **Browse** saved `@prompt:<Name>` entries and built-in presets:
  - `@prompt:AmbitionMaxx`
  - `@prompt:AntiMonkeyPaw`
  - `@prompt:StrictVerifier`
- **Inspect** full prompt text, token estimate (`~N tok`), and source (user-saved vs. built-in preset).
- **Edit** an existing `@prompt:<Name>` entry and re-save immediately.
- **Delete** obsolete user-saved entries.

## 4. Usage Examples

```text
# Save a verbatim prompt immediately
[pp](slashCommand;pp) StrictVerifier Require command receipts and exact line numbers for every verification claim.
# -> Saved to @prompt:StrictVerifier · ~14 tok · Available immediately

# Save from a natural-language intent (refine, then save)
[pp](slashCommand;pp) AntiMonkeyPaw I want a prompt that stops agents from gaming tests or hiding failures behind mocks.

# Import a folder of reusable prompts
fractalpus prompt import "./Prompts"

# Open the interactive Prompt Vault browser/editor
[pp](slashCommand;pp)

# Reuse a saved prompt directly in a post-compaction anchor
[pcp](slashCommand;pcp) @prompt:AmbitionMaxx Keep pushing until verified live
```

## 5. Prompt Vault CLI Reference
```bash
fractalpus prompt save "<Name>" "<text>"
fractalpus prompt import "<folder>"
fractalpus prompt list
fractalpus prompt get "<Name>"
fractalpus prompt delete "<Name>"
```
