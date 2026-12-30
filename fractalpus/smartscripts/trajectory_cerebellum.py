"""Procedural Cerebellum — backward-compatible dynamic facade.

All implementations live in modular cells under
``fractalpus.smartscripts.cerebellum_cells.trajectory``. This facade dynamically
re-exports the full public API and internal monkeypatchable seam helpers so
existing imports and ``monkeypatch.setattr`` hooks continue to work unchanged.

Honesty Ladder:
- Compiled steady-state playbooks execute locally at $0 token cost
  (``tokens_used == 0``, ``estimated_cost_usd == 0.0``,
  ``execution_tier == "local_deterministic_smartscript"``) targeting ``<50ms`` SLA.
- Drift escalation invokes a pluggable resolver supporting the hosted Jev
  Vision API (``resolver_kind == "hosted_api"``, TypeSafe Std 2027 hosted
  pricing imported from ``fractalpus.budget.ledger``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.cerebellum_cells import trajectory as _trajectory_cells
from fractalpus.smartscripts.graduation_pipeline import (
    CrystallizationReceipt,  # noqa: F401
    CrystallizationReport,
    LiveTrajectory,
    ScrubReport,  # noqa: F401
    compute_trajectory_sha256,  # noqa: F401
    crystallize_live_trajectories,
    normalize_trajectory_steps,  # noqa: F401
    scrub_trajectory_steps,  # noqa: F401
    scrub_trajectory_text,  # noqa: F401
    verify_zero_leaks,  # noqa: F401
)

_EXPORTS = _trajectory_cells.collect_all_exports()
globals().update(_EXPORTS)


def crystallize_cerebellum_workflows(
    trajectories: Sequence[LiveTrajectory | Mapping[str, Any]],
    *,
    store_dir: Path | str,
    repo_root: Path | str,
    ledger_path: Path | str | None = None,
    min_occurrences: int = 2,
    min_steps: int = 2,
    shadow_cwd: Path | str | None = None,
    timeout_sec: float = 30.0,
    shadow_verifier: Callable[..., Any] | None = None,
) -> CrystallizationReport:
    """Facade entrypoint for autonomous end-to-end workflow crystallization."""
    return crystallize_live_trajectories(
        trajectories,
        store_dir=store_dir,
        repo_root=repo_root,
        ledger_path=ledger_path,
        min_occurrences=min_occurrences,
        min_steps=min_steps,
        shadow_cwd=shadow_cwd,
        timeout_sec=timeout_sec,
        shadow_verifier=shadow_verifier,
    )


_CRYSTALLIZATION_EXPORTS: tuple[str, ...] = (
    "CrystallizationReceipt",
    "CrystallizationReport",
    "LiveTrajectory",
    "ScrubReport",
    "compute_trajectory_sha256",
    "crystallize_cerebellum_workflows",
    "crystallize_live_trajectories",
    "normalize_trajectory_steps",
    "scrub_trajectory_steps",
    "scrub_trajectory_text",
    "verify_zero_leaks",
)

__all__ = list(dict.fromkeys([*_trajectory_cells.__all__, *_CRYSTALLIZATION_EXPORTS]))
