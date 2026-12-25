"""Backward-compatible thin facade for `fractalpus.supervisor`."""
from __future__ import annotations

import importlib.util
import pathlib
import sys
from typing import Any

_REPO_ROOT_PATH = pathlib.Path(__file__).resolve().parent.parent


def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = pathlib.Path(__file__).resolve().parent / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return mod


_load_sibling_module = _load_sibling_loader().load_sibling_module


def _load_supervisor_package() -> Any:
    """Load `fractalpus.supervisor` package from the local repo without mutating `sys.path`."""
    import types

    pkg_root = _REPO_ROOT_PATH / "fractalpus"
    sup_dir = pkg_root / "supervisor"
    sup_init = sup_dir / "__init__.py"

    if "fractalpus" not in sys.modules:
        fp_pkg = types.ModuleType("fractalpus")
        fp_pkg.__path__ = [str(pkg_root)]
        fp_init = pkg_root / "__init__.py"
        if fp_init.is_file():
            fp_pkg.__file__ = str(fp_init)
        sys.modules["fractalpus"] = fp_pkg

    existing = sys.modules.get("fractalpus.supervisor")
    if existing is not None:
        return existing

    spec = importlib.util.spec_from_file_location(
        "fractalpus.supervisor",
        sup_init,
        submodule_search_locations=[str(sup_dir)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load fractalpus.supervisor from {sup_init}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus.supervisor"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("fractalpus.supervisor", None)
        raise
    return mod


try:
    import fractalpus.supervisor as _sup
except ImportError:
    _sup = _load_supervisor_package()

__all__ = list(_sup.__all__)

for _name in dir(_sup):
    if _name.startswith("__") and _name.endswith("__"):
        continue
    globals()[_name] = getattr(_sup, _name)

del _name
