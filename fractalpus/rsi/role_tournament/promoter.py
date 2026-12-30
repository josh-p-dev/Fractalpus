"""Promotion, rollback, and receipt emission for role-prompt tournaments.

Pure Python 3.10+ stdlib with fail-open ledger emission to
``fractalpus.octopus_ledger.emitter.record_organ_activation``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .evalue_bai import (
    DEFAULT_ALPHA,
    DEFAULT_REGRESSION_MARGIN,
    evaluate_challenger_evalue,
    evaluate_regression_evalue,
    load_ledger_outcomes,
)
from .variants import (
    append_receipt_jsonl,
    get_active_variant,
    list_variants,
    load_state,
    pop_previous_variant,
    set_active_variant,
)

SCHEMA_VERSION = "RoleTournamentReceiptV1"
ORGAN_ID = "fractalpus.rsi.role_tournament"
VALID_PROVENANCES = ("live_execution", "dry_run", "synthetic_test")


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _validate_provenance(provenance: str) -> str:
    if provenance not in VALID_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {VALID_PROVENANCES}"
        )
    return provenance


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class RoleTournamentReceiptV1:
    """Immutable audit receipt for a role-tournament promotion or rollback."""

    schema_version: str
    receipt_id: str
    timestamp_utc: str
    role: str
    action: str
    incumbent_variant_id: str
    challenger_variant_id: str
    active_variant_id: str
    e_value: float
    threshold: float
    alpha: float
    samples_incumbent: int
    samples_challenger: int
    metrics_before: dict[str, Any]
    metrics_after: dict[str, Any]
    reason: str
    sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "role": self.role,
            "action": self.action,
            "incumbent_variant_id": self.incumbent_variant_id,
            "challenger_variant_id": self.challenger_variant_id,
            "active_variant_id": self.active_variant_id,
            "e_value": self.e_value,
            "threshold": self.threshold,
            "alpha": self.alpha,
            "samples_incumbent": self.samples_incumbent,
            "samples_challenger": self.samples_challenger,
            "metrics_before": dict(self.metrics_before),
            "metrics_after": dict(self.metrics_after),
            "reason": self.reason,
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleTournamentReceiptV1:
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            receipt_id=str(data["receipt_id"]),
            timestamp_utc=str(data["timestamp_utc"]),
            role=str(data["role"]),
            action=str(data["action"]),
            incumbent_variant_id=str(data["incumbent_variant_id"]),
            challenger_variant_id=str(data["challenger_variant_id"]),
            active_variant_id=str(data["active_variant_id"]),
            e_value=float(data["e_value"]),
            threshold=float(data["threshold"]),
            alpha=float(data["alpha"]),
            samples_incumbent=int(data["samples_incumbent"]),
            samples_challenger=int(data["samples_challenger"]),
            metrics_before=dict(data.get("metrics_before", {})),
            metrics_after=dict(data.get("metrics_after", {})),
            reason=str(data.get("reason", "")),
            sha256=str(data["sha256"]),
        )


def _build_receipt(
    *,
    role: str,
    action: str,
    incumbent_variant_id: str,
    challenger_variant_id: str,
    active_variant_id: str,
    e_value: float,
    threshold: float,
    alpha: float,
    samples_incumbent: int,
    samples_challenger: int,
    metrics_before: Mapping[str, Any],
    metrics_after: Mapping[str, Any],
    reason: str,
) -> RoleTournamentReceiptV1:
    receipt_id = f"rt-{uuid.uuid4().hex[:12]}"
    timestamp_utc = _utc_now_iso()
    body = {
        "schema_version": SCHEMA_VERSION,
        "receipt_id": receipt_id,
        "timestamp_utc": timestamp_utc,
        "role": role,
        "action": action,
        "incumbent_variant_id": incumbent_variant_id,
        "challenger_variant_id": challenger_variant_id,
        "active_variant_id": active_variant_id,
        "e_value": float(e_value),
        "threshold": float(threshold),
        "alpha": float(alpha),
        "samples_incumbent": int(samples_incumbent),
        "samples_challenger": int(samples_challenger),
        "metrics_before": dict(metrics_before),
        "metrics_after": dict(metrics_after),
        "reason": reason,
    }
    digest = _canonical_sha256(body)
    return RoleTournamentReceiptV1(sha256=digest, **body)


def _emit_organ_activation(
    *,
    ops_dir: Path | str,
    effective: bool,
    provenance: str,
    decision_contract: dict[str, Any],
    decision_effect: dict[str, Any],
    detail: dict[str, Any],
) -> None:
    canonical_prov = _validate_provenance(provenance)
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase="rsi.role_tournament",
            invoked=True,
            effective=effective,
            provenance=canonical_prov,
            ops_dir=ops_dir,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError):
        # Fail-open by contract so ledger issues never block role tournament state.
        return


def tournament_status(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    ledger_path: Path | str | None = None,
    alpha: float = DEFAULT_ALPHA,
) -> dict[str, Any]:
    """Return current tournament status and sample counts for ``role``."""
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    active = get_active_variant(role, ops_dir=ops_dir, repo_root=repo_root)
    variants = list_variants(role, ops_dir=ops_dir, repo_root=repo_root)
    samples = (
        load_ledger_outcomes(ledger_path, role=role) if ledger_path is not None else []
    )
    sample_counts: dict[str, int] = {}
    for sample in samples:
        sample_counts[sample.variant_id] = sample_counts.get(sample.variant_id, 0) + 1

    return {
        "role": role,
        "incumbent_variant_id": state.incumbent_variant_id,
        "active_variant_id": state.active_variant_id,
        "active_sha256": active.sha256,
        "baseline_sha256": state.baseline_sha256,
        "alpha": alpha,
        "threshold": 1.0 / alpha,
        "history_depth": len(state.history),
        "variants": [v.variant_id for v in variants],
        "sample_counts": sample_counts,
        "updated_utc": state.updated_utc,
    }


def promote_challenger(
    role: str,
    challenger_variant_id: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    ledger_path: Path | str | None = None,
    alpha: float = DEFAULT_ALPHA,
    reason: str = "",
    force: bool = False,
    provenance: str = "live_execution",
) -> RoleTournamentReceiptV1:
    """Promote ``challenger_variant_id`` if e-value passes threshold (or ``force=True``)."""
    canonical_prov = _validate_provenance(provenance)
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    incumbent_id = state.active_variant_id

    samples = (
        load_ledger_outcomes(ledger_path, role=role) if ledger_path is not None else []
    )
    eval_result = evaluate_challenger_evalue(
        samples,
        role=role,
        incumbent_variant_id=incumbent_id,
        challenger_variant_id=challenger_variant_id,
        alpha=alpha,
    )

    if not eval_result.should_promote and not force:
        raise ValueError(
            f"Challenger {challenger_variant_id!r} did not pass e-value threshold: "
            f"e={eval_result.e_value:.4f} < {eval_result.threshold:.4f}"
        )

    set_active_variant(
        role,
        challenger_variant_id,
        ops_dir=ops_dir,
        repo_root=repo_root,
        reason=reason or ("forced promotion" if force else "e-value promotion"),
    )
    receipt = _build_receipt(
        role=role,
        action="promote",
        incumbent_variant_id=incumbent_id,
        challenger_variant_id=challenger_variant_id,
        active_variant_id=challenger_variant_id,
        e_value=eval_result.e_value,
        threshold=eval_result.threshold,
        alpha=alpha,
        samples_incumbent=eval_result.samples_incumbent,
        samples_challenger=eval_result.samples_challenger,
        metrics_before=eval_result.metrics_incumbent,
        metrics_after=eval_result.metrics_challenger,
        reason=reason or ("forced promotion" if force else "e-value promotion"),
    )
    append_receipt_jsonl(role, receipt.to_dict(), ops_dir=ops_dir)
    _emit_organ_activation(
        ops_dir=ops_dir,
        effective=True,
        provenance=canonical_prov,
        decision_contract={
            "role": role,
            "action": "promote",
            "alpha": alpha,
            "threshold": eval_result.threshold,
            "forced": force,
        },
        decision_effect={
            "active_variant_id": challenger_variant_id,
            "previous_variant_id": incumbent_id,
            "e_value": eval_result.e_value,
        },
        detail=receipt.to_dict(),
    )
    return receipt


def rollback_variant(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    target_variant_id: str | None = None,
    e_value: float = 0.0,
    threshold: float = 20.0,
    alpha: float = DEFAULT_ALPHA,
    metrics_before: Mapping[str, Any] | None = None,
    metrics_after: Mapping[str, Any] | None = None,
    reason: str = "manual rollback",
    provenance: str = "live_execution",
) -> RoleTournamentReceiptV1:
    """Roll back the active variant to ``target_variant_id`` or the previous variant."""
    canonical_prov = _validate_provenance(provenance)
    if target_variant_id is not None:
        state_before = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
        old_active = state_before.active_variant_id
        set_active_variant(
            role,
            target_variant_id,
            ops_dir=ops_dir,
            repo_root=repo_root,
            reason=reason,
        )
        new_active = target_variant_id
    else:
        _, old_active, new_active = pop_previous_variant(
            role,
            ops_dir=ops_dir,
            repo_root=repo_root,
            reason=reason,
        )

    receipt = _build_receipt(
        role=role,
        action="rollback",
        incumbent_variant_id=new_active,
        challenger_variant_id=old_active,
        active_variant_id=new_active,
        e_value=e_value,
        threshold=threshold,
        alpha=alpha,
        samples_incumbent=0,
        samples_challenger=0,
        metrics_before=metrics_before or {},
        metrics_after=metrics_after or {},
        reason=reason,
    )
    append_receipt_jsonl(role, receipt.to_dict(), ops_dir=ops_dir)
    _emit_organ_activation(
        ops_dir=ops_dir,
        effective=True,
        provenance=canonical_prov,
        decision_contract={
            "role": role,
            "action": "rollback",
            "alpha": alpha,
            "threshold": threshold,
        },
        decision_effect={
            "active_variant_id": new_active,
            "rolled_back_from": old_active,
            "e_value": e_value,
        },
        detail=receipt.to_dict(),
    )
    return receipt


def evaluate_tournament(
    role: str,
    *,
    ops_dir: Path | str,
    repo_root: Path | str = ".",
    ledger_path: Path | str | None = None,
    challenger_variant_id: str | None = None,
    alpha: float = DEFAULT_ALPHA,
    margin: float = DEFAULT_REGRESSION_MARGIN,
    auto_promote: bool = False,
    auto_rollback: bool = True,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Evaluate challengers and post-promotion regression for ``role``."""
    canonical_prov = _validate_provenance(provenance)
    state = load_state(role, ops_dir=ops_dir, repo_root=repo_root)
    samples = (
        load_ledger_outcomes(ledger_path, role=role) if ledger_path is not None else []
    )

    candidate_ids = (
        [challenger_variant_id]
        if challenger_variant_id is not None
        else [vid for vid in state.variants if vid != state.active_variant_id]
    )

    evaluations: list[dict[str, Any]] = []
    promoted_receipt: RoleTournamentReceiptV1 | None = None
    rollback_receipt: RoleTournamentReceiptV1 | None = None

    for vid in candidate_ids:
        res = evaluate_challenger_evalue(
            samples,
            role=role,
            incumbent_variant_id=state.active_variant_id,
            challenger_variant_id=vid,
            alpha=alpha,
        )
        evaluations.append(res.to_dict())
        if auto_promote and res.should_promote and promoted_receipt is None:
            promoted_receipt = promote_challenger(
                role,
                vid,
                ops_dir=ops_dir,
                repo_root=repo_root,
                ledger_path=ledger_path,
                alpha=alpha,
                reason="auto-promoted by sequential e-value test",
                provenance=canonical_prov,
            )

    regression_dict: dict[str, Any] | None = None
    if auto_rollback and state.active_variant_id != state.incumbent_variant_id:
        baseline_rewards = [
            s.reward for s in samples if s.variant_id == state.incumbent_variant_id
        ]
        post_rewards = [
            s.reward for s in samples if s.variant_id == state.active_variant_id
        ]
        reg = evaluate_regression_evalue(
            baseline_rewards,
            post_rewards,
            role=role,
            active_variant_id=state.active_variant_id,
            baseline_variant_id=state.incumbent_variant_id,
            alpha=alpha,
            margin=margin,
        )
        regression_dict = reg.to_dict()
        if reg.should_rollback:
            rollback_receipt = rollback_variant(
                role,
                ops_dir=ops_dir,
                repo_root=repo_root,
                e_value=reg.e_value,
                threshold=reg.threshold,
                alpha=alpha,
                metrics_before={"mean_reward": reg.mean_post},
                metrics_after={"mean_reward": reg.mean_baseline},
                reason="auto-rollback on regression e-value breach",
                provenance=canonical_prov,
            )

    return {
        "role": role,
        "active_variant_id": state.active_variant_id,
        "incumbent_variant_id": state.incumbent_variant_id,
        "alpha": alpha,
        "margin": margin,
        "evaluations": evaluations,
        "regression": regression_dict,
        "promoted_receipt": promoted_receipt.to_dict() if promoted_receipt else None,
        "rollback_receipt": rollback_receipt.to_dict() if rollback_receipt else None,
    }
