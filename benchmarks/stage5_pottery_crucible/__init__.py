"""Stage 5 Blind Unfamiliar-Mission Crucible ("Pottery Cooperative Crate Exchange", #2722).

Provides:
- ``pottery_repo``: Zero-hint unfamiliar brownfield repository generator, Wave 1 & Wave 2
  prompts, and independent hidden deterministic pytest oracles.
- ``agent_loop``: Live LLM tool-calling harness backed by ``OpenRouterClient``
  (``deepseek/deepseek-v4.1-flash-1214``), ``BudgetLedger``, Day-0 awakening,
  ``<4KB`` Arrival Tablets, ``$0`` SmartScripts, Blood S0 gate, and hosted ``jev-1.16.0``.
- ``crucible``: 2-Wave, 4-Arm intergenerational transfer orchestrator, 6 conjunctive
  criteria (C1..C6), 12 quantitative thresholds (T01..T12), blind Astra judge hook,
  and public-hygiene-redacted Markdown/JSON report generation.
"""

from __future__ import annotations

from benchmarks.stage5_pottery_crucible.pottery_repo import (
    WAVE1_PROMPT,
    WAVE2_PROMPT,
    ZERO_HINT_FORBIDDEN_TERMS,
    create_pottery_repo,
    run_wave1_oracle,
    run_wave2_oracle,
    verify_zero_hint_purity,
)

__all__ = [
    "WAVE1_PROMPT",
    "WAVE2_PROMPT",
    "ZERO_HINT_FORBIDDEN_TERMS",
    "create_pottery_repo",
    "run_wave1_oracle",
    "run_wave2_oracle",
    "verify_zero_hint_purity",
]
