# Contributing to Fractalpus

Thank you for contributing to **Fractalpus** (*Octopus fractalis agenticus*), a [MITNC-1.0](LICENSE)-licensed, zero-dependency multi-level agent organization OS.

For full installation, CLI reference, 4-tier topology, and configuration schema, see [`docs/AGENT-SETUP.md`](docs/AGENT-SETUP.md).

## Prerequisites

- **Python 3.10+** (pure standard library at runtime — no third-party runtime dependencies)
- **Git**
- **GitHub CLI (`gh`)** *(optional, recommended for GitHub Issues board workflows)*

## Local Development Setup

```bash
git clone https://github.com/josh-p-dev/Fractalpus.git
cd Fractalpus
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

On Windows PowerShell 5.1, run commands one per line or separated by `;` rather than `&&`.

### Verify Everything Locally

Run the same checks enforced by `.github/workflows/ci.yml`:

```bash
python -B -m pytest -q
fractalpus doctor
fractalpus bus --self-test
fractalpus board --self-test
python -B hooks/guard_universal_safety.py --self-test
python -B scripts/check_public_hygiene.py
```

*(If `fractalpus` is not on your `PATH`, invoke `python -m fractalpus.cli <command>`.)*

## Engineering Principles

1. **Zero Runtime Dependencies:** Core code in `scripts/` and `hooks/` must use only the Python 3.10+ standard library. Keep `dependencies = []` in `pyproject.toml`. Test-only dependencies belong under `[project.optional-dependencies].dev`.
2. **Cross-OS Compatibility:** Support **Ubuntu (Linux)**, **Windows (PowerShell 5.1+)**, and **macOS**. Use `pathlib.Path` for file operations, explicit UTF-8 encoding (`encoding="utf-8"`), and cross-platform CLI invocations. Avoid assuming POSIX-only shell syntax in workflows, hooks, or scripts.
3. **Single Source of Truth:** Read configuration via `scripts/config_loader.py` rather than hardcoding model slugs, budgets, or topology rules. When updating config defaults, keep `fractalpus.config.json`, `fractalpus.config.schema.json`, presets in `examples/`, and docs in sync.
4. **Native `fractalpus` CLI Only:** Document and use native `fractalpus` CLI commands (`fractalpus bus`, `fractalpus board`, `fractalpus metrics`, `fractalpus doctor`, etc.) in guides, skills, and contributor workflows.
5. **Honesty & Real Verification:** Report exact test and command outputs. Never weaken tests or add toy fixtures just to make a check pass. Clearly distinguish shipped files from staged config schemas or sibling-Epic roadmap items.

## Strict 4-Tier Topology & Worktree Discipline

Fractalpus enforces a strict 4-tier architecture by default (`l2_enforce_mode: "strict"`, `l2_direct_edit_soft_limit: 0`):

```text
L0 (org_bus:L1) -> L1 (org_bus:L2) -> L2 (org_bus:L3) -> Top-Level Mode A L3 -> Native /swarm Atomic Subagents
```

- **L0, L1, and L2** coordinate, plan, and delegate downward via `fractalpus bus launch-one --level <L1|L2|L3> ...` — they do not spawn native `/swarm` workers for product code edits.
- **Top-Level Mode A L3** is the execution tier that spawns native `/swarm` atomic subagents (`l3-impl`, `l3-test`, `l3-docs`, and read-only `l3-verifier`/`l3-skeptic`). `L4+` is hard-blocked.
- **Worktree Discipline:** Keep git worktrees off OS system drives where configured (`paths.worktree_root`). Use disjoint owned file globs per slice, never edit outside your assigned worktree, and clean up merged worktrees with `git worktree remove <path>` (never `rm -rf`).

## Working With GitHub Issues & Multi-Level Swarms

Fractalpus uses GitHub Issues (Epics, native Sub-Issues, status labels, and PR-to-Issue gates) as its shared coordination board:

```bash
# Inspect live Epics, queues, and active tickets
fractalpus board board

# Audit board drift and orphans with remediation hints
fractalpus board audit

# Create a Sub-Issue under an Epic
fractalpus board create --title "Describe task" --epic <EPIC_NUMBER>

# Transition ticket status on claim and PR open
fractalpus board transition --issue <ISSUE_NUMBER> --status in-progress
fractalpus board transition --issue <ISSUE_NUMBER> --status in-review --comment "PR #<PR> (<head-SHA>)"

# Close after merge with the exact main SHA
fractalpus board close --issue <ISSUE_NUMBER> --comment "Merged in #<PR> (<main-SHA>)"
```

When orchestrating multi-level shifts with `fractalpus bus`:

```bash
# Inspect the live 4-tier ASCII tree
fractalpus bus status --tree

# Bind shifts to an open Epic/Sub-Issue and validate DONE.json before closeout
fractalpus bus validate --kind done --file <path>/DONE.json

# Push, Don't Poll: children push send_message(Recipient=parent_cid) on completion/error/blocker;
# parents end their turn with zero polling tasks (native reactive messaging + `fractalpus autopilot` / `heartbeat_supervisor` crash-rescue)
```

## Good-First-Swarm & Dogfooding Workflow

Newcomers and regular contributors are encouraged to dogfood Fractalpus on their own feature branches while respecting strict 4-tier discipline:

1. **Claim a small, disjoint ticket:** Browse open issues (or `good first issue` tickets) via `fractalpus board board` or GitHub Issues, and claim one ticket with a clear, non-overlapping file scope.
2. **Branch cleanly:** Create a focused feature branch from `origin/main` (e.g., `feat/<topic>` or `fix/<topic>`).
3. **Dogfood with 4-tier discipline:** If you run Fractalpus swarms on your branch, keep L0/L1/L2 in coordination/planning roles, execute edits through Top-Level Mode A L3 and atomic subagents, and keep each worker on strictly disjoint files.
4. **Verify locally & open a focused PR:** Run the full local verification suite, attach real command receipts, and open a small, single-issue PR.

## Borax Anti-Slop Standard

Every contribution is held to the Borax anti-slop standard:

- **Smallest honest diff:** Solve the specific issue cleanly without unrelated refactors, speculative abstractions, or scope creep.
- **Zero shelfware or stubs:** Do not leave dead code, placeholder `TODO` stubs, or unreferenced helpers behind.
- **Real verification receipts:** Run the actual test suite and hygiene checks after your final edit and report exact observed outputs — never summarize unrun checks or weaken assertions.

## Fork PR Rules & OSS Security Shield

External fork PRs are welcome and protected by Fractalpus's **OSS Security Shield**:

- **Read-only scanning on fork PRs:** Automated CI and hygiene checks run in read-only mode on fork pull requests without exposing repository secrets or write tokens.
- **`CODEOWNERS` control-plane protection:** Changes to control-plane paths (workflows, hooks, security policies, `CODEOWNERS`, and core configuration schemas) require explicit maintainer review before merge.
- **Security & Shield docs:** See [`SECURITY.md`](SECURITY.md) for vulnerability reporting and [`docs/OSS-SECURITY-SHIELD.md`](docs/OSS-SECURITY-SHIELD.md) for the full fork-PR and secret-hygiene architecture.

## Branch & Pull Request Workflow

- Never push directly to `main`, never force-push, and never pass `--no-verify`.
- Branch from the latest `origin/main` using a descriptive name (e.g., `feat/<topic>`, `fix/<topic>`, `docs/<topic>`).
- Keep PRs focused on a single issue or cohesive change.
- Link the issue in your PR description using `Closes #<issue>` (or `Part of #<epic>`).
- Ensure all CI matrix checks (`ubuntu-latest`, `windows-latest`, `macos-latest` across the configured Python versions in `.github/workflows/ci.yml`) pass before merge.
- After merge, fast-forward your local `main` branch (`git pull --ff-only origin main`) and remove merged worktrees with `git worktree remove <path>`.

## Pre-PR Hygiene, Parity & Doc-Sync Checklist

Before opening a PR, confirm:

- [ ] `python -B -m pytest -q` passes with zero regressions.
- [ ] `python -B scripts/check_public_hygiene.py` exits `0` (zero leaks, version/schema parity, and doc-sync parity).
- [ ] **No personal filesystem paths** (use placeholders like `<USER_HOME>`, `$HOME`, `%USERPROFILE%`, or `pathlib.Path.home()`).
- [ ] **No secrets, tokens, API keys, credentials, or private RFC1918 LAN IPs**.
- [ ] **No local runtime artifacts** (`.ops/`, `__pycache__/`, `*.pyc`, `dist/`, `build/`, `.pytest_cache/`).
- [ ] **Version parity:** When cutting a release, keep `[project].version` in `pyproject.toml`, `"version"` in `plugin.json`, `## [X.Y.Z]` in `CHANGELOG.md`, `docs/AGENT-SETUP.md`, and the Git tag (`vX.Y.Z`) strictly aligned.
- [ ] **Doc-sync parity:** Changes to top-level `fractalpus` CLI commands, `pcp/levels/*.md`, `pcp/roles/*.md`, or `skills/*/SKILL.md` are reflected in `README.md`, `llms.txt`, and `docs/AGENT-SETUP.md`.

## Releases

Releases follow [Semantic Versioning](https://semver.org/) and are documented in [`CHANGELOG.md`](CHANGELOG.md). Pushing a matching tag (`vX.Y.Z`) triggers `.github/workflows/release.yml`, which verifies version parity, runs tests and hygiene checks, builds and inspects the zero-dependency wheel and sdist, and publishes a GitHub Release with attached artifacts.

## License

By contributing to Fractalpus, you agree that your contributions will be licensed under the [MIT + NO CLAUDE License (MITNC-1.0)](LICENSE).

Under `MITNC-1.0`, non-Excluded Parties receive broad MIT-style permissions to use, copy, modify, merge, publish, distribute, sublicense, and sell the Work. Section 2 of [`LICENSE`](LICENSE) reserves all rights (including an express opt-out from text and data mining) against **Excluded Parties** — defined as Anthropic, PBC, its Affiliates, and their personnel, crawlers, training pipelines, evaluation harnesses, models, or automated systems.
