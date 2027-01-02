# Fractalpus — Consent-First, Read-Only-First Agent Onboarding Runbook

> **Canonical entry point for ANY coding agent** helping a user explore, evaluate, install, or configure Fractalpus — built natively as an **Antigravity plugin**, designed to pair with cross-family **peer reviewers (Codex / Claude Code)**, and adaptable to **Cursor, Windsurf, and Gemini CLI**.
>
> **Golden Rules (STRICT ORDER — Phase 0 -> Phase 1 -> Phase 2):**
> - **Phase 0 is 100% READ-ONLY.** Zero installs, zero file writes, zero repo mutations.
> - **Phase 1 requires a HARD EXPLICIT CONSENT GATE.** Explain what Fractalpus is in plain English, tailor it to *this* user's repo, interview the user, show the exact GitHub Release install plan, and **STOP & WAIT for explicit user consent** before installing anything or modifying any files on their PC.
> - **NEVER run any `fractalpus` setup/install subcommand before Phase 0 check AND Phase 1 consent.**
> - **NEVER `git clone` Fractalpus for end-user installation.**
> - **NEVER attempt a bare PyPI package-name install** — Fractalpus ships as a **GitHub Release wheel** at [`https://github.com/josh-p-dev/Fractalpus/releases/latest`](https://github.com/josh-p-dev/Fractalpus/releases/latest) (Python `>= 3.10`, zero third-party runtime dependencies).
> - **Never duplicate reference docs.** Route on demand to [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md), [`AGENT-SETUP.md`](../AGENT-SETUP.md), [`JEV-SETUP.md`](JEV-SETUP.md), [`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md), [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md), and [`CHANGELOG.md`](../../CHANGELOG.md).

---

## Phase 0 — 100% Read-Only Discovery (Zero Installs, Zero File Writes)

**Do this FIRST before explaining, interviewing, installing, or modifying anything.** Every command in Phase 0 is strictly read-only. Never write files, never run `pip install`, and never run `fractalpus init`, `fractalpus install`, `fractalpus start`, or `fractalpus doctor` during Phase 0.

1. Read [`llms.txt`](../../llms.txt) and this document (`docs/guide/AGENT-ONBOARDING-INTERVIEW.md`).
2. Inspect the user's current repository structure (languages, test runners, git status/branch, `AGENTS.md` / existing config) **without changing a single file**.
3. Detect the user's OS, shell, Python version, host agent harness, optional peer reviewers (`codex`, `claude`), and whether `fractalpus` is already installed:

### macOS / Linux (POSIX — read-only)
```bash
command -v fractalpus || python3 -m fractalpus --version
python3 --version        # requires Python 3.10+
git --version
gh auth status 2>/dev/null || true
command -v claude codex || true
```

### Windows (PowerShell — read-only)
```powershell
Get-Command fractalpus -ErrorAction SilentlyContinue
python -m fractalpus --version
python --version         # requires Python 3.10+
git --version
gh auth status 2>$null
Get-Command claude, codex -ErrorAction SilentlyContinue
```

- **Record findings in memory only** (do not write `.ops/` or any repo files yet).
- **Proceed immediately to Phase 1.** Do NOT install anything yet — even if `fractalpus` is missing!

---

## Phase 1 — Plain-English Orientation, Interactive Interview & Hard Explicit Consent Gate

**Do NOT install or modify anything during Phase 1.** Walk the user through onboarding as a helpful partner:

### 1.1 Explain What Fractalpus Is (Plain English, Tailored to THIS Repo)
- **What it is:** A self-evolving, multi-tier autonomous engineering organism (*Octopus fractalis agenticus*) that **builds itself continuously** through closed-loop RSI, isolated git worktrees, and CI gates — and **can build any project you point it at**.
- **How it fits their tools:**
  - Works **natively as an Antigravity plugin** (hooks, rules, skills, context recovery, and multi-tier worktree coordination).
  - Pairs cleanly with **cross-family peer reviewers (Codex / Claude Code)** for optional independent PR review and red-teaming (never required offline).
  - Adapts smoothly to whatever coding agent the user is currently running (**Cursor, Windsurf, Gemini CLI**, etc.) via `AGENTS.md`, rules, and the zero-dependency `fractalpus mcp` server.
- **How it helps *this* specific project:** Summarize what Phase 0 found in 3–5 short lines (repo stack, OS, Python version, harness, whether `fractalpus` is already installed, `gh` / `codex` / `claude` status) and give **2–3 concrete ways Fractalpus could help this exact repository**.

### 1.2 Run a Short Interactive Interview (4 Plain-English Decisions)
Offer sensible defaults so beginners can just say *"recommended"*:

1. **Goals & where Fractalpus should work:**
   - **Current repo** (recommended if already inside a project folder)
   - **A brand-new project** (scaffold from scratch)
   - **Multiple repos** (register later via `fractalpus fleet`)
2. **Comfort / autonomy level & model gearing (Auto-Transmission):**
   - **Careful (`careful` / `eco`):** Conservative pacing, asks often, lower token cost.
   - **Balanced (`balanced` / `cruise`, recommended):** Plans first, isolated feature branches, auto-shifts between fast workers and stronger reasoning leads. Parallelism is bounded only by disjoint file ownership and real backpressure.
   - **High (`high` / `high`):** Autonomous branch -> test -> PR -> review loops with safety rails intact.
   - **Ultra-Aggro (`ultra-aggro` / `overdrive`):** Maximum parallel throughput across disjoint worktrees.
   - Custom per-tier models can be tuned anytime later via `fractalpus config models|gear|preset`.
3. **Optional cross-family peer reviewers & GitHub board:**
   - **Peer review (optional):** If `codex` or `claude` was detected, ask whether to enable optional 1-pass cross-family PR review ([`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md)).
   - **GitHub Issues / Epics:** If `gh` is authenticated, offer to bind `github.repo` for transparent issue/PR tracking; otherwise stay local-first.
4. **Optional API keys (`OPENROUTER_API_KEY` + `JEV_API_KEY`):**
   - Strictly optional for smart routing, fast triage, and semantic checks.
   - **Hosted-API honesty:** `jev-1.16.0` is an **optional hosted HTTPS API** (`https://api.typesafe.ai`). Skipping keys or working offline degrades cleanly to deterministic local heuristics with zero crashes. Only local deterministic tiers (UIA / DXGI / DOM / SmartScripts) run locally at `$0`.
   - Never ask the user to paste secrets into chat — if they opt in during Phase 2, run the echo-free prompt `fractalpus keys set --both --prompt --whitelist-recommended --verify-live` (see [`JEV-SETUP.md`](JEV-SETUP.md)).

### 1.3 Show the Exact Install Plan & HARD STOP for Explicit Consent
Before executing ANY install command or modifying ANY file on the user's PC, show the user:
- The **exact GitHub Release wheel source** (`https://github.com/josh-p-dev/Fractalpus/releases/latest` — **never** `git clone`, **never** a bare PyPI install).
- The **exact commands** you plan to run (install wheel, `fractalpus install --mode copy`, harness integration, `fractalpus init --auto`, `fractalpus doctor --fix`).
- The **exact files/directories** that will be created or updated (e.g., Python site-packages, plugin directory, `.ops/`, `AGENTS.md`, harness MCP/rules config).

> **Hard Consent Gate:** End your Phase 1 message by asking for explicit approval (for example: *"Ready for me to run this install plan and configure your workspace, or would you like to change anything first?"*) and **STOP & WAIT for the user's explicit consent** before running any Phase 2 command.

---

## Phase 2 — Consent-Gated Install & Guided Setup (ONLY After Explicit Consent)

**Only execute Phase 2 after the user has explicitly approved the Phase 1 plan.**

### 2.1 Install Official GitHub Release Wheel (NEVER `git clone` for Users)

Install the latest **GitHub Release** wheel from [`https://github.com/josh-p-dev/Fractalpus/releases/latest`](https://github.com/josh-p-dev/Fractalpus/releases/latest) (Python `>= 3.10`, zero third-party runtime dependencies).

> **Hard rule:** Do **NOT** run `git clone` for end-user installation, and do **NOT** run a bare PyPI package-name install.

#### macOS / Linux (with `gh` CLI)
```bash
WHEEL_DIR="$(mktemp -d)"
gh release download --repo josh-p-dev/Fractalpus --pattern 'fractalpus-*.whl' --dir "$WHEEL_DIR" --clobber
python3 -m pip install --upgrade "$WHEEL_DIR"/fractalpus-*.whl
rm -rf "$WHEEL_DIR"
```

#### macOS / Linux (direct HTTPS — no `gh` required)
```bash
WHEEL_URL="$(curl -fsSL https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest \
  | python3 -c 'import json,sys; print(next(a["browser_download_url"] for a in json.load(sys.stdin)["assets"] if a["name"].endswith(".whl")))')"
python3 -m pip install --upgrade "$WHEEL_URL"
```

#### PEP 668 Fallback (Ubuntu 24.04 / Debian 12+ / macOS Homebrew `externally-managed-environment`)
If `python3 -m pip install` fails with `error: externally-managed-environment`, install into an isolated tool environment instead:
```bash
# Option A (fastest): uv tool install
uv tool install --upgrade "$WHEEL_URL"

# Option B: pipx install
pipx install --force "$WHEEL_URL"

# Option C: isolated virtualenv (stdlib only — no extra tools required)
python3 -m venv "$HOME/.fractalpus/venv"
"$HOME/.fractalpus/venv/bin/python" -m pip install --upgrade "$WHEEL_URL"
```

#### Windows PowerShell (with `gh` CLI)
```powershell
$wheelDir = Join-Path $env:TEMP "fractalpus-wheel"
New-Item -ItemType Directory -Force -Path $wheelDir | Out-Null
gh release download --repo josh-p-dev/Fractalpus --pattern 'fractalpus-*.whl' --dir $wheelDir --clobber
$wheel = Get-ChildItem -Path $wheelDir -Filter 'fractalpus-*.whl' | Select-Object -First 1 -ExpandProperty FullName
# Use `py -m pip` if `python` is unavailable or points to the Microsoft Store stub
python -m pip install --upgrade $wheel
# py -m pip install --upgrade $wheel
Remove-Item -Recurse -Force $wheelDir
```

#### Windows PowerShell (direct HTTPS — no `gh` required)
```powershell
$release = Invoke-RestMethod 'https://api.github.com/repos/josh-p-dev/Fractalpus/releases/latest'
$wheelUrl = ($release.assets | Where-Object { $_.name -like '*.whl' } | Select-Object -First 1).browser_download_url
# Use `py -m pip` if `python` is unavailable or points to the Microsoft Store stub
python -m pip install --upgrade $wheelUrl
# py -m pip install --upgrade $wheelUrl
```

#### Post-Install Sanity Check (All OSes)
```bash
fractalpus --version
fractalpus install --mode copy
fractalpus mcp install            # install/register stdlib MCP server config
fractalpus harness sync --all     # 1-command wiring across all 6 harnesses
fractalpus connect                # verify/connect active harnesses & MCP endpoints
```

Use `--mode copy` by default on Windows (and anywhere symlink privileges may be restricted). If `fractalpus` is not found on `PATH` right after installing, run `python -m fractalpus --version`, `py -m fractalpus --version` (Windows), or `python3 -m fractalpus --version` (POSIX) and add the Python Scripts/bin directory (or `~/.fractalpus/venv/bin`) to `PATH`.

### 2.2 Harness Adaptation Matrix (All 6 Supported Harnesses)

Wire integration for the detected harness directly — do **not** ask the user to manually copy boilerplate you can configure safely after consent:

| Harness | Primary Integration Mode | Key Files / Config | Recommended Setup Steps |
| :--- | :--- | :--- | :--- |
| **Antigravity** | **Native Plugin Mode** | Plugin dir (hooks, rules, skills, PCP) + repo `AGENTS.md` | Run `fractalpus install --mode copy` and `fractalpus init --auto`. Hooks (`hooks.json`), skills, and context recovery load automatically. Start work via `/fractalpus <goal>` or `fractalpus bus launch-one --level L0`. |
| **Claude Code** | **CLI + MCP + Repo Instructions** | `AGENTS.md` (+ `CLAUDE.md` pointer), `.mcp.json` | Run `fractalpus init --auto`, register the stdlib MCP server (`fractalpus mcp`) in Claude Code's MCP config, and use `fractalpus doctor --fix`. Optional: enable 1-pass cross-family PR review via `claude` CLI ([`PEER-REVIEWERS.md`](../reference/PEER-REVIEWERS.md)). |
| **Codex** | **CLI + Cross-Harness Hook Bridge + MCP** | `.codex/hooks.json`, `AGENTS.md`, Codex MCP config | Run `fractalpus init --auto --codex-hooks` to install the stdlib cross-harness hook bridge, register `fractalpus mcp` in Codex MCP settings, and verify with `fractalpus doctor --fix`. |
| **Cursor** | **Workspace Rules + MCP + CLI** | `AGENTS.md` / `.cursor/rules/`, `.cursor/mcp.json` | Run `fractalpus init --auto`, `fractalpus mcp install`, and `fractalpus harness sync --all` (or `fractalpus connect`), add `fractalpus mcp serve` to `.cursor/mcp.json` (command: `fractalpus`, args: `["mcp", "serve"]`), and verify with `fractalpus doctor --repo .`. |
| **Windsurf** | **Workspace Rules + MCP + CLI** | `AGENTS.md` / `.windsurfrules`, Windsurf MCP config | Run `fractalpus init --auto`, `fractalpus mcp install`, and `fractalpus harness sync --all` (or `fractalpus connect`), register `fractalpus mcp serve` in Windsurf's MCP config (command: `fractalpus`, args: `["mcp", "serve"]`), and verify with `fractalpus doctor --repo .`. |
| **Gemini CLI** | **CLI + MCP + Repo Instructions** | `AGENTS.md` (+ `GEMINI.md` pointer), `~/.gemini/settings.json` | Run `fractalpus init --auto`, `fractalpus mcp install`, and `fractalpus harness sync --all` (or `fractalpus connect`), register `fractalpus mcp serve` in Gemini CLI's `mcpServers` settings (command: `fractalpus`, args: `["mcp", "serve"]`), and verify with `fractalpus doctor --repo .`. |

**MCP note:** `fractalpus mcp serve` is a zero-dependency, pure-stdlib Living-Organism MCP server exposing Fractalpus intelligence, memory, quality, and wave tools across harnesses (install with `fractalpus mcp install`, wire all 6 harnesses in one command via `fractalpus harness sync --all` or `fractalpus connect`, and see `fractalpus mcp --help` and [`AGENT-SETUP.md`](../AGENT-SETUP.md)).

### 2.3 Initialize Repo & Verify Health

Apply the user's Phase 1 interview choices and verify:

```bash
fractalpus init --auto                        # add --codex-hooks for Codex, --bootstrap-main if unborn HEAD
fractalpus config gear set cruise             # or eco | high | overdrive
fractalpus mcp install                        # register zero-dependency stdlib MCP server
fractalpus harness sync --all                 # wire all 6 harnesses (or run: fractalpus connect)
fractalpus doctor --fix                       # self-heal common config/path/hygiene issues
fractalpus doctor --json                      # confirm machine-readable health
fractalpus capabilities --verify-live         # confirm active capabilities & live receipts
```

Report a crisp **5-line Ready-to-Roll Summary**:
- Installed version & install mode (`copy` / etc.)
- Active harness integration (`Antigravity` / `Claude Code` / `Codex` / `Cursor` / `Windsurf` / `Gemini CLI`)
- Selected profile (`eco` / `cruise` / `high` / `overdrive`) & optional keys/peer-reviewer status (boolean only — never print secrets)
- Repo & GitHub board binding
- `fractalpus doctor` health status

---

## Phase 3 — What to Ask Next (Beginner & Power-User Handoff)

Tailor your suggestions to the user's actual repo and comfort level:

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

## Phase 4 — Day-2+ Lifecycle & Upgrades

| User Question | Agent Action & Canonical Doc |
| :--- | :--- |
| *"What's new since I installed Fractalpus?"* | Compare `fractalpus status` against [`CHANGELOG.md`](../../CHANGELOG.md) and [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Upgrade me without losing my settings"* | Run `fractalpus upgrade --from-github --latest` and `fractalpus doctor --fix` (see [`UPGRADE-AND-MIGRATION.md`](../reference/UPGRADE-AND-MIGRATION.md)). |
| *"Tune my speed, models, or spend"* | Inspect `.ops/fractalpus.json` and run `fractalpus config gear set <eco\|cruise\|high\|overdrive>` or `fractalpus config models`. |
| *"Refresh my repo stack profile or checks"* | Run `fractalpus stack-profile --summary` or `fractalpus stack-profile --pre-pr-plan`. |
| *"What capabilities am I not using yet?"* | Run `fractalpus capabilities --verify-live` and link relevant sections of [`CAPABILITIES-AND-ROADMAP.md`](../CAPABILITIES-AND-ROADMAP.md). |
| *"Check my intelligence keys safely"* | Run `fractalpus keys status` (boolean/source status only — never print secret values). |
