"""Executable epistemic verification organs (C5 Arrival Tablets & Null-Work Probe).

Pure Python 3.10+ stdlib namespace exporting deterministic, fast Turn-0 / pre-PR
falsification tablets and the live Null-Work Counterexample Gate.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.epistemic.arrival_tablets import (
        ArrivalTablet,
        FalsificationDiff,
        TabletSuiteReport,
        TabletVerdict,
        default_arrival_tablets,
        run_arrival_tablets,
    )
    from fractalpus.epistemic.null_work_probe import (
        probe_custom_runtime,
        run_null_work_probe,
    )

_ARRIVAL_EXPORTS = frozenset(
    {
        "ArrivalTablet",
        "FalsificationDiff",
        "TabletSuiteReport",
        "TabletVerdict",
        "default_arrival_tablets",
        "run_arrival_tablets",
    }
)
_NULL_WORK_EXPORTS = frozenset({"probe_custom_runtime", "run_null_work_probe"})

__all__ = [
    "ArrivalTablet",
    "FalsificationDiff",
    "TabletSuiteReport",
    "TabletVerdict",
    "default_arrival_tablets",
    "probe_custom_runtime",
    "run_arrival_tablets",
    "run_null_work_probe",
]


def __getattr__(name: str) -> Any:
    if name in _ARRIVAL_EXPORTS:
        from fractalpus.epistemic import arrival_tablets

        return getattr(arrival_tablets, name)
    if name in _NULL_WORK_EXPORTS:
        from fractalpus.epistemic import null_work_probe

        return getattr(null_work_probe, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
