# Jev System-1 Setup Guide

> **Single Source of Truth** for configuring, verifying, or cleanly skipping **Jev System-1** in Fractalpus.

---

## What It Does & Why It's Powerful

**Jev System-1** is Fractalpus's sub-second reflex engine (`jev_gates.py`, `jev_watch.py`). While your primary coding agents (L0–L3) handle deep reasoning and implementation, Jev runs lightweight, low-latency checks in the background:

- **Fast-Path Triage**: Classifies incoming issues, diffs, and alerts in under a second.
- **Deliverable Auditing**: Sanity-checks agent outputs against acceptance criteria before handoff.
- **Effort Routing**: Routes trivial tasks to fast/cheap tiers and escalates complex work.
- **PostToolUse Tile Filtering**: Filters noisy tool output into compact, high-signal tiles.

**Just Tell Your Agent...**
> *"Check if Jev System-1 is active in this environment, and verify my `GEMINI_API_KEY` with `fractalpus doctor --json`."*

---

## Step-by-Step: Getting & Setting `GEMINI_API_KEY`

1. **Create a Gemini API Key**:
   - Visit [Google AI Studio](https://aistudio.google.com/) and sign in.
   - Click **Get API key** -> **Create API key** and copy the generated key.
2. **Set `GEMINI_API_KEY` Safely in Your Local Environment**:
   Choose **one** of the following local-only methods (**NEVER** commit API keys to git):
   - **Shell environment variable (recommended)**:
     - **PowerShell (Windows)**:
       ```powershell
       $env:GEMINI_API_KEY = "your-api-key-here"
       ```
     - **macOS / Linux (bash/zsh)**:
       ```bash
       export GEMINI_API_KEY="your-api-key-here"
       ```
   - **Gitignored `.env` file**:
     Add `GEMINI_API_KEY=your-api-key-here` to `.env` in your project root and confirm `.env` is listed in `.gitignore`.
   - **Local config**:
     Store it in your untracked `.ops/fractalpus.local.json` (which is gitignored).

---

## Verify or Cleanly Skip Jev

### Verify Jev is Active
Run:
```bash
fractalpus doctor --json
```
Confirm that `jev` / `GEMINI_API_KEY` checks report healthy/ready.

### Cleanly Skip Jev (Offline-Safe Fail-Open)
Jev System-1 is **strictly optional** and designed for **deterministic offline-safe fail-open** behavior:
- If `GEMINI_API_KEY` is not set (or you are offline / air-gapped), Jev gates cleanly skip without blocking your agents, hooks, or CI.
- No extra flags are required—Fractalpus automatically falls back to deterministic local checks.
