# Fractalpus — Install-First, Harness-Adaptive Agent Onboarding Runbook

> **Copy-paste entry point for ANY coding agent** (Antigravity, Claude Code, Codex, Cursor, Windsurf, or Gemini CLI) helping a user install, configure, or upgrade Fractalpus.
> **Why Fractalpus is different:** Fractalpus is a **self-evolving, multi-tier autonomous engineering organism** (*Octopus fractalis agenticus*) that **builds itself continuously** through closed-loop RSI and **can build any project you point it at** — from a beginner's first web app to a mature multi-repo engineering stack. It coordinates specialized parallel agents on isolated git worktrees, recovers context losslessly across compactions, verifies real behavior instead of guessing, and keeps zero secrets in git.
> **Golden Rules:**
> - **NEVER run any `fractalpus` subcommand before checking install state (Step 0).**
> - **NEVER `git clone` Fractalpus for end-user installation.**
> - **NEVER try a bare PyPI package-name install** — Fractalpus ships as a **GitHub Release wheel** at [`https://github.com/josh-p-dev/Fractalpus/releases/latest`](https://github.com/josh-p-dev/Fractalpus/releases/latest) (Python `>= 3.10`, zero third-party runtime dependencies).
> - **Never duplicate reference docs.** Route on demand to [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md), [`AGENT-SETUP.md`](../AGENT-SETUP.md), [`JEV-SETUP.md`](JEV-SETUP.md), [`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md), [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md), and [`CHANGELOG.md`](../../CHANGELOG.md).

---

## Step 0 — Mandatory Install-State Check (Before ANY `fractalpus` Command)

**Run this check FIRST — silently — before invoking any `fractalpus` subcommand or asking the user a single question.** Never hit an uninstalled beginner with `fractalpus start`, `fractalpus doctor`, or `fractalpus init`.

### macOS / Linux (POSIX)
```bash
command -v fractalpus || python3 -m fractalpus --version
python3 --version        # requires Python 3.10+
git --version
gh auth status 2>/dev/null || true
command -v claude codex || true
```

### Windows (PowerShell)
```powershell
Get-Command fractalpus -ErrorAction SilentlyContinue
python -m fractalpus --version
python --version         # requires Python 3.10+
git --version
gh auth status 2>$null
Get-Command claude, codex -ErrorAction SilentlyContinue
```

- **If `fractalpus` is already installed:** Report the detected version and jump to **Step 2** (verify harness wiring) or **Step 5** (upgrade if outdated).
- **If `fractalpus` is NOT installed (or missing from `PATH`):** Proceed immediately to **Step 1**.

---

## Step 1 — Install From GitHub Releases (NEVER `git clone` for Users)

Detect the user's OS and shell, then install the latest **GitHub Release** wheel from [`https://github.com/josh-p-dev/Fractalpus/releases/latest`](https://github.com/josh-p-dev/Fractalpus/releases/latest).

> **Hard rule:** Do **NOT** run `git clone` for end-user installation, and do **NOT** run a bare PyPI install (Fractalpus is distributed directly via GitHub Releases as a pure-stdlib Python wheel with zero third-party runtime dependencies).

### macOS / Linux (with `gh` CLI)
```bash
WHEEL_DIR="$(mktemp -d)"
gh release download --repo josh-p-dev/Fractalpus --pattern 'fractalpus-*.whl' --dir "$WHEEL_DIR" --clobber
python3 -m pip install --upgrade "$WHEEL_DIR"/fractalpus-*.whl
rm -rf "$WHEEL_DIR"
```

### macOS / Linux (direct HTTPS — no `gh` required)
```bash
WHEEL_URL="$(curl -fsSL https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest \
  | python3 -c 'import json,sys; print(next(a["browser_download_url"] for a in json.load(sys.stdin)["assets"] if a["name"].endswith(".whl")))')"
python3 -m pip install --upgrade "$WHEEL_URL"
```

### Windows PowerShell (with `gh` CLI)
```powershell
$wheelDir = Join-Path $env:TEMP "fractalpus-wheel"
New-Item -ItemType Directory -Force -Path $wheelDir | Out-Null
gh release download --repo josh-p-dev/Fractalpus --pattern 'fractalpus-*.whl' --dir $wheelDir --clobber
$wheel = Get-ChildItem -Path $wheelDir -Filter 'fractalpus-*.whl' | Select-Object -First 1 -ExpandProperty FullName
python -m pip install --upgrade $wheel
Remove-Item -Recurse -Force $wheelDir
```

### Windows PowerShell (direct HTTPS — no `gh` required)
```powershell
$release = Invoke-RestMethod 'https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest'
$wheelUrl = ($release.assets | Where-Object { $_.name -like '*.whl' } | Select-Object -First 1).browser_download_url
python -m pip install --upgrade $wheelUrl
```

### Post-Install Sanity Check (All OSes)
```bash
fractalpus --version
fractalpus install --mode copy
```

Use `--mode copy` by default on Windows (and anywhere symlink privileges may be restricted). If `fractalpus` is not found on `PATH` right after installing, run `python -m fractalpus --version` (or `python3 -m fractalpus --version`) and add the Python Scripts/bin directory to `PATH` (or invoke via `python -m fractalpus`).

---

## Step 2 — Harness Adaptation Matrix (All 6 Supported Harnesses)

Detect which harness you are running inside and apply the matching setup — do **not** ask the user to manually copy boilerplate that you can configure directly.

| Harness | Primary Integration Mode | Key Files / Config | Recommended Setup Steps |
| :--- | :--- | :--- | :--- |
| **Antigravity** | **Native Plugin Mode** | Plugin dir (hooks, rules, skills, PCP) + repo `AGENTS.md` | Run `fractalpus install --mode copy` and `fractalpus init --auto`. Hooks (`hooks.json`), skills, and context recovery load automatically. Start work via `/fractalpus <goal>` or `fractalpus bus launch-one --level L0`. |
| **Claude Code** | **CLI + MCP + Repo Instructions** | `AGENTS.md` (+ `CLAUDE.md` pointer), `.mcp.json` | Run `fractalpus init --auto`, register the stdlib MCP server (`fractalpus mcp`) in Claude Code's MCP config, and use `fractalpus doctor --fix`. Optional: enable 1-pass cross-family PR review via `claude` CLI ([`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md)). |
| **Codex** | **CLI + Cross-Harness Hook Bridge + MCP** | `.codex/hooks.json`, `AGENTS.md`, Codex MCP config | Run `fractalpus init --auto --codex-hooks` to install the stdlib cross-harness hook bridge, register `fractalpus mcp` in Codex MCP settings, and verify with `fractalpus doctor --fix`. |
| **Cursor** | **Workspace Rules + MCP + CLI** | `AGENTS.md` / `.cursor/rules/`, `.cursor/mcp.json` | Run `fractalpus init --auto`, point Cursor workspace rules at `AGENTS.md`, add `fractalpus mcp` to `.cursor/mcp.json` (command: `fractalpus`, args: `["mcp"]`), and verify with `fractalpus doctor --repo .`. |
| **Windsurf** | **Workspace Rules + MCP + CLI** | `AGENTS.md` / `.windsurfrules`, Windsurf MCP config | Run `fractalpus init --auto`, reference `AGENTS.md` from Windsurf workspace rules, register `fractalpus mcp` in Windsurf's MCP config (command: `fractalpus`, args: `["mcp"]`), and verify with `fractalpus doctor --repo .`. |
| **Gemini CLI** | **CLI + MCP + Repo Instructions** | `AGENTS.md` (+ `GEMINI.md` pointer), `~/.gemini/settings.json` | Run `fractalpus init --auto`, reference `AGENTS.md` from `GEMINI.md`, register `fractalpus mcp` in Gemini CLI's `mcpServers` settings, and verify with `fractalpus doctor --repo .`. |

**MCP note:** `fractalpus mcp` is a zero-dependency, pure-stdlib Living-Organism MCP server exposing Fractalpus intelligence, memory, quality, and wave tools across harnesses (see `fractalpus mcp --help` and [`AGENT-SETUP.md`](../AGENT-SETUP.md)).

---

## Step 3 — Interactive Setup WITH the User (Plain English, Zero Jargon)

Once installed and wired to the harness, summarize what **Step 0** detected in 3–5 short lines (OS, Python version, harness, git repo, `gh` status) so the user doesn't have to repeat facts you already know.

Then ask these **4 quick, plain-English decisions** (offer sensible defaults so beginners can just say *"recommended"*):

1. **Where should Fractalpus work?**
   - **Current repo** (recommended if you're already inside a project folder)
   - **A brand-new project** (we can scaffold it from scratch)
   - **Multiple repos** (register them with `fractalpus fleet`)

2. **Speed & budget preference (Model Tiering & Auto-Transmission):**
   - **Balanced Default (`cruise`, recommended):** Automatically shifts between fast workers and stronger reasoning leads as task complexity changes. Parallelism is unbounded by arbitrary caps (bounded only by disjoint file ownership and real backpressure).
   - **Lean / Fast (`eco`):** Lower token cost and faster turnaround for routine tasks.
   - **Deep Reasoning (`high` / `overdrive`):** Stronger models across tiers for tricky architecture, research, or hard bugs.
   - **Custom:** Tune per-tier models anytime with `fractalpus config models|gear|preset`.

3. **Optional Intelligence Keys (`OPENROUTER_API_KEY` + `JEV_API_KEY`):**
   - Present this as **optional but helpful** for smart routing, fast triage, and semantic checks.
   - **Hosted-API honesty:** `jev-1.16.0` is an **optional hosted HTTPS API** (`https://api.typesafe.ai`). If skipped or offline, Fractalpus degrades cleanly to deterministic local heuristics with zero crashes. Only local deterministic tiers (UIA / DXGI / DOM / SmartScripts) run locally at `$0`.
   - When the user wants to add keys, run the cross-OS echo-free prompt (never ask them to paste keys into chat):
     ```bash
     fractalpus keys set --both --prompt --whitelist-recommended --verify-live
     ```
   - See [`JEV-SETUP.md`](JEV-SETUP.md) for key precedence and verification details.

4. **GitHub Board & Optional Second-Opinion Review:**
   - **GitHub Issues / Epics:** If `gh` is authenticated, offer to bind `github.repo` so work is tracked transparently in Issues/PRs. Otherwise stay local-first.
   - **Optional Peer Review:** If `claude` or `codex` was detected, offer optional 1-pass cross-family PR review (see [`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md)).
   - **Repo Hygiene:** Ensure `.ops/` and key files stay gitignored; pass `--bootstrap-main` if the repo has no commits yet.

### Execute Non-Interactively & Verify
After the user answers (or chooses *"recommended"*), run setup end-to-end:

```bash
fractalpus init --auto                        # add --codex-hooks for Codex, --bootstrap-main if unborn HEAD
fractalpus config gear cruise                 # or eco | high | overdrive
fractalpus doctor --fix                       # self-heal common config/path/hygiene issues
fractalpus doctor --json                      # confirm machine-readable health
fractalpus capabilities --verify-live         # confirm active capabilities & live receipts
```

Report a crisp **5-line Ready-to-Roll Summary**:
- Installed version & install mode (`copy` / etc.)
- Active harness integration (`Antigravity` / `Claude Code` / `Codex` / `Cursor` / `Windsurf` / `Gemini CLI`)
- Selected profile (`eco` / `cruise` / `high` / `overdrive`) & optional keys status (boolean only — never print secrets)
- Repo & GitHub board binding
- `fractalpus doctor` health status

---

## Step 4 — What to Ask Next (Beginner & Power-User Handoff)

Tailor your suggestions to the user's actual repo and experience level — never recite a rigid menu. Examples of strong starting prompts:

### For Beginners (Plain-English First Wins)
- *"Inspect this repo, explain how it's structured in plain English, and suggest the safest first improvement."*
- *"Find the top 3 bugs or flaky tests here, fix them with tests, and show me the proof."*
- *"Build a small app/feature from scratch — ask me a couple of quick questions first, then implement and verify it."*

### For Power Users (Full Organism Leverage)
- *"Plan an issue-backed Epic with disjoint sub-issues and fan out parallel builders on isolated worktrees."*
- *"Wire `fractalpus mcp` across my harnesses, enable closed-loop RSI telemetry (`fractalpus rsi`), and review the merge train (`fractalpus train`)."*
- *"Run desktop or browser verification via Ghost Hands (`fractalpus hands`) with safety pauses before any login, payment, or external post."*

### Antigravity Session Zero Handoff
On Antigravity, once `fractalpus doctor --json` passes, spawn the first official pinned `[L0]` project lead (`fractalpus bus launch-one --level L0 ...`) with the user's preferences, let it open a brief Session Zero kickoff (*"Your Fractalpus organization is ready — what would you like to build or tackle first?"*), and retire the onboarding chat cleanly (`fractalpus bus retire --archive`).

---

## Step 5 — Day-2+ Lifecycle & Upgrades

| User Question | Agent Action & Canonical Doc |
| :--- | :--- |
| *"What's new since I installed Fractalpus?"* | Compare `fractalpus status` against [`CHANGELOG.md`](../../CHANGELOG.md) and [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Upgrade me without losing my settings"* | Run `fractalpus upgrade --from-github --latest` and `fractalpus doctor --fix` (see [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md)). |
| *"Tune my speed, models, or spend"* | Inspect `.ops/fractalpus.json` and run `fractalpus config gear <eco\|cruise\|high\|overdrive>` or `fractalpus config models`. |
| *"Refresh my repo stack profile or checks"* | Run `fractalpus stack-profile --summary` or `fractalpus stack-profile --pre-pr-plan`. |
| *"What capabilities am I not using yet?"* | Run `fractalpus capabilities --verify-live` and link relevant sections of [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Check my intelligence keys safely"* | Run `fractalpus keys status` (boolean/source status only — never print secret values). |
