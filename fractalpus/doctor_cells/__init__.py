"""Self-registering drop-in diagnostic cells for ``fractalpus.doctor``.

Every non-underscore module in ``fractalpus.doctor_cells`` may define a
``CELL_CHECKS`` mapping of ``check_id -> callable(repo_root, ctx) -> dict``.
Cells are discovered lazily and dynamically via ``pkgutil.iter_modules`` in
sorted order under the package import lock, keeping the registry cellular,
thread-safe, and zero-overhead when importing leaf helpers such as ``_common``.
"""

from __future__ import annotations

import importlib
import pkgutil
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.doctor_cells.auto_remediation_engine import (
        ARCHIVE_DIR_NAME,
        SUPPORTED_FINDING_KINDS,
        RemediationAction,
        RemediationFinding,
        RemediationPlan,
        RemediationReceipt,
        execute_remediation_plan,
        plan_remediations,
        remediate_findings,
        rollback_remediation,
    )

CheckFn = Callable[..., dict[str, Any]]

_REGISTRY_LOCK = threading.Lock()
_CELL_MODULES: tuple[str, ...] | None = None
_CELL_CHECKS_CACHE: dict[str, CheckFn] | None = None

_AUTO_REMEDIATION_EXPORTS: frozenset[str] = frozenset(
    {
        "ARCHIVE_DIR_NAME",
        "SUPPORTED_FINDING_KINDS",
        "RemediationAction",
        "RemediationFinding",
        "RemediationPlan",
        "RemediationReceipt",
        "execute_remediation_plan",
        "plan_remediations",
        "remediate_findings",
        "rollback_remediation",
    }
)


def _get_cell_modules() -> tuple[str, ...]:
    global _CELL_MODULES
    if _CELL_MODULES is None:
        _CELL_MODULES = tuple(
            sorted(
                name
                for _finder, name, ispkg in pkgutil.iter_modules(__path__)
                if not ispkg and not name.startswith("_")
            )
        )
    return _CELL_MODULES


def _discover_cell_checks() -> dict[str, CheckFn]:
    registry: dict[str, CheckFn] = {}
    for mod_name in _get_cell_modules():
        mod = importlib.import_module(f"{__name__}.{mod_name}")
        cell_checks = getattr(mod, "CELL_CHECKS", None)
        if not isinstance(cell_checks, dict):
            continue
        for cid, fn in cell_checks.items():
            if isinstance(cid, str) and callable(fn):
                registry[cid] = fn
    return registry


def _ensure_cell_checks() -> dict[str, CheckFn]:
    global _CELL_CHECKS_CACHE
    with _REGISTRY_LOCK:
        if _CELL_CHECKS_CACHE is None:
            _CELL_CHECKS_CACHE = _discover_cell_checks()
        elif not _CELL_CHECKS_CACHE:
            _CELL_CHECKS_CACHE.update(_discover_cell_checks())
        globals()["CELL_CHECKS"] = _CELL_CHECKS_CACHE
        return _CELL_CHECKS_CACHE


def build_check_registry() -> dict[str, CheckFn]:
    """Return a fresh copy of the aggregated doctor check registry."""
    return dict(_ensure_cell_checks())


def __getattr__(name: str) -> Any:
    if name == "CELL_CHECKS":
        return _ensure_cell_checks()
    if name in _AUTO_REMEDIATION_EXPORTS:
        mod = importlib.import_module(f"{__name__}.auto_remediation_engine")
        value = getattr(mod, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))


__all__ = [
    "ARCHIVE_DIR_NAME",
    "CELL_CHECKS",
    "SUPPORTED_FINDING_KINDS",
    "RemediationAction",
    "RemediationFinding",
    "RemediationPlan",
    "RemediationReceipt",
    "build_check_registry",
    "execute_remediation_plan",
    "plan_remediations",
    "remediate_findings",
    "rollback_remediation",
]
