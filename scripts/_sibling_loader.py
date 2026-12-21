"""Canonical zero-dependency helper for loading sibling Python modules."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType


def load_sibling_module(
    module_name: str,
    *,
    base_dir: Path | str | None = None,
    cache_name: str | None = None,
) -> ModuleType:
    """Load a sibling ``.py`` module by name with rollback on execution failure.

    Parameters
    ----------
    module_name:
        Stem of the ``.py`` file to load (without the ``.py`` extension).
    base_dir:
        Directory containing the module file. Defaults to the directory of
        this helper (``scripts/``).
    cache_name:
        Optional ``sys.modules`` key to register the module under. Defaults to
        ``module_name``.
    """
    key = cache_name or module_name
    existing = sys.modules.get(key)
    if existing is not None:
        return existing

    directory = Path(base_dir) if base_dir is not None else Path(__file__).resolve().parent
    target = directory / f"{module_name}.py"
    if not target.is_file():
        raise ImportError(f"Could not load sibling module {module_name} from {target}")
    spec = importlib.util.spec_from_file_location(key, target)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load sibling module {module_name} from {target}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[key] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(key, None)
        raise
    return module


def try_load_sibling_module(
    module_name: str,
    *,
    base_dir: Path | str | None = None,
    cache_name: str | None = None,
) -> ModuleType | None:
    """Load a sibling module, returning ``None`` if loading or import fails."""
    try:
        return load_sibling_module(
            module_name,
            base_dir=base_dir,
            cache_name=cache_name,
        )
    except Exception:
        return None


__all__ = ["load_sibling_module", "try_load_sibling_module"]
