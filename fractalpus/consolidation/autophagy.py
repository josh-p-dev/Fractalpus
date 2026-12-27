"""Layer 4 Sleep Autophagy: autonomic anti-fossilization immune reflex.

Thin dynamic compatibility facade for ``fractalpus.consolidation.autophagy``.
All implementation lives in sibling cells under
``fractalpus/consolidation/autophagy_cells/``. Symbols (public and ``_``-prefixed
helpers, plus imported dependencies) are discovered and bound dynamically with
no hardcoded symbol registries.
"""

from __future__ import annotations

import importlib
import importlib.util
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

_CELLS_PKG_NAME = "fractalpus.consolidation.autophagy_cells"
_CELLS_DIR = Path(__file__).resolve().parent / "autophagy_cells"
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
    "_f",
    "get_facade_module",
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
    from . import autophagy_cells as _CELLS_MOD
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

__all__ = [
    "ACTIVE_LOW_EFFECT_TAG",
    "BORAX_SHELFWARE_TAG",
    "DEFAULT_AUTOPHAGY_TTL_DAYS",
    "DEFAULT_AUTOPHAGY_TTL_WAVES",
    "DEFAULT_MIN_FAIR_EVAL_INVOCATIONS",
    "DEFAULT_REPORT_RELPATH",
    "INTEGRATION_GAP_TAG",
    "PREVENTION_GUARD_ORGAN_IDS",
    "SCHEMA_VERSION",
    "UNREALIZED_POTENTIAL_TAG",
    "build_entropy_reaper_pr_plan",
    "detect_borax_shelfware_organs",
    "detect_cement_tests",
    "detect_stagnant_overlays_and_organs",
    "emit_graveyard_antibodies",
    "extract_wave_id",
    "has_observed_benefit",
    "is_prevention_guard",
    "main",
    "run_autophagy_sweep",
    "scan_ssot_literal_drift",
]


def __getattr__(name: str) -> Any:
    """PEP 562 dynamic attribute resolution delegated to ``autophagy_cells``."""
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    """Return sorted module globals combined with dynamically exported symbols."""
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


if __name__ == "__main__":
    sys.exit(main())  # type: ignore[name-defined]
