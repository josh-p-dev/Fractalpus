"""Frozen receipt schemas and JSONL emitters for routing decisions and tier outcomes."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.routing.bandit_cells.economy_models import (
    _locked_append_jsonl,
    _sha256_canonical,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class RoutingDecisionReceiptV1:
    """Frozen schema receipt for a routing decision (default policy_mode='active')."""

    schema_version: str = "1.0"
    receipt_id: str = ""
    policy_version: str = ""
    policy_mode: str = "active"
    conversation_id: str = ""
    budget_reservation_id: str = ""
    input_features: dict[str, Any] = field(default_factory=dict)
    active_gear: str = "cruise"
    jev_signals: dict[str, Any] = field(default_factory=dict)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    selected: dict[str, Any] = field(default_factory=dict)
    reason_codes: list[str] = field(default_factory=list)
    peer_sniper_enabled: bool = False
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if not self.peer_sniper_enabled:
            sel = dict(self.selected) if isinstance(self.selected, Mapping) else {}
            sel.setdefault("external_peer_sniper", False)
            object.__setattr__(self, "selected", sel)
        if not str(self.timestamp_utc or "").strip():
            object.__setattr__(self, "timestamp_utc", _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "policy_version": self.policy_version,
            "policy_mode": self.policy_mode,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "input_features": dict(self.input_features),
            "active_gear": self.active_gear,
            "jev_signals": dict(self.jev_signals),
            "candidates": [dict(c) for c in self.candidates],
            "selected": dict(self.selected),
            "reason_codes": list(self.reason_codes),
            "peer_sniper_enabled": bool(self.peer_sniper_enabled),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


@dataclass(frozen=True)
class TierOutcomeLedgerEntryV1:
    """Frozen schema entry for a routing tier outcome."""

    schema_version: str = "1.0"
    entry_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    budget_reservation_id: str = ""
    pr_number: int | None = None
    commit_sha: str = ""
    policy_version: str = ""
    active_gear: str = "cruise"
    model: str = ""
    level: str = ""
    role: str = ""
    risk_tier: str = "R1"
    modality: str = "cli_api"
    first_pass_ci: bool = False
    rework_rounds: int = 0
    merged: bool = False
    rolled_back: bool = False
    colmad_passed: bool = False
    holdout_passed: bool = False
    token_estimate: int = 0
    wall_seconds: float = 0.0
    actual_usd: float = 0.0
    cost_per_merged_pr_usd: float = 0.0
    context_vector: tuple[float, ...] = ()
    reward_scalar: float = 0.0
    outcome_verified: bool = False
    timestamp_utc: str = ""

    def __post_init__(self) -> None:
        if not str(self.timestamp_utc or "").strip():
            object.__setattr__(self, "timestamp_utc", _utc_now_iso())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "entry_id": self.entry_id,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "conversation_id": self.conversation_id,
            "budget_reservation_id": self.budget_reservation_id,
            "pr_number": self.pr_number,
            "commit_sha": self.commit_sha,
            "policy_version": self.policy_version,
            "active_gear": self.active_gear,
            "model": self.model,
            "level": self.level,
            "role": self.role,
            "risk_tier": self.risk_tier,
            "modality": self.modality,
            "first_pass_ci": bool(self.first_pass_ci),
            "rework_rounds": int(self.rework_rounds),
            "merged": bool(self.merged),
            "rolled_back": bool(self.rolled_back),
            "colmad_passed": bool(self.colmad_passed),
            "holdout_passed": bool(self.holdout_passed),
            "token_estimate": int(self.token_estimate),
            "wall_seconds": float(self.wall_seconds),
            "actual_usd": float(self.actual_usd),
            "cost_per_merged_pr_usd": float(self.cost_per_merged_pr_usd),
            "context_vector": [float(v) for v in self.context_vector],
            "reward_scalar": float(self.reward_scalar),
            "outcome_verified": bool(self.outcome_verified),
        }

    def content_sha256(self) -> str:
        return _sha256_canonical(self.to_dict())


def emit_routing_decision_receipt(path: str | Path, receipt: RoutingDecisionReceiptV1) -> dict[str, Any]:
    payload = receipt.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload


def emit_tier_outcome_entry(path: str | Path, entry: TierOutcomeLedgerEntryV1) -> dict[str, Any]:
    payload = entry.to_dict()
    _locked_append_jsonl(Path(path), payload)
    return payload
