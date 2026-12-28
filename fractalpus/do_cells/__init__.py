"""Drop-in discovery protocol for Fractalpus DO router cells."""

from __future__ import annotations

import importlib
import importlib.util
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

VALID_PHASES: frozenset[str] = frozenset(
    {"pre_route", "route", "post_route", "stage", "guard"}
)

_LAST_DISCOVERY_ERRORS: list[dict[str, str]] = []


def last_discovery_errors() -> list[dict[str, str]]:
    """Return a copy of errors recorded during the latest default discovery."""
    return [dict(err) for err in _LAST_DISCOVERY_ERRORS]


def _load_cell_module(path: Path, is_default_dir: bool) -> Any:
    """Import a cell module from the default package dir or a custom directory."""
    stem = path.stem
    if is_default_dir:
        return importlib.import_module(f"{__name__}.{stem}")

    unique_name = f"_fractalpus_do_cell_{abs(hash(str(path.resolve())))}_{stem}"
    spec = importlib.util.spec_from_file_location(unique_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def discover_cells(
    phase: str | None = None,
    *,
    cells_dir: Path | None = None,
    record_errors: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Discover and return valid DO router cells sorted by (priority, name).

    Scans ``cells_dir`` (defaulting to this package directory) for ``*.py``
    files whose names do not start with ``_``. Modules that fail to import or
    lack a dict ``CELL_META`` / callable ``handle`` are skipped gracefully.
    """
    default_dir = Path(__file__).resolve().parent
    target_dir = Path(cells_dir).resolve() if cells_dir is not None else default_dir
    is_default_dir = target_dir == default_dir

    errors: list[dict[str, str]] = []
    cells: list[dict[str, Any]] = []

    if not target_dir.is_dir():
        msg = f"Cells directory does not exist: {target_dir}"
        logger.warning(msg)
        errors.append({"module": str(target_dir), "error": msg})
    else:
        for py_file in sorted(target_dir.glob("*.py")):
            stem = py_file.stem
            if stem.startswith("_"):
                continue
            try:
                mod = _load_cell_module(py_file, is_default_dir)
            except Exception as exc:  # noqa: BLE001 - tolerate broken optional cells
                logger.warning("Failed to load DO cell %s: %s", stem, exc)
                errors.append({"module": stem, "error": str(exc)})
                continue

            meta = getattr(mod, "CELL_META", None)
            handle_fn = getattr(mod, "handle", None)
            if not isinstance(meta, dict) or not callable(handle_fn):
                continue

            cell_phase = meta.get("phase")
            if phase is not None and cell_phase != phase:
                continue

            name = str(meta.get("name", stem))
            try:
                priority = int(meta.get("priority", 100))
            except (TypeError, ValueError):
                priority = 100

            cells.append(
                {
                    "name": name,
                    "phase": str(cell_phase) if cell_phase is not None else "",
                    "priority": priority,
                    "module": mod,
                    "handle": handle_fn,
                    "meta": dict(meta),
                }
            )

    if is_default_dir:
        _LAST_DISCOVERY_ERRORS.clear()
        _LAST_DISCOVERY_ERRORS.extend(errors)

    if record_errors is not None:
        record_errors.extend(errors)

    cells.sort(key=lambda c: (c["priority"], c["name"]))
    return cells


__all__ = ["VALID_PHASES", "discover_cells", "last_discovery_errors"]
