# Contributing to Fractalpus

Thank you for contributing to **Fractalpus** (*Octopus fractalis agenticus*), an MIT-licensed, zero-dependency multi-level agent organization OS.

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
pytest -v
fractalpus doctor
python -B scripts/org_bus.py --self-test
python -B scripts/gh_board.py --self-test
python -B hooks/guard_universal_safety.py --self-test
python -B scripts/check_public_hygiene.py
```

*(If `fractalpus` is not on your `PATH`, invoke `python -B scripts/fractalpus_cli.py doctor`.)*

## Engineering Principles

1. **Zero Runtime Dependencies:** Core code in `scripts/` and `hooks/` must use only the Python 3.10+ standard library. Keep `dependencies = []` in `pyproject.toml`. Test-only dependencies belong under `[project.optional-dependencies].dev`.
2. **Cross-OS Compatibility:** Support **Ubuntu (Linux)**, **Windows (PowerShell 5.1+)**, and **macOS**. Use `pathlib.Path` for file operations, explicit UTF-8 encoding (`encoding="utf-8"`), and cross-platform CLI invocations. Avoid assuming POSIX-only shell syntax in workflows, hooks, or scripts.
3. **Single Source of Truth:** Read configuration via `scripts/config_loader.py` rather than hardcoding model slugs, budgets, or topology rules. When updating config defaults, keep `fractalpus.config.json`, `fractalpus.config.schema.json`, presets in `examples/`, and docs in sync.
4. **Honesty & Real Verification:** Report exact test and command outputs. Never weaken tests or add toy fixtures just to make a check pass.

## Branch & Pull Request Workflow

- Never push directly to `main`, never force-push, and never pass `--no-verify`.
- Branch from the latest `origin/main` using a descriptive name (e.g., `feat/<topic>`, `fix/<topic>`, `docs/<topic>`).
- Keep PRs focused on a single issue or cohesive change.
- Link the issue in your PR description using `Closes #<issue>` (or `Part of #<epic>`).
- Ensure all CI matrix checks (`ubuntu-latest`, `windows-latest`, `macos-latest` across Python `3.10`, `3.12`, and `3.13`) pass before merge.
- After merge, fast-forward your local `main` branch (`git pull --ff-only origin main`) and remove merged worktrees with `git worktree remove <path>`.

## Public MIT Hygiene Rules

Before opening a PR, run `python -B scripts/check_public_hygiene.py`. Contributions must NOT contain:

- **Personal filesystem paths** (e.g., `<USER_HOME>`-specific absolute paths with real usernames on Windows, macOS, or Linux). Use placeholders like `<USER_HOME>`, `$HOME`, `%USERPROFILE%`, or `pathlib.Path.home()`.
- **Secrets, tokens, API keys, or credentials** (never commit `.env` files, personal access tokens, or private keys).
- **Private/internal network addresses** (avoid RFC1918 LAN IPs or internal hostnames).
- **Local runtime artifacts** (`.ops/`, `__pycache__/`, `*.pyc`, `dist/`, `build/`, `.pytest_cache/`).
- **Version drift:** When cutting a release, keep `[project].version` in `pyproject.toml`, `"version"` in `plugin.json`, `CHANGELOG.md`, and the Git tag (`vX.Y.Z`) strictly aligned.

## Working With GitHub Issues & Multi-Level Swarms

Fractalpus uses GitHub Issues (Epics, native Sub-Issues, status labels, and PR-to-Issue gates) as its shared coordination board:

```bash
# Inspect live Epics, queues, and active tickets
python -B scripts/gh_board.py board

# Create a Sub-Issue under an Epic
python -B scripts/gh_board.py create --title "Describe task" --epic <EPIC_NUMBER>

# Transition ticket status on claim and PR open
python -B scripts/gh_board.py transition --issue <ISSUE_NUMBER> --status in-progress
python -B scripts/gh_board.py transition --issue <ISSUE_NUMBER> --status in-review --comment "PR #<PR> (<head-SHA>)"

# Close after merge with the exact main SHA
python -B scripts/gh_board.py close --issue <ISSUE_NUMBER> --comment "Merged in #<PR> (<main-SHA>)"
```

When orchestrating multi-level shifts (`L0 -> L1 -> L2`) with `scripts/org_bus.py`:
- Keep git worktrees off OS system drives where configured (`paths.worktree_root`).
- Bind shifts to an open Epic/Sub-Issue (`--epic` / `--issue`) and sync status transitions before validating `DONE.json` (`python -B scripts/org_bus.py validate --kind done --file <path>/DONE.json`).
- Use event-driven waiting (`org_bus.py watch`) instead of polling loops.

## Releases

Releases follow [Semantic Versioning](https://semver.org/) and are documented in [`CHANGELOG.md`](CHANGELOG.md). Pushing a matching tag (`vX.Y.Z`) triggers `.github/workflows/release.yml`, which verifies version parity, runs tests and hygiene checks, builds and inspects the zero-dependency wheel and sdist, and publishes a GitHub Release with attached artifacts.

## License

By contributing to Fractalpus, you agree that your contributions will be licensed under the [MIT License](LICENSE).
