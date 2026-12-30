"""Fractalpus autonomous self-repair engine and crash-safe transactional storage utilities."""

from __future__ import annotations

from fractalpus.doctor_repair.atomic_durability import (
    SHADOW_SUFFIX,
    atomic_write_durable,
    checkpoint_sqlite_wal,
    configure_sqlite_durable,
    flush_dir_durable,
    flush_file_durable,
    get_shadow_path,
    is_nul_corrupted,
    repair_nul_corruptions,
    scan_nul_corruptions,
)
from fractalpus.doctor_repair.engine import run_self_repair
from fractalpus.doctor_repair.models import (
    FaultFinding,
    RepairAction,
    RepairReceipt,
    SafetySkip,
)

__all__ = [
    "SHADOW_SUFFIX",
    "FaultFinding",
    "RepairAction",
    "RepairReceipt",
    "SafetySkip",
    "atomic_write_durable",
    "checkpoint_sqlite_wal",
    "configure_sqlite_durable",
    "flush_dir_durable",
    "flush_file_durable",
    "get_shadow_path",
    "is_nul_corrupted",
    "repair_nul_corruptions",
    "run_self_repair",
    "scan_nul_corruptions",
]
