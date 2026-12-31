# Your First 5 Minutes with Fractalpus

Zero jargon, zero guesswork. Go from a fresh install to a working AI engineering lead and an audio briefing of your codebase in five minutes.

---

## Minute 0–1: Install & Run the 10-Second Offline Tour

Install the Fractalpus wheel, copy the plugin assets into your environment, and run the `$0` offline demo tour against your repository:

```bash
pip install fractalpus
fractalpus install --mode copy
fractalpus demo
```

`fractalpus demo` makes **zero network calls** and spends **$0**. In under 10 seconds it inspects your repo's languages, test runners, git worktrees, local CLI tools, TTS readiness, and available SmartScripts—then gives you tailored next commands.

Want machine-readable output for scripts? Run `fractalpus demo --json`.

---

## Minute 1–2: Pick Your Autonomy Profile & Run Doctor

Initialize Fractalpus in your repository and choose how much autonomy you want to grant:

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

## Minute 2–3: Launch Your Dedicated `[L0]` Project Lead

Open any chat in your workspace and type:

```text
[fractalpus](slashCommand;fractalpus)
```

Fractalpus spins up a dedicated, pinned **`[L0]` project lead** for your repository. Give it a real goal (e.g., *"Audit our API error handling and open clean PRs for the top 3 gaps"*). It will inspect the repo, plan the work, fan out isolated parallel lanes, and report back with verifiable command receipts.

---

## Minute 3–4: Listen to Your Codebase with `[podcast](slashCommand;podcast)`

Don't want to read 400 lines of git logs and PR diffs? Type:

```text
[podcast](slashCommand;podcast)
```

On your first run, a quick multiple-choice prompt lets you pick your preferred format (solo 5-min memo, 2-host banter, or 3-host panel) and voice engine (local `$0` Kokoro / OS-Native, paid cloud TTS, or `$0` script-only). Within minutes you get mastered audio, show notes, and a grounded transcript.

See [PODCAST-STUDIO.md](PODCAST-STUDIO.md) for natural-language prompts and TTS options.

---

## Minute 4–5: Optional Power-Ups

Once the basics feel natural, unlock the rest of the toolkit whenever you need it:

- **`[setup-keys](slashCommand;setup-keys)`** — Securely configure optional API keys (OpenRouter, Jev, Gemini/OpenAI/ElevenLabs TTS) without ever echoing secrets to your terminal or git.
- **`[ghost_hands](slashCommand;ghost_hands)`** — Ghost Hands desktop & parallel browser automation (pauses automatically for logins, MFA, CAPTCHAs, and payments; captures stay strictly local).
- **`[exorcise](slashCommand;exorcise)`** — Brownfield repository cleanup that separates real safety invariants from outdated cruft and archives before pruning.
- **`[smartscripts](slashCommand;smartscripts)`** — Compile repeated multi-step workflows into fast, reusable declarative packs.
