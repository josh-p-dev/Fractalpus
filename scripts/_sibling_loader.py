"""Canonical zero-dependency helper for loading sibling Python modules."""

from __future__ import annotations

import importlib.util
import sys
import threading
from pathlib import Path
from types import ModuleType

# Share the per-key lock registry process-wide so concurrent callers that loaded
# this helper under different sys.modules aliases (e.g. "_sibling_loader" vs.
# "scripts._sibling_loader") still synchronize on the exact same RLock per key.
_LOCK_REGISTRY: tuple[threading.Lock, dict[str, threading.RLock]] = (
    sys.__dict__.setdefault(
        "_fractalpus_sibling_loader_lock_registry",
        (threading.Lock(), {}),
    )
)
_LOCK_REGISTRY_GUARD: threading.Lock = _LOCK_REGISTRY[0]
_KEY_LOCKS: dict[str, threading.RLock] = _LOCK_REGISTRY[1]


def _get_key_lock(key: str) -> threading.RLock:
    """Return the process-wide re-entrant lock guarding ``sys.modules[key]``."""
    with _LOCK_REGISTRY_GUARD:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _KEY_LOCKS[key] = lock
        return lock


def load_sibling_module(
    module_name: str,
    *,
    base_dir: Path | str | None = None,
    cache_name: str | None = None,
) -> ModuleType:
    """Load a sibling ``.py`` module by name with rollback on execution failure.

    Synchronizes concurrent loads per ``sys.modules`` key with a re-entrant lock
    so peer threads never observe a half-initialized module during
    ``exec_module()``, while same-thread re-entrant sibling imports do not
    deadlock.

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
    key_lock = _get_key_lock(key)
    with key_lock:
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
