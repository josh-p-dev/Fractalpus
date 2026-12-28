"""Forced Metacognition Gravity-Well Engine (REV-82).

Intercepts impulse drift (repeated symptom edits, standing-order bypasses,
repeated ad-hoc loops, and unverified delivery impulses) at the exact moment
of impulse using:

- S0 deterministic structural detection (``impulse_sensor.py``)
- S1 3-outcome evaluation (``PASS`` -> ``hold``, ``FAIL`` -> ``act``,
  ``CANNOT_TELL`` -> ``escalate``) + optional S2 critique (``gravity_well.py``)
- SS-31 intervention-aware telemetry closure (``intervention_bridge.py``)
"""

from __future__ import annotations

from fractalpus.metacognition.gravity_well import (
    VALID_PIVOT_DECISIONS,
    GravityWellChallengeV1,
    GravityWellDecision,
    GravityWellEngine,
    evaluate_impulse_hook,
)
from fractalpus.metacognition.impulse_sensor import (
    IMPULSE_KINDS,
    ImpulseContext,
    ImpulseSignal,
    OrganSpec,
    PlanStep,
    StandingOrder,
    ToolEvent,
    detect_impulses,
)
from fractalpus.metacognition.intervention_bridge import (
    DEFAULT_INTERVENTION_LOG_REL_PATH,
    InterventionBridge,
    InterventionRecord,
)

__all__ = [
    "DEFAULT_INTERVENTION_LOG_REL_PATH",
    "IMPULSE_KINDS",
    "VALID_PIVOT_DECISIONS",
    "GravityWellChallengeV1",
    "GravityWellDecision",
    "GravityWellEngine",
    "ImpulseContext",
    "ImpulseSignal",
    "InterventionBridge",
    "InterventionRecord",
    "OrganSpec",
    "PlanStep",
    "StandingOrder",
    "ToolEvent",
    "detect_impulses",
    "evaluate_impulse_hook",
]
