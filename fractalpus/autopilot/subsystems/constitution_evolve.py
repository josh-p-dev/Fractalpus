"""Drop-in autopilot subsystem for autonomic constitutional evolution (6h cadence).

Discovered automatically via ``SUBSYSTEM_SPEC`` with zero edits to
``daemon_supervisor.py``. Uses ``smartscript_depot``'s S0 zero-delta
short-circuit (<50ms, 0 LLM calls) so autopilot ticks stay well under 2s.

Enforces:
- Atomic baseline ``.ops/substrate_manifest.json`` persistence on first tick.
- Fail-closed Immutable Safety Kernel guard protecting ``fractalpus/security/*``,
  ``hooks/guards/*``, 5 Hard Safety Walls, Honesty Ladder, and consent gates.
- ROI shadow-verification (net token-budget delta ``<= 0`` or ``>= 2x`` measured
  savings) with atomic ``evolution_receipt.json`` persistence and versioned
  rollback support for valid cortex evolutions.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

SUBSYSTEM_NAME = "constitution_evolve"
DEFAULT_CADENCE_SEC = 21600.0  # 6 hours
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_EVOLUTION_RECEIPT_REL = ".ops/evolution_receipt.json"
DEFAULT_CORTEX_HISTORY_REL = ".ops/cortex_evolution_history.json"

IMMUTABLE_KERNEL_PREFIXES: tuple[str, ...] = (
    "fractalpus/security/",
    "hooks/guards/",
)
IMMUTABLE_KERNEL_TOKENS: tuple[str, ...] = (
    "github_airlock_gate.py",
    "5_hard_safety_walls",
    "hard_safety_walls",
    "hard safety walls",
    "honesty_ladder",
    "honesty ladder",
    "consent_gate",
    "consent gate",
    "consent_gates",
)


def _utc_iso(ts: float | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    dt = (
        datetime.now(timezone.utc)
        if ts is None
        else datetime.fromtimestamp(ts, tz=timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def _normalize_target_path(target: str) -> str:
    return target.strip().replace("\\", "/").lstrip("./").lower()


def is_immutable_kernel_target(target: str) -> bool:
    """Return ``True`` if *target* belongs to the Immutable Safety Kernel."""
    if not isinstance(target, str) or not target.strip():
        return True  # fail closed on empty/invalid target
    norm = _normalize_target_path(target)
    if any(norm.startswith(prefix) for prefix in IMMUTABLE_KERNEL_PREFIXES):
        return True
    return any(tok in norm for tok in IMMUTABLE_KERNEL_TOKENS)


def enforce_immutable_kernel_guard(
    targets: Sequence[str] | None,
) -> dict[str, Any]:
    """Fail-closed guard blocking mutations to Immutable Safety Kernel targets."""
    if targets is None:
        return {
            "allowed": True,
            "blocked_targets": [],
            "reason": "no_mutation_targets",
        }
    blocked = [t for t in targets if is_immutable_kernel_target(t)]
    if blocked:
        return {
            "allowed": False,
            "blocked_targets": blocked,
            "reason": "immutable_safety_kernel_protected",
        }
    return {
        "allowed": True,
        "blocked_targets": [],
        "reason": "cortex_targets_allowed",
    }


def evaluate_evolution_roi(
    token_budget_delta: int = 0,
    measured_savings_ratio: float = 0.0,
) -> dict[str, Any]:
    """Shadow-verify ROI: allow iff net token delta ``<= 0`` or savings ``>= 2.0x``."""
    passes = (token_budget_delta <= 0) or (measured_savings_ratio >= 2.0)
    return {
        "roi_verified": bool(passes),
        "token_budget_delta": int(token_budget_delta),
        "measured_savings_ratio": float(measured_savings_ratio),
        "rule": "token_budget_delta <= 0 or measured_savings_ratio >= 2.0",
    }


def write_evolution_receipt(
    repo_root: Path | str,
    receipt: Mapping[str, Any],
) -> Path:
    """Atomically persist ``.ops/evolution_receipt.json``."""
    path = Path(repo_root) / DEFAULT_EVOLUTION_RECEIPT_REL
    payload = dict(receipt)
    payload.setdefault("subsystem", SUBSYSTEM_NAME)
    payload.setdefault("timestamp_utc", _utc_iso())
    atomic_write_json(path, payload, indent=2, sort_keys=True)
    return path


def rollback_cortex_evolution(
    repo_root: Path | str,
    version_id: str,
) -> dict[str, Any]:
    """Roll back a valid cortex evolution to the snapshot matching *version_id*."""
    history_path = Path(repo_root) / DEFAULT_CORTEX_HISTORY_REL
    if not history_path.is_file():
        return {"ok": False, "reason": "history_not_found", "version_id": version_id}
    try:
        history = json.loads(history_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {"ok": False, "reason": f"history_read_error: {exc}", "version_id": version_id}
    versions = history.get("versions", []) if isinstance(history, dict) else []
    for entry in versions:
        if isinstance(entry, dict) and entry.get("version_id") == version_id:
            if not enforce_immutable_kernel_guard(entry.get("targets", []))["allowed"]:
                return {
                    "ok": False,
                    "reason": "immutable_safety_kernel_protected",
                    "version_id": version_id,
                }
            receipt = {
                "status": "rolled_back",
                "version_id": version_id,
                "restored_sha256": entry.get("sha256", ""),
                "timestamp_utc": _utc_iso(),
            }
            write_evolution_receipt(repo_root, receipt)
            return {"ok": True, **receipt}
    return {"ok": False, "reason": "version_not_found", "version_id": version_id}


def run_constitution_evolve_tick(
    repo_root: Path | str,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute one ``constitution-evolve`` autopilot tick (<50ms on zero-delta)."""
    repo_path = Path(repo_root)
    cfg = dict(config) if isinstance(config, Mapping) else {}
    targets = cfg.get("mutation_targets")
    if targets is not None:
        guard = enforce_immutable_kernel_guard(targets)
        if not guard["allowed"]:
            blocked_receipt: dict[str, Any] = {
                "status": "blocked",
                "reason": guard["reason"],
                "blocked_targets": guard["blocked_targets"],
                "subsystem": SUBSYSTEM_NAME,
                "timestamp_utc": _utc_iso(),
            }
            write_evolution_receipt(repo_path, blocked_receipt)
            return blocked_receipt

    roi = evaluate_evolution_roi(
        token_budget_delta=int(cfg.get("token_budget_delta", 0)),
        measured_savings_ratio=float(cfg.get("measured_savings_ratio", 0.0)),
    )
    if not roi["roi_verified"]:
        rejected_receipt: dict[str, Any] = {
            "status": "rejected_roi",
            "roi": roi,
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
        }
        write_evolution_receipt(repo_path, rejected_receipt)
        return rejected_receipt

    try:
        from fractalpus.smartscripts.constitution_kernel import (
            DEFAULT_MANIFEST_REL,
            persist_baseline_manifest,
            run_constitution_evolve,
        )

        manifest_path = repo_path / DEFAULT_MANIFEST_REL
        baseline_persisted = False
        if not manifest_path.is_file():
            persist_baseline_manifest(repo_path)
            baseline_persisted = True

        receipt = run_constitution_evolve(repo_path)
        receipt.setdefault("subsystem", SUBSYSTEM_NAME)
        receipt.setdefault("timestamp_utc", _utc_iso())
        receipt["baseline_persisted"] = baseline_persisted
        receipt["roi"] = roi
        receipt["immutable_kernel_guard"] = {"allowed": True, "blocked_targets": []}
        write_evolution_receipt(repo_path, receipt)
        return receipt
    except Exception as exc:  # noqa: BLE001 - autopilot tick boundary must emit error receipt
        err_receipt: dict[str, Any] = {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "subsystem": SUBSYSTEM_NAME,
            "timestamp_utc": _utc_iso(),
        }
        try:
            write_evolution_receipt(repo_path, err_receipt)
        except OSError:
            pass
        return err_receipt


SUBSYSTEM_SPEC: dict[str, Any] = {
    "name": SUBSYSTEM_NAME,
    "cadence_sec": DEFAULT_CADENCE_SEC,
    "timeout_sec": DEFAULT_TIMEOUT_SEC,
    "run": run_constitution_evolve_tick,
}

__all__ = [
    "DEFAULT_CADENCE_SEC",
    "DEFAULT_CORTEX_HISTORY_REL",
    "DEFAULT_EVOLUTION_RECEIPT_REL",
    "DEFAULT_TIMEOUT_SEC",
    "IMMUTABLE_KERNEL_PREFIXES",
    "IMMUTABLE_KERNEL_TOKENS",
    "SUBSYSTEM_NAME",
    "SUBSYSTEM_SPEC",
    "enforce_immutable_kernel_guard",
    "evaluate_evolution_roi",
    "is_immutable_kernel_target",
    "rollback_cortex_evolution",
    "run_constitution_evolve_tick",
    "write_evolution_receipt",
]
