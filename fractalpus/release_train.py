"""Thin backwards-compatible facade delegating to ``fractalpus.release_train.compat_shim``.

This module exists to preserve legacy import surfaces while eliminating the
shadowed god-file from ``fractalpus/release_train.py``.

When ``fractalpus.release_train`` is imported as a package, its ``__init__.py``
executes this file via ``importlib.util.spec_from_file_location`` before the
package itself is fully initialized.  Loading ``compat_shim.py`` directly by
path avoids any circular package re-entry hazard.
"""

from __future__ import annotations

import importlib.util as _importlib_util
import sys as _sys
from pathlib import Path as _Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fractalpus.release_train import compat_shim as _compat_shim_type  # noqa: F401, PLW0406

_SHIM_NAME = "fractalpus.release_train.compat_shim"
_SHIM_PATH = _Path(__file__).resolve().parent / "release_train" / "compat_shim.py"


def _load_compat_shim():
    existing = _sys.modules.get(_SHIM_NAME)
    if existing is not None:
        return existing
    pkg = _sys.modules.get("fractalpus.release_train")
    if pkg is not None and getattr(pkg, "__file__", None) and hasattr(pkg, "__path__"):
        import fractalpus.release_train.compat_shim as _cs

        return _cs
    spec = _importlib_util.spec_from_file_location(_SHIM_NAME, _SHIM_PATH)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load compat shim from {_SHIM_PATH}")
    mod = _importlib_util.module_from_spec(spec)
    _sys.modules[_SHIM_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


_COMPAT_SHIM = _load_compat_shim()

for _attr in dir(_COMPAT_SHIM):
    if not (_attr.startswith("__") and _attr.endswith("__")):
        globals()[_attr] = getattr(_COMPAT_SHIM, _attr)

if hasattr(_COMPAT_SHIM, "__all__"):
    __all__ = list(_COMPAT_SHIM.__all__)
else:
    __all__ = [name for name in dir(_COMPAT_SHIM) if not name.startswith("_")]

if __name__ == "__main__":
    raise SystemExit(main())  # type: ignore[name-defined]  # noqa: F821
