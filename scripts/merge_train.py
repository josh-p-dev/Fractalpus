"""Optimistic Git worktree merge train, AST drift validator, and adversarial risk gate.

Thin compatibility facade over dynamically discovered pure-stdlib cells in
``fractalpus.merge_train_cells``. Preserves 100% of public and private symbol
exports, CLI behavior, and zero-``PYTHONPATH`` execution.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS.

CLI usage:
    python -B scripts/merge_train.py run --branches b1 b2 ... --base main
        [--test-cmd "<cmd>"] [--dry-run] [--json] [--risk-gate]
        [--astra-cmd "<cmd>"] [--risk-threshold N]
        [--worktree-root DIR] [--repo-root DIR]
        [--receipt-out PATH] [--timeout SECONDS]

Exit codes:
    0  Batch passed or --dry-run completed cleanly.
    1  Batch failed (merge conflict, AST drift, risk gate, test failure, or ref error).
    2  Invalid CLI arguments.
"""
from __future__ import annotations

# ruff: noqa: F822

import importlib.util
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _unify_merge_train_module_aliases() -> None:
    """Keep ``scripts.merge_train`` and ``merge_train`` bound to one module object."""
    if __name__ not in ("scripts.merge_train", "merge_train"):
        return
    current_mod = sys.modules.get(__name__)
    if current_mod is None:
        return
    sys.modules.setdefault("scripts.merge_train", current_mod)
    sys.modules.setdefault("merge_train", current_mod)
    scripts_pkg = sys.modules.get("scripts")
    if scripts_pkg is not None and not hasattr(scripts_pkg, "merge_train"):
        setattr(scripts_pkg, "merge_train", current_mod)


_unify_merge_train_module_aliases()


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None and pathlib.Path(getattr(existing, "__file__", "")).resolve() == init_path.resolve():
        return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def _bootstrap_merge_train_cells() -> Any:
    """Bootstrap ``fractalpus.merge_train_cells`` with active facade binding."""
    repo_root = _THIS_DIR.parent
    fp_init = repo_root / "fractalpus" / "__init__.py"
    if fp_init.is_file() and "fractalpus" not in sys.modules:
        _load_pkg_init("fractalpus", fp_init)

    cells_init = repo_root / "fractalpus" / "merge_train_cells" / "__init__.py"
    if cells_init.is_file():
        cells_mod = _load_pkg_init("fractalpus.merge_train_cells", cells_init)
    else:
        import fractalpus.merge_train_cells as cells_mod  # type: ignore[no-redef]
    cells_mod.set_facade_module(sys.modules.get(__name__))
    return cells_mod


# High-risk security and orchestration paths requiring adversarial review under --risk-gate.
HIGH_RISK_EXACT_FILES: frozenset[str] = frozenset({
    "scripts/fractalpus_cli.py",
    "scripts/org_bus.py",
    "scripts/config_loader.py",
    "scripts/pcp_engine.py",
    "scripts/invoke_astra_portable.py",
    "scripts/merge_train.py",
    "scripts/rsi_propose.py",
    "fractalpus/rsi/immutable_rails.py",
    "fractalpus/rsi/autopr.py",
    "fractalpus/rsi/cli.py",
    "fractalpus/rsi/loop.py",
    "fractalpus/rsi/daemon.py",
    "fractalpus/rsi/reflective_mutator.py",
    "fractalpus/rsi/ephemeral_promoter.py",
    "fractalpus/eval_firewall.py",
    "fractalpus/holdout_gate.py",
    "benchmarks/frontier_holdout_pack.json",
    "AGENTS.md",
    "fractalpus.config.json",
    ".ops/fractalpus.json",
    ".github/workflows/ci.yml",
    "contract.sha256",
    "pyproject.toml",
})

_CELLS_MOD = _bootstrap_merge_train_cells()

# Re-export all cell symbols onto the facade namespace so direct attribute access,
# ``from merge_train import ...``, ``dir(merge_train)``, and monkeypatching
# behave identically to the pre-split monolith.
for _cell_stem in [
    s for s in _CELLS_MOD.discover_cell_names(include_private=True) if s.startswith("_")
] + _CELLS_MOD.discover_cell_names(include_private=False):
    _cell_mod = _CELLS_MOD.load_cell(_cell_stem)
    for _sym_name, _sym_val in vars(_cell_mod).items():
        if _sym_name in ("__name__", "__doc__", "__package__", "__loader__", "__spec__", "__file__", "__cached__", "__builtins__", "__all__"):
            continue
        globals().setdefault(_sym_name, _sym_val)


def __getattr__(name: str) -> Any:
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


__all__ = sorted(n for n in _CELLS_MOD.list_exported_symbols() if not n.startswith("_"))

main = _CELLS_MOD.resolve_symbol("main")

if __name__ == "__main__":
    raise SystemExit(main())
