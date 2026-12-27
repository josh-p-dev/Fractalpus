"""Step 8 (#361) enabling-mechanism ablation evaluator.

Verifies that invention ``A`` genuinely enabled autonomous invention ``B`` by
enforcing strict preregistration temporal ordering, autonomy, usefulness,
removal drop, restoration recovery ratio, and sham-removal specificity.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
from threading import Lock
from typing import Any

from .judge_qualifier import parse_utc_timestamp

__all__ = [
    "MechanismPreregistration",
    "PreregistrationReceipt",
    "Step8AblationEvaluator",
    "Step8Observations",
    "Step8Verdict",
]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _require_finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite")
    return fval


def _emit_epistemic_decision_effect(
    *,
    organ_id: str,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"epistemic:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True, slots=True)
class MechanismPreregistration:
    """Preregistered causal prediction recorded before invention B is observed."""

    invention_a_id: str
    predicted_enabling_mechanism: str
    target_domain: str
    preregistered_utc: str
    expected_removal_drop_min: float
    expected_restoration_recovery_min: float
    max_sham_drop: float

    def __post_init__(self) -> None:
        if not self.invention_a_id.strip():
            raise ValueError("invention_a_id must be non-empty")
        if not self.predicted_enabling_mechanism.strip():
            raise ValueError("predicted_enabling_mechanism must be non-empty")
        if not self.target_domain.strip():
            raise ValueError("target_domain must be non-empty")
        parse_utc_timestamp(self.preregistered_utc)
        drop_min = _require_finite("expected_removal_drop_min", self.expected_removal_drop_min)
        rec_min = _require_finite(
            "expected_restoration_recovery_min", self.expected_restoration_recovery_min
        )
        sham_max = _require_finite("max_sham_drop", self.max_sham_drop)
        if drop_min <= 0.0:
            raise ValueError("expected_removal_drop_min must be strictly positive")
        if rec_min <= 0.0:
            raise ValueError("expected_restoration_recovery_min must be strictly positive")
        if sham_max < 0.0:
            raise ValueError("max_sham_drop must be non-negative")

    @property
    def preregistration_digest(self) -> str:
        """Return canonical SHA-256 hex digest binding this preregistration."""
        canonical = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class PreregistrationReceipt:
    """Time and hash link issued by the evaluator when the prediction was deposited."""

    preregistration_digest: str
    registered_utc: datetime
    previous_digest: str

    @property
    def digest(self) -> str:
        material = (
            self.preregistration_digest,
            self.registered_utc.isoformat(),
            self.previous_digest,
        )
        return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Step8Observations:
    """Empirical measurements for invention B, removal, restoration, and sham."""

    invention_b_id: str
    invention_b_observed_utc: str
    autonomous_discovery: bool
    independent_usefulness_score: float
    baseline_with_a_score: float
    a_removed_score: float
    a_restored_score: float
    sham_removal_score: float
    notes: str = ""
    preregistration_receipt: PreregistrationReceipt | None = None
    _captured_utc: datetime = field(init=False, default_factory=_utc_now, repr=False)

    def __post_init__(self) -> None:
        if not self.invention_b_id.strip():
            raise ValueError("invention_b_id must be non-empty")
        parse_utc_timestamp(self.invention_b_observed_utc)
        _require_finite("independent_usefulness_score", self.independent_usefulness_score)
        _require_finite("baseline_with_a_score", self.baseline_with_a_score)
        _require_finite("a_removed_score", self.a_removed_score)
        _require_finite("a_restored_score", self.a_restored_score)
        _require_finite("sham_removal_score", self.sham_removal_score)


@dataclass(frozen=True)
class Step8Verdict:
    """Decision receipt from the #361 Step 8 causal ablation gate."""

    causal_chain_confirmed: bool
    temporal_order_valid: bool
    autonomous_b_confirmed: bool
    removal_drop: float
    restoration_recovery_ratio: float
    sham_drop: float
    sham_control_passed: bool
    preregistration_digest: str
    failure_reasons: tuple[str, ...]


class Step8AblationEvaluator:
    """Trusted, run-local registrar and evaluator of an A -> B causal chain.

    Keep this evaluator alive from registration through observation. A receipt
    presented to another evaluator, including after a restart, fails closed.
    """

    def __init__(self) -> None:
        self._receipts: dict[str, PreregistrationReceipt] = {}
        self._head = ""
        self._lock = Lock()

    def register(self, prereg: MechanismPreregistration) -> PreregistrationReceipt:
        """Commit the prediction at the registrar's time before collecting B."""
        digest = prereg.preregistration_digest
        with self._lock:
            now = _utc_now()
            if parse_utc_timestamp(prereg.preregistered_utc) > now:
                raise ValueError("Cannot register a future-dated prediction")
            receipt = PreregistrationReceipt(digest, now, self._head)
            self._head = receipt.digest
            self._receipts[self._head] = receipt
            return receipt

    def evaluate(
        self,
        prereg: MechanismPreregistration,
        obs: Step8Observations,
        *,
        ops_dir: Path | str | None = None,
    ) -> Step8Verdict:
        """Apply temporal, autonomy, ablation, restoration, and sham checks."""
        reasons: list[str] = []

        prereg_dt = parse_utc_timestamp(prereg.preregistered_utc)
        obs_dt = parse_utc_timestamp(obs.invention_b_observed_utc)
        # Verify membership in our own log. A caller can recompute a hash for
        # a backdated record but cannot add it to the registrar's history.
        supplied = obs.preregistration_receipt
        receipt = (
            self._receipts.get(supplied.digest)
            if isinstance(supplied, PreregistrationReceipt)
            else None
        )
        temporal_order_valid = (
            receipt is not None
            and receipt.preregistration_digest == prereg.preregistration_digest
            and prereg_dt <= receipt.registered_utc < obs_dt <= obs._captured_utc
        )
        if not temporal_order_valid:
            reasons.append("missing_or_invalid_pre_observation_registration")

        autonomous_b_confirmed = (
            obs.autonomous_discovery is True and obs.independent_usefulness_score > 0.0
        )
        if obs.autonomous_discovery is not True:
            reasons.append("invention_b_not_autonomous")
        if obs.independent_usefulness_score <= 0.0:
            reasons.append("invention_b_not_independently_useful")

        removal_drop = obs.baseline_with_a_score - obs.a_removed_score
        if removal_drop < prereg.expected_removal_drop_min:
            reasons.append(
                f"removal_drop_below_min({removal_drop:.4f}<{prereg.expected_removal_drop_min:.4f})"
            )

        if removal_drop > 0.0:
            restoration_recovery_ratio = (
                obs.a_restored_score - obs.a_removed_score
            ) / removal_drop
        else:
            restoration_recovery_ratio = 0.0

        if restoration_recovery_ratio < prereg.expected_restoration_recovery_min:
            reasons.append(
                "restoration_recovery_below_min"
                f"({restoration_recovery_ratio:.4f}<{prereg.expected_restoration_recovery_min:.4f})"
            )

        sham_drop = obs.baseline_with_a_score - obs.sham_removal_score
        # The predicted effect must remain after subtracting the sham effect.
        net_drop = obs.sham_removal_score - obs.a_removed_score
        sham_control_passed = (
            sham_drop <= prereg.max_sham_drop and net_drop >= prereg.expected_removal_drop_min
        )
        if sham_drop > prereg.max_sham_drop:
            reasons.append(f"sham_drop_exceeds_max({sham_drop:.4f}>{prereg.max_sham_drop:.4f})")
        if net_drop < prereg.expected_removal_drop_min:
            reasons.append("sham_adjusted_removal_drop_below_min")

        verdict = Step8Verdict(
            causal_chain_confirmed=(len(reasons) == 0),
            temporal_order_valid=temporal_order_valid,
            autonomous_b_confirmed=autonomous_b_confirmed,
            removal_drop=removal_drop,
            restoration_recovery_ratio=restoration_recovery_ratio,
            sham_drop=sham_drop,
            sham_control_passed=sham_control_passed,
            preregistration_digest=prereg.preregistration_digest,
            failure_reasons=tuple(reasons),
        )
        _emit_epistemic_decision_effect(
            organ_id="fractalpus.epistemic.gen_crucible.step8_ablation",
            action="evaluate",
            consumer_id="fractalpus.epistemic.gen_crucible.causal_chain_gate",
            activation_mechanism="Step8AblationEvaluator.evaluate",
            effective=bool(verdict.causal_chain_confirmed),
            before=f"a={prereg.invention_a_id}:b={obs.invention_b_id}:unverified",
            after=f"confirmed={verdict.causal_chain_confirmed}:reasons={len(verdict.failure_reasons)}",
            receipt_id=f"step8:{prereg.preregistration_digest[:16]}:{obs.invention_b_id}",
            ops_dir=ops_dir,
            detail={
                "causal_chain_confirmed": verdict.causal_chain_confirmed,
                "temporal_order_valid": verdict.temporal_order_valid,
                "autonomous_b_confirmed": verdict.autonomous_b_confirmed,
                "sham_control_passed": verdict.sham_control_passed,
                "failure_reason_count": len(verdict.failure_reasons),
                "removal_drop": verdict.removal_drop,
                "restoration_recovery_ratio": verdict.restoration_recovery_ratio,
                "sham_drop": verdict.sham_drop,
            },
        )
        return verdict
