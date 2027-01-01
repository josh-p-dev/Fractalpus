---
name: claude-sniper
description: Opt-in headless `claude -p` cross-family PR reviewer and optional parallel worktree challenger powered by your local Claude Code CLI. (Fractalpus)
---

# `[claude-sniper](slashCommand;claude-sniper)` — Headless `claude -p` Cross-Family PR Reviewer

## WHAT / HOW / WHY

- **WHAT:** Headless `claude -p` cross-family PR reviewer & optional parallel worktree challenger powered by your local Claude Code CLI.
- **HOW:** Uses your existing local Claude Code login, defaults to fail-closed read-only mode (`--permission-mode plan --disallowedTools Edit,Write,NotebookEdit --permission-prompts none`), uses `--no-session-persistence`, 1-pass-per-PR cap, `banned_models` isolation, and skips gracefully offline (zero API calls when disabled).
- **WHY:** Independent cross-family second opinion catches single-model blind spots & `TDD_THEATER`, feeds `[P0]`/`[P1]`/`[P2]` Auto-Scars into repo immunity, and unlocks optional parallel disjoint worktree builders (`fractalpus claude-pool`).

## Quick Start (Consent-Gated, Zero Silent Enablement)

Fractalpus auto-detects your local `claude` CLI across OS paths (`CLAUDE_CLI_PATH`, `PATH`, `~/.local/bin/claude(.exe)`, `%APPDATA%/npm/claude.cmd`, `~/.claude/local/claude`, `/opt/homebrew/bin/claude`, `/usr/local/bin/claude`) and surfaces a `(Recommended)` opt-in hint — it **never** enables `claude -p` silently or makes API calls when disabled.

```bash
# Explain WHAT / HOW / WHY and check detected local binary
fractalpus peer-review explain
fractalpus peer-review explain --json

# Check detection, enabled/disabled state, consent status, and next step
fractalpus peer-review status
fractalpus peer-review status --json

# Explicitly opt in (records consent in .ops/fractalpus.json)
fractalpus peer-review enable claude-code
# or during repo init:
fractalpus init --enable-claude-sniper

# Run a 1-pass cross-family PR review
fractalpus peer-review run --provider claude-code --scope pr

# Disable anytime
fractalpus peer-review disable claude-code
```

## Optional Parallel Worktree Builders

When you need independent competing implementations or multi-slice fixes across disjoint files, use:

```bash
fractalpus claude-pool
```

## Safety Invariants

- Fail-closed read-only review defaults (`--permission-mode plan --disallowedTools Edit,Write,NotebookEdit --permission-prompts none`).
- Zero session persistence (`--no-session-persistence`).
- Strict 1-pass-per-PR cap (`.ops/peer_review_ledger.jsonl`).
- Cleanly isolated from primary orchestration `banned_models`.
- Zero API calls or subprocess invocations when disabled or offline.
