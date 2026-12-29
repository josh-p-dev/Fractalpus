# Borax Zero-Shelfware Convergence (W20-C)

**Status:** `DEAD_SHELFWARE` converged from `10 -> 0` in `scripts/borax_stub_audit.py`.

## 1. `10 -> 0` `DEAD_SHELFWARE` Convergence

Prior to Wave 20-C, `scripts/borax_stub_audit.py` reported `DEAD_SHELFWARE=10` because the static reachability graph stopped at package proxy shims and excluded/bridge modules, leaving ten live engines and CLI surfaces marked unreachable from `fractalpus/cli.py`.

Wave 20-C eliminated all 10 false-positive and unmounted shelfware entries by:

1. **Fixing proxy-shim and bridge-module BFS traversal** in `scripts/borax_stub_audit.py` so static reachability follows `load_plugin_script("<name>")` indirections and traverses excluded/bridge module imports.
2. **Mounting previously unmounted CLI surfaces** (`fractalpus quorum`, `fractalpus hands`, and `fractalpus shadow-rsi`) into `scripts/fractalpus_cli.py`.
3. **Resolving live-execution friction** discovered while exercising the newly mounted and audited paths.

---

## 2. Proxy-Shim Tracing Semantics

Several modules under `fractalpus/` act as thin proxy shims that delegate at import time to implementation scripts under `scripts/` via `fractalpus._paths.load_plugin_script`:

- `fractalpus/config_loader.py` -> `load_plugin_script("config_loader", ...)` -> `scripts/config_loader.py`
- `fractalpus/gh_board.py` -> `load_plugin_script("gh_board", ...)` -> `scripts/gh_board.py`
- `fractalpus/migrations.py` -> `load_plugin_script("migrations", ...)` -> `scripts/migrations.py`
- `fractalpus/org_bus.py` -> `load_plugin_script("org_bus", ...)` -> `scripts/org_bus.py`
- `fractalpus/cli.py` -> `load_plugin_script("fractalpus_cli")` -> `scripts/fractalpus_cli.py`

### BFS Traversal Rules

During reachability analysis from the CLI entrypoint:

1. **Proxy-Shim Resolution:** Whenever the BFS visits a module containing `load_plugin_script("<name>")` (for example in `fractalpus/{config_loader,gh_board,migrations,org_bus}.py`), it resolves `<name>` to `scripts/<name>.py` and enqueues that target script in the BFS frontier.
2. **Excluded / Bridge Module Traversal:** Excluded or bridge modules are still parsed for their outgoing imports and `load_plugin_script(...)` edges during BFS so that downstream `scripts/` and `fractalpus/` targets reachable through them are not severed from the call graph.

---

## 3. CLI Mounts

The following subcommands are mounted in `scripts/fractalpus_cli.py` (exposed via `fractalpus/cli.py`):

| CLI Mount | Purpose |
| --- | --- |
| `fractalpus quorum` | Exposes quorum policy and voting/gating operations (`fractalpus/quorum_policy.py`) via the main CLI. |
| `fractalpus hands` | Mounts the desktop/window Ghost Hands operator, capture, probe, topology, replay, auth, and kill-switch runner. |
| `fractalpus shadow-rsi` | Mounts the Shadow RSI daemon / telemetry mining / policy mutation workflow under the main CLI. |

---

## 4. Live Friction Fixes

Alongside static graph convergence and CLI mounting, Wave 20-C addressed live-run friction in the mounted paths:

- **End-to-end CLI dispatch:** Verified that `fractalpus quorum`, `fractalpus hands`, and `fractalpus shadow-rsi` resolve through `fractalpus/cli.py` -> `scripts/fractalpus_cli.py` without import-path or missing-entrypoint errors.
- **Shim alias consistency:** Ensured `load_plugin_script("<name>", alias=__name__ if __name__ != "__main__" else None)` preserves module identity when imported as `fractalpus.<name>` or executed directly.
- **Zero-shelfware audit gate:** `scripts/borax_stub_audit.py` now reports `DEAD_SHELFWARE=0` with all engines and CLI mounts accounted for in the live reachability graph.
