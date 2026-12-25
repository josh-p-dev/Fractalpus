# Cold Polyglot Onboarding (`v3.6.0`)

This document describes the **Cold Polyglot Onboarding** pipeline (`fractalpus/polyglot_onboard.py` and `scripts/repo_profiler.py`), powering `fractalpus init --auto` (`<5s` Amdahl Contention Scan, Auto-Transmission default-ON, `#unlimited` default parallelism, and zero-Rust Ghost Hands readiness).

## 1. Supported Stacks

| Stack | Detection Markers | Default Fast-Gate Commands |
| :--- | :--- | :--- |
| **Python** | `pyproject.toml`, `requirements.txt` | `pytest` |
| **TypeScript / JavaScript** | `package.json`, `tsconfig.json` | `vitest` / `jest` via `pnpm` or `npm` |
| **Rust** | `Cargo.toml` | `cargo test`, `cargo clippy` |
| **Go** | `go.mod` | `go test ./...` |
| **Multi-language Monorepo** | Any combination of the above | Aggregated per-stack gates & disjoint `owned_globs` |

## 2. Public API (`fractalpus/polyglot_onboard.py`)

- `detect_polyglot_stacks(repo_path: Path) -> list[dict[str, Any]]`
  Detects all language stacks present in `repo_path` along with their manifest files, package managers, and test/lint/build commands.
- `synthesize_ops_config(repo_path: Path) -> dict[str, Any]`
  Generates a `.ops/fractalpus.json` configuration dictionary containing fast-gate `test`/`lint`/`build` commands and disjoint `owned_globs` templates.
- `validate_cold_health(profile: dict[str, Any]) -> dict[str, Any]`
  Validates a synthesized onboarding profile and returns `{"ok": True, "warn_count": 0, "checks": [...]}` with zero false `WARN`s on clean cold repositories.
- `preview_onboarding(repo_path: Path) -> dict[str, Any]`
  Runs detection, config synthesis, and cold health validation in memory without writing any files to disk.
- `apply_onboarding(repo_path: Path) -> dict[str, Any]`
  Writes the synthesized `.ops/fractalpus.json` configuration to `repo_path` after validation.

## 3. Usage Examples

### Python API
```python
from pathlib import Path
from fractalpus.polyglot_onboard import (
    detect_polyglot_stacks,
    synthesize_ops_config,
    validate_cold_health,
    preview_onboarding,
    apply_onboarding,
)

repo = Path("/path/to/my-repo")

# 1. Dry-run preview (zero disk writes)
preview = preview_onboarding(repo)
assert preview["health"]["warn_count"] == 0

# 2. Step-by-step inspection
stacks = detect_polyglot_stacks(repo)
ops_config = synthesize_ops_config(repo)
health = validate_cold_health(preview)

# 3. Apply onboarding configuration to .ops/fractalpus.json
result = apply_onboarding(repo)
```

### CLI (`scripts/repo_profiler.py`)
```bash
python scripts/repo_profiler.py --repo /path/to/my-repo
```
