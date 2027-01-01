"""Live stress crucibles for Fractalpus multi-project orchestration."""

from __future__ import annotations

from typing import Any

__all__ = [
    "run_federated_depot_pqc_crucible",
    "run_multi_project_stress_crucible",
    "run_smoke_crucible",
]


def __getattr__(name: str) -> Any:
    if name == "run_federated_depot_pqc_crucible":
        from fractalpus.crucibles.federated_depot_pqc_crucible import (
            run_federated_depot_pqc_crucible,
        )

        return run_federated_depot_pqc_crucible
    if name == "run_multi_project_stress_crucible":
        from fractalpus.crucibles.multi_project_stress import (
            run_multi_project_stress_crucible,
        )

        return run_multi_project_stress_crucible
    if name == "run_smoke_crucible":
        from fractalpus.crucibles.ghost_hands_3os_smoke import (
            run_smoke_crucible,
        )

        return run_smoke_crucible
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
