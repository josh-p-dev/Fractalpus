"""Cellular SmartScript nozzle discovery and re-exports."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType

from .verify_slice import run_verify_slice, verify_receipt_signature


def discover_nozzles() -> dict[str, ModuleType]:
    """Dynamically discover nozzle modules in this package.

    Scans ``*.py`` siblings in sorted order, skips ``_*.py`` files, imports
    each module via ``importlib.import_module``, and registers modules that
    define a non-empty string ``NOZZLE_CLI_NAME``.
    """
    nozzles: dict[str, ModuleType] = {}
    pkg_dir = Path(__file__).parent
    for path in sorted(pkg_dir.glob("*.py")):
        if path.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__name__}.{path.stem}")
        cli_name = getattr(module, "NOZZLE_CLI_NAME", None)
        if not isinstance(cli_name, str) or not cli_name.strip():
            continue
        nozzles[cli_name.strip()] = module
    return nozzles


def list_nozzle_specs() -> list[dict[str, str]]:
    """Return sorted metadata dicts for all discovered nozzle modules."""
    specs: list[dict[str, str]] = []
    for cli_name, mod in sorted(discover_nozzles().items()):
        specs.append(
            {
                "id": str(getattr(mod, "NOZZLE_ID", "")),
                "cli_name": cli_name,
                "summary": str(getattr(mod, "NOZZLE_SUMMARY", "")),
                "module": mod.__name__,
            }
        )
    return specs


__all__ = [
    "discover_nozzles",
    "list_nozzle_specs",
    "run_verify_slice",
    "verify_receipt_signature",
]
