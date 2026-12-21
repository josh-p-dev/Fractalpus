# Wave 23-B: Cockpit v2 & Cold Polyglot Onboarding

This document describes the **Cockpit v2** HTTP API endpoints and the **Cold Polyglot Onboarding** pipeline (`fractalpus/polyglot_onboard.py` and `scripts/repo_profiler.py`).

---

## 1. Cockpit v2 Endpoints

All endpoints are served by `CockpitServer` (`fractalpus/cockpit/server.py`) and backed by `StateIndex` (`fractalpus/cockpit/state_index.py`), `FleetBridge` (`fractalpus/cockpit/fleet_bridge.py`), `EventBus` (`fractalpus/cockpit/event_bus.py`), and `fractalpus/polyglot_onboard.py`.

### 1.1 `GET /api/dag`

Returns the live swarm topology as a directed acyclic graph (DAG) with deterministic **Sugiyama layered layout**:
- **Layer assignment:** BFS from root nodes.
- **Crossing minimization:** Barycenter heuristic ordering within each layer.
- **Coordinates:** Normalized `(x, y)` coordinates in `[0.0, 1.0]`.
- **Read-only:** Reads from `StateIndex.get_lanes()` without mutating state.

**Example Response:**
```json
{
  "nodes": [
    {
      "slot": "L2-backend",
      "lane_id": "lane-1",
      "level": "L2",
      "role": "backend",
      "model": "gemini-helium-low",
      "steps": 12,
      "watchdog_zone": "green",
      "status": "running",
      "parent_cid": "cid-parent",
      "layer": 2,
      "order": 0,
      "x": 0.5,
      "y": 0.66
    }
  ],
  "edges": [
    {"from": "cid-parent", "to": "lane-1"}
  ],
  "layout": "sugiyama_v1"
}
```

### 1.2 `GET /api/pareto`

Computes the multi-objective **Pareto frontier** across model/tier telemetry over `(latency_ms, cost_usd, pass_rate)`:
- **Dominance check:** Deterministic Pareto dominance evaluation (minimizing `latency_ms` and `cost_usd`, maximizing `pass_rate`).
- **Efficiency:** Computed safely with `max(cost_usd, 1e-6)` to prevent division-by-zero.

**Example Response:**
```json
{
  "points": [
    {
      "model": "gemini-helium-low",
      "tier": "L2",
      "latency_ms": 420.0,
      "cost_usd": 0.012,
      "pass_rate": 0.95,
      "efficiency": 79.17,
      "is_pareto_optimal": true
    }
  ],
  "frontier": [
    {
      "model": "gemini-helium-low",
      "cost_usd": 0.012,
      "pass_rate": 0.95,
      "latency_ms": 420.0
    }
  ]
}
```

### 1.3 `GET /api/merge-radar`

Reports open pull requests, CI status, merge readiness, and speculative stack links (`stack_parent`).
- **Offline / Testability:** `CockpitServer(..., merge_radar_provider: Callable[[], dict[str, Any]] | None = None)` accepts an injectable provider for deterministic offline tests.
- **Live Mode:** Uses `gh pr list --json ...` with `timeout=5.0` and graceful fallback (`"offline_fallback"`) when `gh` is unavailable or times out.

**Example Response:**
```json
{
  "prs": [
    {
      "number": 608,
      "title": "feat: example feature",
      "head_ref": "feat/example",
      "base_ref": "main",
      "ci_status": "SUCCESS",
      "mergeable": "MERGEABLE",
      "ready": true,
      "stack_parent": null
    }
  ],
  "source": "live"
}
```
`source` is one of `"live"`, `"cached"`, or `"offline_fallback"`.

### 1.4 `GET /api/onboard-preview?repo=<path>`

Performs a **dry-run** polyglot onboarding preview for a target repository with **zero disk writes**.
- **Validation:** Verifies that `repo` is provided, exists, and is a directory (returns HTTP `400` if missing or invalid).
- **Behavior:** Calls `polyglot_onboard.preview_onboarding(repo_path)` and returns the detected stacks, synthesized `.ops/fractalpus.json` preview, fast-gate commands, disjoint `owned_globs` templates, and cold health check (`warn_count == 0` on clean cold repos).

---

## 2. Cold Polyglot Onboarding

Implemented in `fractalpus/polyglot_onboard.py` and wired into `scripts/repo_profiler.py`.

### 2.1 Supported Stacks

| Stack | Detection Markers | Default Fast-Gate Commands |
| :--- | :--- | :--- |
| **Python** | `pyproject.toml`, `requirements.txt` | `pytest` |
| **TypeScript / JavaScript** | `package.json`, `tsconfig.json` | `vitest` / `jest` via `pnpm` or `npm` |
| **Rust** | `Cargo.toml` | `cargo test`, `cargo clippy` |
| **Go** | `go.mod` | `go test ./...` |
| **Multi-language Monorepo** | Any combination of the above | Aggregated per-stack gates & disjoint `owned_globs` |

### 2.2 Public API (`fractalpus/polyglot_onboard.py`)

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

### 2.3 Usage Examples

#### Python API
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

#### CLI (`scripts/repo_profiler.py`)
```bash
python scripts/repo_profiler.py --repo /path/to/my-repo
```
