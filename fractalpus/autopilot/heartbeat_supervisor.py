"""Thin dynamic compatibility facade for ``fractalpus.autopilot.heartbeat_supervisor``.

Pure Python 3.10+ stdlib-first (``python -I`` and ``PYTHONPATH=""`` compatible,
zero ``sys.path`` mutations). All implementation lives in sibling cells under
``fractalpus/autopilot/heartbeat_cells/``. Symbols are discovered dynamically
from the cell modules.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

from fractalpus.autopilot.tick_latency_guard import (
    TickExecutionResult,
    TickLatencyGuard,
)

_CELLS_PKG_NAME = "fractalpus.autopilot.heartbeat_cells"
_CELLS_DIR = Path(__file__).resolve().parent / "heartbeat_cells"
_CELLS_INIT = _CELLS_DIR / "__init__.py"

_SKIP_ATTRS: frozenset[str] = frozenset({
    "__name__",
    "__doc__",
    "__package__",
    "__loader__",
    "__spec__",
    "__file__",
    "__cached__",
    "__builtins__",
    "__all__",
})


def _load_local_package(name: str, init: Path) -> ModuleType:
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, init)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return mod


def _bootstrap_cells_package() -> ModuleType:
    """Resolve absolute cell dependencies from the checkout during direct execution."""
    _load_local_package("fractalpus", _CELLS_DIR.parents[1] / "__init__.py")
    try:
        return importlib.import_module(_CELLS_PKG_NAME)
    except ModuleNotFoundError as exc:
        # An already imported distribution may predate the sibling cells.
        if exc.name != _CELLS_PKG_NAME or not _CELLS_INIT.is_file():
            raise
        return _load_local_package(_CELLS_PKG_NAME, _CELLS_INIT)


try:
    from . import heartbeat_cells as _CELLS_MOD
except ImportError:
    _CELLS_MOD = _bootstrap_cells_package()

_CELLS_MOD.set_facade_module(sys.modules.get(__name__))


def _bind_cell_symbols() -> None:
    """Load all sibling cells (private first) and bind non-dunder symbols."""
    all_stems = _CELLS_MOD.discover_cell_names(include_private=True)
    ordered_stems = [s for s in all_stems if s.startswith("_")] + [
        s for s in all_stems if not s.startswith("_")
    ]
    g = globals()
    for _stem in ordered_stems:
        _cell = _CELLS_MOD.load_cell(_stem)
        for _attr, _val in vars(_cell).items():
            if _attr in _SKIP_ATTRS or (_attr.startswith("__") and _attr.endswith("__")):
                continue
            g.setdefault(_attr, _val)


_bind_cell_symbols()

# Preserve the monolith's wildcard surface, excluding new cell/bootstrap helpers.
__all__ = sorted(  # noqa: PLE0605
    name for name in globals()
    if not name.startswith("_")
    and name not in {"ModuleType", "get_facade_module", "importlib"}
)


def run_guarded_fast_tick(
    subsystem: str,
    payload: dict[str, Any],
    *,
    guard: TickLatencyGuard | None = None,
    prefer_native: bool = True,
    binary_path: str | Path | None = None,
) -> TickExecutionResult:
    """Execute a Blood S0 fast-tick prefilter under ``TickLatencyGuard``."""
    active_guard = guard if guard is not None else TickLatencyGuard()
    return active_guard.run_fast_prefilter(
        subsystem,
        payload,
        prefer_native=prefer_native,
        binary_path=binary_path,
    )


def __getattr__(name: str) -> Any:
    """PEP 562 dynamic attribute resolution delegated to ``heartbeat_cells``."""
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    """Return sorted module globals combined with dynamically exported symbols."""
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))
