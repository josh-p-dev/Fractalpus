# Your First 5 Minutes with Fractalpus

**Zero jargon, zero guesswork — and you do not have to run a single manual install command if you don't want to.**

Whether you are trying Fractalpus for the first time or you already run parallel AI agents every day, this guide takes you from **not installed** to a working AI engineering team in five minutes.

---

## Why Fractalpus Is Different

Single-chat AI coding feels fast for twenty minutes. Then context fills up, edits collide, expensive frontier models get wasted on mechanical busywork, and big projects stall halfway through.

Fractalpus solves that in two ways:

1. **It builds itself continuously.** Fractalpus is self-hosted: it plans its own milestones in GitHub Epics, ships parallel feature branches with isolated worktrees, records lessons in a causal graveyard so it stops repeating mistakes, and runs recursive self-improvement (RSI) loops to sharpen its own tools.
2. **It builds *any* project you point it at.** Python, TypeScript, Rust, or Go — brand-new apps or messy legacy repos. It gives you strict one-writer-per-file ownership, smart model routing (frontier brains plan and verify while faster workers execute disjoint slices in parallel), built-in safety rails, and **Ghost Hands** desktop/browser automation that automatically pauses for logins, MFA, CAPTCHAs, and payments.

And it runs on **pure Python 3.10+ stdlib with zero third-party dependencies**.

---

## Minute 0–1: Install via 1-Click Agent Prompt (Recommended)

**You do NOT need `fractalpus start` yet — Fractalpus isn't installed yet.**

Copy this single prompt and paste it into **any coding agent you already use** (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) inside your project folder:

```text
Install and set up Fractalpus in this repository using the latest GitHub Release
(https://github.com/josh-p-dev/Fractalpus/releases/latest):

1. Detect my OS, shell, Python 3.10+ command, and which coding-agent harness I am using.
2. Install the latest Fractalpus wheel directly from GitHub Releases
   (zero third-party dependencies — do NOT use `git clone` for my install).
3. Run `fractalpus install --mode copy` to install the plugin and slash commands.
4. Walk me through 3 quick interactive questions (autonomy profile, GitHub Issues
   board, and optional accelerators), then run `fractalpus init` with my choices.
5. Run `fractalpus doctor` and confirm everything is healthy.

When setup is verified, summarize what is ready and show me my first post-install command.
```

> **Prefer to install manually?** Download or install the wheel directly from the latest GitHub Release (`https://github.com/josh-p-dev/Fractalpus/releases/latest`, Python 3.10+, zero third-party dependencies):
>
> ```bash
> # Replace <VERSION> with the latest tag from https://github.com/josh-p-dev/Fractalpus/releases/latest
> pip install https://github.com/josh-p-dev/Fractalpus/releases/download/v<VERSION>/fractalpus-<VERSION>-py3-none-any.whl
> fractalpus install --mode copy
> ```
>
> For full cross-OS and 6-harness instructions, see [AGENT-SETUP.md](../AGENT-SETUP.md).

---

## Minute 1–2: First Post-Install Check (`fractalpus start` & `$0` Offline Tour)

Now that Fractalpus **is** installed, run the guided offline start and tour against your repository:

```bash
fractalpus start
```

Prefer just the standalone tour? Run `fractalpus demo` (or `fractalpus demo --json` for scripts).

Both run **offline** with **zero API keys required** and spend **$0**. In seconds, Fractalpus inspects your repo's languages, test runners, git worktrees, local CLI tools, TTS readiness, and available SmartScripts — then prints tailored next commands.

---

## Minute 2–3: Pick Your Autonomy Profile & Run Doctor

If your coding agent hasn't already initialized the repo during Minute 0–1, run:

```bash
fractalpus init --interactive
```

Pick the profile that matches your comfort level:

- **`careful`** — Asks before edits, branches, and PRs. Great for first-time evaluation.
- **`balanced`** — Plans first, works on isolated feature branches, and asks before merges or risky ops.
- **`high`** — Autonomous branch -> test -> PR -> review loops with safety rails intact.
- **`ultra-aggro`** — Maximum parallel throughput across disjoint worktrees for experienced teams.

Then run the health check to verify hooks, git hygiene, and configuration:

```bash
fractalpus doctor
```

---

## Minute 3–4: Launch Your Dedicated `[L0]` Project Lead

Open a fresh chat in your workspace and invoke `/fractalpus`:

```text
/fractalpus <what you want to build, fix, or ship>
```

Fractalpus spins up a dedicated, pinned **`[L0]` project lead** for your repository. Give it a real goal (for example, *"Audit our API error handling and open clean PRs for the top 3 gaps"*). It inspects the live repo, locks a disjoint plan, fans out isolated parallel lanes so edits never collide, and reports back with verifiable command receipts.

---

## Minute 4–5: Listen to Your Codebase & Unlock Power-Ups

Don't want to read 400 lines of git logs and PR diffs? Invoke `/podcast`:

```text
/podcast
```

On your first run, a quick prompt lets you choose your format (solo 5-minute memo, 2-host banter, or 3-host panel) and voice engine (local `$0` Kokoro / OS-Native, cloud TTS, or `$0` script-only). See [PODCAST-STUDIO.md](PODCAST-STUDIO.md) for details.

Once the basics feel natural, unlock the rest of the toolkit whenever you need it:

- **`/plan`** — Interview your live repo and lock a disjoint GitHub Epic & Sub-Issue roadmap before coding.
- **`/megaswarm`** — Build and verify independent slices in parallel worktrees and stream-merge green PRs.
- **`/setup-keys`** — Securely configure optional API keys (OpenRouter, Jev, or cloud TTS) without ever echoing secrets to your terminal or git.
- **`/ghost-hands`** — Desktop & parallel browser automation in isolated virtual desktops (auto-pauses for logins, MFA, CAPTCHAs, and payments; captures stay strictly local).
- **`/exorcise`** — Brownfield repository cleanup that separates real safety invariants from outdated cruft and archives before pruning.
- **`/smartscripts`** — Compile repeated multi-step workflows into fast, reusable declarative packs.
