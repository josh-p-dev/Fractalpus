"""Self-registering drop-in diagnostic cells for ``fractalpus.doctor``.

Every non-underscore module in ``fractalpus.doctor_cells`` may define a
``CELL_CHECKS`` mapping of ``check_id -> callable(repo_root, ctx) -> dict``.
Cells are discovered dynamically via ``pkgutil.iter_modules`` in sorted order
under the package import lock, keeping the registry cellular and thread-safe.
"""

from __future__ import annotations

import importlib
import pkgutil
import threading
from collections.abc import Callable
from typing import Any

CheckFn = Callable[..., dict[str, Any]]

_REGISTRY_LOCK = threading.Lock()
_CELL_MODULES: tuple[str, ...] = tuple(
    sorted(
        name
        for _finder, name, ispkg in pkgutil.iter_modules(__path__)
        if not ispkg and not name.startswith("_")
    )
)


def _discover_cell_checks() -> dict[str, CheckFn]:
    registry: dict[str, CheckFn] = {}
    for mod_name in _CELL_MODULES:
        mod = importlib.import_module(f"{__name__}.{mod_name}")
        cell_checks = getattr(mod, "CELL_CHECKS", None)
        if not isinstance(cell_checks, dict):
            continue
        for cid, fn in cell_checks.items():
            if isinstance(cid, str) and callable(fn):
                registry[cid] = fn
    return registry


CELL_CHECKS: dict[str, CheckFn] = _discover_cell_checks()


def build_check_registry() -> dict[str, CheckFn]:
    """Return a fresh copy of the aggregated doctor check registry."""
    with _REGISTRY_LOCK:
        if not CELL_CHECKS:
            CELL_CHECKS.update(_discover_cell_checks())
        return dict(CELL_CHECKS)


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
