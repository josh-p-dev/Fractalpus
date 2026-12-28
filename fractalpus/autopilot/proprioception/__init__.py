"""Fractalpus autopilot proprioception package.

Exports typed snapshot models and System-0 probe collection.
Does not eagerly import ``critic`` or ``reflexes``.
"""

from __future__ import annotations

from .models import (
    CriticVerdict,
    HumanCorrectionCandidate,
    LatencyStats,
    ProbeSignal,
    ProprioceptionSnapshot,
    ReflexActionReceipt,
    SeverityHint,
)
from .probes import collect_proprioception_snapshot

__all__ = [
    "CriticVerdict",
    "HumanCorrectionCandidate",
    "LatencyStats",
    "ProbeSignal",
    "ProprioceptionSnapshot",
    "ReflexActionReceipt",
    "SeverityHint",
    "collect_proprioception_snapshot",
]
