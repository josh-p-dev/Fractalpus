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

from fractalpus.smartscripts.cerebellum_cells import trajectory as _trajectory_cells

_EXPORTS = _trajectory_cells.collect_all_exports()
globals().update(_EXPORTS)

__all__ = list(_trajectory_cells.__all__)
