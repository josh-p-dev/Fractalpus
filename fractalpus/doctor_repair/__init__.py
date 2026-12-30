"""Fractalpus autonomous self-repair engine (``fractalpus doctor --fix``)."""

from __future__ import annotations

from fractalpus.doctor_repair.engine import run_self_repair
from fractalpus.doctor_repair.models import (
    FaultFinding,
    RepairAction,
    RepairReceipt,
    SafetySkip,
)

__all__ = [
    "FaultFinding",
    "RepairAction",
    "RepairReceipt",
    "SafetySkip",
    "run_self_repair",
]
