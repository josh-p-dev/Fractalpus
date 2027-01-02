---
name: guide
description: Inspect your repo and recommend the best next workflow. (Fractalpus)
---

# guide — Repo-Aware Workflow Discovery

## Delegate-By-Level (Fractalpus-Native)
- **When invoked at `L0`:** Ask any needed user questions first, then delegate multi-step execution, healing, auditing, or editing to `@cos-*` / `L1` (`fractalpus bus launch-one --level L1 --role <role>`) or invoke **ONE** `$0` SmartScript (`fractalpus smartscripts run <name>`). Never run manual doctor, branch, scan, or source-edit commands directly at `L0`.

Discover what this repository actually contains, what Fractalpus capabilities are available in this environment, and give concise, evidence-grounded guidance on relevant next steps. Behavior follows `docs/guide/EMERGENT-ONBOARDING.md`.

Fractalpus builds itself continuously with real tests and safety checks, and can work on any project you point it at. Local orchestration and discovery run offline at `$0` with zero API keys required.

## Install Check & Harness Awareness

1. Check install state first:
   ```bash
   fractalpus --version
   ```
2. If not installed yet, install exclusively from **GitHub Releases** (`https://github.com/josh-p-dev/Fractalpus/releases/latest`) for the user's OS (Windows, macOS, or Linux). Do not direct users to clone the source repository or install from bare PyPI.
3. Adapt cleanly to the active coding harness (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI). Outside Antigravity, present plain workflow names and CLI commands — never emit harness-internal link syntax.

## Read-Only Discovery

Run the live surface catalog against the repository root:

```bash
python -m fractalpus.capability_discovery --surface-catalog --repo-root .
```

Inspect the returned JSON for:
- **Repo stack & signals** (languages, frameworks, CI/test tooling, git state)
- **`.ops/` usage ledger & `.ops/skill_prefs.json`** (what has already been used vs. untouched, plus saved defaults)
- **Bundled skills, SmartScripts, and `@prompt:` presets** discovered dynamically from the live installation

Never hardcode or fall back to a static list of skills or scripts.

## Guidance Rules

- **Strictly read-only by default:** Never run mutating workflows or modify files unless the user explicitly asks to act.
- **Distinguish observations from interpretations:** State what the catalog and repo actually show separately from why a workflow might be useful.
- **Rank by real fit:** Surface only the few capabilities that genuinely match the observed repo state and current goal — avoid broad dumps or generic lists.
- **Be concise and specific:** For each surfaced option, state (1) the repo evidence it matches, (2) the exact runnable command or invocation appropriate for the user's harness, and (3) what it produces or verifies.
- **At most one question:** Ask at most one meaningful question only when genuine ambiguity blocks giving a concrete recommendation.

## Saving Discovery Preferences (Only When Requested)

```bash
fractalpus skill-config set guide --scope repo --set key=value
```
