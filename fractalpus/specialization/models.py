"""Frozen V1 data contracts for specialization selection, calibration, and squads.

Layer 2 (models) in the ``fractalpus.specialization`` acyclic DAG.
May import only from stdlib, ``fractalpus.topology_ledger``, L0, and L1.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Mapping, Sequence

from fractalpus.topology_ledger import canonical_json_sha256

from ._helpers import (
    _as_float,
    _as_int,
    _as_str_tuple,
    _clamp,
    _clamp_rationale,
    _sha256_text,
    normalize_task_family,
)
from .constants import (
    CORE_WORKFLOW_ROLES,
    DEFAULT_ABSTAIN_THRESHOLD,
    _READ_ONLY_ROLES,
)
from .policy import (
    _normalize_cost_provenance,
    _normalize_tier_key,
    load_banned_models_from_config,
)


__all__ = [
    "SelectionCandidateV1",
    "SelectionReceiptV1",
    "RoleOutcomeEventV1",
    "RoleScorecardV1",
    "ColdStartPrior",
    "BanditArmStateV1",
    "RankedSpecializationComboV1",
    "SpecialistArchetypeV1",
    "AutoOverlayResolutionV1",
    "SquadMemberV1",
    "SquadBlueprintV1",
]


@dataclass(frozen=True)
class SelectionCandidateV1:
    role: str
    overlay_ids: tuple[str, ...]
    fit_score: float
    prior_outcome_score: float
    dylan_importance: float
    uncertainty: float
    combined_score: float
    eligible: bool
    reject_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "fit_score": float(self.fit_score),
            "prior_outcome_score": float(self.prior_outcome_score),
            "dylan_importance": float(self.dylan_importance),
            "uncertainty": float(self.uncertainty),
            "combined_score": float(self.combined_score),
            "eligible": bool(self.eligible),
            "reject_reason": self.reject_reason,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionCandidateV1:
        return cls(
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            fit_score=_as_float(data.get("fit_score"), 0.0),
            prior_outcome_score=_as_float(data.get("prior_outcome_score"), 0.0),
            dylan_importance=_as_float(data.get("dylan_importance"), 0.0),
            uncertainty=_as_float(data.get("uncertainty"), 1.0),
            combined_score=_as_float(data.get("combined_score"), 0.0),
            eligible=bool(data.get("eligible", False)),
            reject_reason=str(data.get("reject_reason", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class SelectionReceiptV1:
    schema_version: str = "1.0"
    receipt_id: str = ""
    outcome_link_id: str = ""
    conversation_id: str = ""
    task_signature: str = ""
    task_family: str = ""
    selection_arm: str = "specialist"
    level: str = "L3"
    candidates: tuple[SelectionCandidateV1, ...] = ()
    chosen_role: str = ""
    chosen_overlay_ids: tuple[str, ...] = ()
    native_agent_type: str = "self"
    confidence: float = 0.0
    abstain_threshold: float = DEFAULT_ABSTAIN_THRESHOLD
    abstained_to_generalist: bool = False
    abstention_reason: str = ""
    rationale: str = ""
    scorer_backend: str = "local_fallback"
    fallback_reason: str = ""
    prompt_version: str = "1.0"
    delivered_prompt_sha256: str = ""
    boundary_check_passed: bool = False
    created_utc: str = ""
    receipt_sha256: str = ""
    # Optional v1.1 hosted-Jev telemetry & cost provenance fields (omitted when None).
    jev_call_id: str | None = None
    jev_model: str | None = None
    jev_input_tokens: int | None = None
    jev_latency_ms: float | None = None
    scoring_cost_usd: float | None = None
    cost_provenance: str | None = None

    def _payload_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "receipt_id": self.receipt_id,
            "outcome_link_id": self.outcome_link_id,
            "conversation_id": self.conversation_id,
            "task_signature": self.task_signature,
            "task_family": self.task_family,
            "selection_arm": self.selection_arm,
            "level": self.level,
            "candidates": [c.to_dict() for c in self.candidates],
            "chosen_role": self.chosen_role,
            "chosen_overlay_ids": list(self.chosen_overlay_ids),
            "native_agent_type": self.native_agent_type,
            "confidence": float(self.confidence),
            "abstain_threshold": float(self.abstain_threshold),
            "abstained_to_generalist": bool(self.abstained_to_generalist),
            "abstention_reason": self.abstention_reason,
            "rationale": self.rationale,
            "scorer_backend": self.scorer_backend,
            "fallback_reason": self.fallback_reason,
            "prompt_version": self.prompt_version,
            "delivered_prompt_sha256": self.delivered_prompt_sha256,
            "boundary_check_passed": bool(self.boundary_check_passed),
            "created_utc": self.created_utc,
        }
        if self.jev_call_id is not None:
            payload["jev_call_id"] = self.jev_call_id
        if self.jev_model is not None:
            payload["jev_model"] = self.jev_model
        if self.jev_input_tokens is not None:
            payload["jev_input_tokens"] = int(self.jev_input_tokens)
        if self.jev_latency_ms is not None:
            payload["jev_latency_ms"] = float(self.jev_latency_ms)
        if self.scoring_cost_usd is not None:
            payload["scoring_cost_usd"] = float(self.scoring_cost_usd)
        if self.cost_provenance is not None:
            payload["cost_provenance"] = self.cost_provenance
        return payload

    def __post_init__(self) -> None:
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))
        if not self.receipt_sha256:
            object.__setattr__(
                self,
                "receipt_sha256",
                canonical_json_sha256(self._payload_dict()),
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_dict()
        payload["receipt_sha256"] = self.receipt_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SelectionReceiptV1:
        if not isinstance(data, Mapping) or not data:
            raise ValueError("SelectionReceiptV1.from_dict requires a non-empty mapping")

        str_fields = (
            "schema_version",
            "receipt_id",
            "outcome_link_id",
            "conversation_id",
            "task_signature",
            "task_family",
            "selection_arm",
            "level",
            "chosen_role",
            "native_agent_type",
            "abstention_reason",
            "rationale",
            "scorer_backend",
            "fallback_reason",
            "prompt_version",
            "delivered_prompt_sha256",
            "created_utc",
            "receipt_sha256",
        )
        bool_fields = ("abstained_to_generalist", "boundary_check_passed")
        float_fields = ("confidence", "abstain_threshold")
        seq_fields = ("candidates", "chosen_overlay_ids")
        required_keys = frozenset(str_fields + bool_fields + float_fields + seq_fields)

        optional_str_fields = ("jev_call_id", "jev_model", "cost_provenance")
        optional_int_fields = ("jev_input_tokens",)
        optional_float_fields = ("jev_latency_ms", "scoring_cost_usd")
        optional_keys = frozenset(
            optional_str_fields + optional_int_fields + optional_float_fields
        )
        allowed_keys = required_keys | optional_keys

        missing = required_keys - data.keys()
        if missing:
            raise ValueError(
                f"SelectionReceiptV1 missing required field(s): {sorted(missing)}"
            )
        extra = set(data.keys()) - allowed_keys
        if extra:
            raise ValueError(
                f"SelectionReceiptV1 contains unknown field(s): {sorted(extra)}"
            )

        if data["schema_version"] not in ("1.0", "1.1"):
            raise ValueError(
                f"SelectionReceiptV1 unsupported schema_version: {data['schema_version']!r}"
            )

        for key in str_fields:
            if not isinstance(data[key], str):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be str, got {type(data[key]).__name__}"
                )
        if not data["receipt_sha256"]:
            raise ValueError("SelectionReceiptV1 field 'receipt_sha256' must be non-empty")

        for key in bool_fields:
            if not isinstance(data[key], bool):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be bool, got {type(data[key]).__name__}"
                )

        parsed_floats: dict[str, float] = {}
        for key in float_fields:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be finite float, got {type(val).__name__}"
                )
            fval = float(val)
            if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
                raise ValueError(
                    f"SelectionReceiptV1 field {key!r} must be finite in [0.0, 1.0], got {val!r}"
                )
            parsed_floats[key] = fval

        parsed_opt_str: dict[str, str | None] = {}
        for key in optional_str_fields:
            val = data.get(key)
            if val is None:
                parsed_opt_str[key] = None
            elif isinstance(val, str):
                parsed_opt_str[key] = val
            else:
                raise ValueError(
                    f"SelectionReceiptV1 optional field {key!r} must be str or None, got {type(val).__name__}"
                )

        parsed_opt_int: dict[str, int | None] = {}
        for key in optional_int_fields:
            val = data.get(key)
            if val is None:
                parsed_opt_int[key] = None
            elif isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise ValueError(
                    f"SelectionReceiptV1 optional field {key!r} must be non-negative int or None, got {val!r}"
                )
            else:
                parsed_opt_int[key] = val

        parsed_opt_float: dict[str, float | None] = {}
        for key in optional_float_fields:
            val = data.get(key)
            if val is None:
                parsed_opt_float[key] = None
            elif isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(
                    f"SelectionReceiptV1 optional field {key!r} must be finite non-negative float or None, got {type(val).__name__}"
                )
            else:
                fval = float(val)
                if not math.isfinite(fval) or fval < 0.0:
                    raise ValueError(
                        f"SelectionReceiptV1 optional field {key!r} must be finite >= 0.0, got {val!r}"
                    )
                parsed_opt_float[key] = fval

        raw_overlay_ids = data["chosen_overlay_ids"]
        if not isinstance(raw_overlay_ids, (list, tuple)) or not all(
            isinstance(x, str) for x in raw_overlay_ids
        ):
            raise ValueError(
                "SelectionReceiptV1 field 'chosen_overlay_ids' must be a list/tuple of str"
            )

        raw_candidates = data["candidates"]
        if not isinstance(raw_candidates, (list, tuple)):
            raise ValueError(
                "SelectionReceiptV1 field 'candidates' must be a list/tuple"
            )
        parsed_candidates = tuple(
            c if isinstance(c, SelectionCandidateV1) else SelectionCandidateV1.from_dict(c)
            for c in raw_candidates
        )

        receipt = cls(
            schema_version=data["schema_version"],
            receipt_id=data["receipt_id"],
            outcome_link_id=data["outcome_link_id"],
            conversation_id=data["conversation_id"],
            task_signature=data["task_signature"],
            task_family=data["task_family"],
            selection_arm=data["selection_arm"],
            level=data["level"],
            candidates=parsed_candidates,
            chosen_role=data["chosen_role"],
            chosen_overlay_ids=tuple(raw_overlay_ids),
            native_agent_type=data["native_agent_type"],
            confidence=parsed_floats["confidence"],
            abstain_threshold=parsed_floats["abstain_threshold"],
            abstained_to_generalist=data["abstained_to_generalist"],
            abstention_reason=data["abstention_reason"],
            rationale=_clamp_rationale(data["rationale"]),
            scorer_backend=data["scorer_backend"],
            fallback_reason=data["fallback_reason"],
            prompt_version=data["prompt_version"],
            delivered_prompt_sha256=data["delivered_prompt_sha256"],
            boundary_check_passed=data["boundary_check_passed"],
            created_utc=data["created_utc"],
            receipt_sha256=data["receipt_sha256"],
            jev_call_id=parsed_opt_str["jev_call_id"],
            jev_model=parsed_opt_str["jev_model"],
            jev_input_tokens=parsed_opt_int["jev_input_tokens"],
            jev_latency_ms=parsed_opt_float["jev_latency_ms"],
            scoring_cost_usd=parsed_opt_float["scoring_cost_usd"],
            cost_provenance=parsed_opt_str["cost_provenance"],
        )

        expected_sha = canonical_json_sha256(receipt._payload_dict())
        if data["receipt_sha256"] != expected_sha:
            raise ValueError(
                f"SelectionReceiptV1 receipt_sha256 mismatch: "
                f"got {data['receipt_sha256']!r}, expected {expected_sha!r}"
            )
        return receipt

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RoleOutcomeEventV1:
    schema_version: str = "1.0"
    event_id: str = ""
    outcome_link_id: str = ""
    receipt_id: str = ""
    conversation_id: str = ""
    role_id: str = ""
    overlay_ids: tuple[str, ...] = ()
    prompt_sha256: str = ""
    task_family: str = "general"
    verified_pass: bool = False
    first_pass_merge: bool = False
    ci_passed: bool = False
    independent_verifier_passed: bool = False
    rework_cycles: float = 0.0
    coordination_overhead_steps: float = 0.0
    token_cost_usd: float = 0.0
    latency_sec: float = 0.0
    predicted_confidence: float = 0.5
    utilized_behavior_verified: bool = False
    recorded_utc: str = ""
    persona_pair_id: str = ""
    position_slot: str = ""
    overlay_id: str = ""
    squad_id: str = ""
    semantic_task_family: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "task_family", normalize_task_family(self.task_family))
        overlay_ids = tuple(str(x).strip() for x in self.overlay_ids if str(x).strip())
        overlay_id = str(self.overlay_id or "").strip()
        if not overlay_id and overlay_ids:
            overlay_id = overlay_ids[0]
        elif not overlay_ids and overlay_id:
            overlay_ids = (overlay_id,)
        object.__setattr__(self, "overlay_id", overlay_id)
        object.__setattr__(self, "overlay_ids", overlay_ids)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "outcome_link_id": self.outcome_link_id,
            "receipt_id": self.receipt_id,
            "conversation_id": self.conversation_id,
            "role_id": self.role_id,
            "overlay_ids": list(self.overlay_ids),
            "prompt_sha256": self.prompt_sha256,
            "task_family": self.task_family,
            "verified_pass": bool(self.verified_pass),
            "first_pass_merge": bool(self.first_pass_merge),
            "ci_passed": bool(self.ci_passed),
            "independent_verifier_passed": bool(self.independent_verifier_passed),
            "rework_cycles": float(self.rework_cycles),
            "coordination_overhead_steps": float(self.coordination_overhead_steps),
            "token_cost_usd": float(self.token_cost_usd),
            "latency_sec": float(self.latency_sec),
            "predicted_confidence": float(self.predicted_confidence),
            "utilized_behavior_verified": bool(self.utilized_behavior_verified),
            "recorded_utc": self.recorded_utc,
            "persona_pair_id": self.persona_pair_id,
            "position_slot": self.position_slot,
            "overlay_id": self.overlay_id,
            "squad_id": self.squad_id,
            "semantic_task_family": self.semantic_task_family,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleOutcomeEventV1:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            event_id=str(data.get("event_id", "")),
            outcome_link_id=str(data.get("outcome_link_id", "")),
            receipt_id=str(data.get("receipt_id", "")),
            conversation_id=str(data.get("conversation_id", "")),
            role_id=str(data.get("role_id", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            prompt_sha256=str(data.get("prompt_sha256", "")),
            task_family=normalize_task_family(data.get("task_family", "")),
            verified_pass=bool(data.get("verified_pass", False)),
            first_pass_merge=bool(data.get("first_pass_merge", False)),
            ci_passed=bool(data.get("ci_passed", False)),
            independent_verifier_passed=bool(data.get("independent_verifier_passed", False)),
            rework_cycles=_as_float(data.get("rework_cycles"), 0.0),
            coordination_overhead_steps=_as_float(data.get("coordination_overhead_steps"), 0.0),
            token_cost_usd=_as_float(data.get("token_cost_usd"), 0.0),
            latency_sec=_as_float(data.get("latency_sec"), 0.0),
            predicted_confidence=_as_float(data.get("predicted_confidence"), 0.5),
            utilized_behavior_verified=data.get("utilized_behavior_verified") is True,
            recorded_utc=str(data.get("recorded_utc", "")),
            persona_pair_id=str(data.get("persona_pair_id", "")),
            position_slot=str(data.get("position_slot", "")),
            overlay_id=str(data.get("overlay_id", "")),
            squad_id=str(data.get("squad_id", "")),
            semantic_task_family=str(data.get("semantic_task_family", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RoleScorecardV1:
    schema_version: str = "1.0"
    role_id: str = ""
    prompt_sha256: str = ""
    task_family: str = ""
    n_attempts: int = 0
    n_verified: int = 0
    first_pass_merge_rate: float = 0.0
    ci_pass_rate: float = 0.0
    independent_verifier_pass_rate: float = 0.0
    mean_rework_cycles: float = 0.0
    mean_coordination_overhead_steps: float = 0.0
    mean_token_cost: float = 0.0
    mean_latency_sec: float = 0.0
    wilson_ci_low: float = 0.0
    wilson_ci_high: float = 1.0
    brier_score: float = 0.0
    ece_10bin: float = 0.0
    epistemic_uncertainty: float = 1.0
    dylan_importance: float = 0.0
    utilized_behavior_verified: bool = False
    saturation_flagged: bool = False
    updated_utc: str = ""
    persona_pair_id: str = ""
    position_slot: str = ""
    overlay_id: str = ""
    squad_id: str = ""
    semantic_task_family: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "role_id": self.role_id,
            "prompt_sha256": self.prompt_sha256,
            "task_family": self.task_family,
            "n_attempts": int(self.n_attempts),
            "n_verified": int(self.n_verified),
            "first_pass_merge_rate": float(self.first_pass_merge_rate),
            "ci_pass_rate": float(self.ci_pass_rate),
            "independent_verifier_pass_rate": float(self.independent_verifier_pass_rate),
            "mean_rework_cycles": float(self.mean_rework_cycles),
            "mean_coordination_overhead_steps": float(self.mean_coordination_overhead_steps),
            "mean_token_cost": float(self.mean_token_cost),
            "mean_latency_sec": float(self.mean_latency_sec),
            "wilson_ci_low": float(self.wilson_ci_low),
            "wilson_ci_high": float(self.wilson_ci_high),
            "brier_score": float(self.brier_score),
            "ece_10bin": float(self.ece_10bin),
            "epistemic_uncertainty": float(self.epistemic_uncertainty),
            "dylan_importance": float(self.dylan_importance),
            "utilized_behavior_verified": bool(self.utilized_behavior_verified),
            "saturation_flagged": bool(self.saturation_flagged),
            "updated_utc": self.updated_utc,
        }
        if any(
            (
                self.persona_pair_id,
                self.position_slot,
                self.overlay_id,
                self.squad_id,
                self.semantic_task_family,
            )
        ):
            payload["persona_pair_id"] = self.persona_pair_id
            payload["position_slot"] = self.position_slot
            payload["overlay_id"] = self.overlay_id
            payload["squad_id"] = self.squad_id
            payload["semantic_task_family"] = self.semantic_task_family
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RoleScorecardV1:
        return cls(
            schema_version=str(data.get("schema_version", "1.0")),
            role_id=str(data.get("role_id", "")),
            prompt_sha256=str(data.get("prompt_sha256", "")),
            task_family=normalize_task_family(data.get("task_family", "")),
            n_attempts=_as_int(data.get("n_attempts"), 0),
            n_verified=_as_int(data.get("n_verified"), 0),
            first_pass_merge_rate=_as_float(data.get("first_pass_merge_rate"), 0.0),
            ci_pass_rate=_as_float(data.get("ci_pass_rate"), 0.0),
            independent_verifier_pass_rate=_as_float(
                data.get("independent_verifier_pass_rate"), 0.0
            ),
            mean_rework_cycles=_as_float(data.get("mean_rework_cycles"), 0.0),
            mean_coordination_overhead_steps=_as_float(
                data.get("mean_coordination_overhead_steps"), 0.0
            ),
            mean_token_cost=_as_float(data.get("mean_token_cost"), 0.0),
            mean_latency_sec=_as_float(data.get("mean_latency_sec"), 0.0),
            wilson_ci_low=_as_float(data.get("wilson_ci_low"), 0.0),
            wilson_ci_high=_as_float(data.get("wilson_ci_high"), 1.0),
            brier_score=_as_float(data.get("brier_score"), 0.0),
            ece_10bin=_as_float(data.get("ece_10bin"), 0.0),
            epistemic_uncertainty=_as_float(data.get("epistemic_uncertainty"), 1.0),
            dylan_importance=_as_float(data.get("dylan_importance"), 0.0),
            utilized_behavior_verified=data.get("utilized_behavior_verified") is True,
            saturation_flagged=bool(data.get("saturation_flagged", False)),
            updated_utc=str(data.get("updated_utc", "")),
            persona_pair_id=str(data.get("persona_pair_id", "")),
            position_slot=str(data.get("position_slot", "")),
            overlay_id=str(data.get("overlay_id", "")),
            squad_id=str(data.get("squad_id", "")),
            semantic_task_family=str(data.get("semantic_task_family", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class ColdStartPrior:
    """Informative Beta cold-start prior for a role/overlay/tier/family arm."""

    role: str
    overlay_id: str = ""
    model_tier: str = ""
    task_family: str = "*"
    alpha: float = 2.0
    beta: float = 1.0
    expected_cost_usd: float = 0.02
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_id": self.overlay_id,
            "model_tier": self.model_tier,
            "task_family": self.task_family,
            "alpha": float(self.alpha),
            "beta": float(self.beta),
            "expected_cost_usd": float(self.expected_cost_usd),
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ColdStartPrior:
        alpha = max(1e-6, _as_float(data.get("alpha"), 2.0))
        beta = max(1e-6, _as_float(data.get("beta"), 1.0))
        expected_cost = max(0.0, _as_float(data.get("expected_cost_usd"), 0.02))
        return cls(
            role=str(data.get("role", "")),
            overlay_id=str(data.get("overlay_id", "")),
            model_tier=str(data.get("model_tier", "")),
            task_family=str(data.get("task_family", "*")) or "*",
            alpha=alpha,
            beta=beta,
            expected_cost_usd=expected_cost,
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class BanditArmStateV1:
    """Persisted Beta-Bernoulli posterior state for a contextual specialization arm."""

    arm_key: str
    role: str
    overlay_ids: tuple[str, ...] = ()
    model_tier: str = ""
    task_family: str = "*"
    alpha: float = 1.0
    beta: float = 1.0
    n_observations: int = 0
    effective_n: float = 0.0
    reward_sum: float = 0.0
    mean_reward: float = 0.5
    mean_cost_usd: float = 0.0
    cost_provenance: str = "unmeasured"
    release_version: str = ""
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm_key": self.arm_key,
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "model_tier": self.model_tier,
            "task_family": self.task_family,
            "alpha": float(self.alpha),
            "beta": float(self.beta),
            "n_observations": int(self.n_observations),
            "effective_n": float(self.effective_n),
            "reward_sum": float(self.reward_sum),
            "mean_reward": float(self.mean_reward),
            "mean_cost_usd": float(self.mean_cost_usd),
            "cost_provenance": self.cost_provenance,
            "release_version": self.release_version,
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BanditArmStateV1:
        alpha = max(1e-6, _as_float(data.get("alpha"), 1.0))
        beta = max(1e-6, _as_float(data.get("beta"), 1.0))
        mean_cost = max(0.0, _as_float(data.get("mean_cost_usd"), 0.0))
        return cls(
            arm_key=str(data.get("arm_key", "")),
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            model_tier=str(data.get("model_tier", "")),
            task_family=str(data.get("task_family", "*")) or "*",
            alpha=alpha,
            beta=beta,
            n_observations=max(0, _as_int(data.get("n_observations"), 0)),
            effective_n=max(0.0, _as_float(data.get("effective_n"), 0.0)),
            reward_sum=max(0.0, _as_float(data.get("reward_sum"), 0.0)),
            mean_reward=_clamp(_as_float(data.get("mean_reward"), alpha / (alpha + beta)), 0.0, 1.0),
            mean_cost_usd=mean_cost,
            cost_provenance=_normalize_cost_provenance(data.get("cost_provenance"), mean_cost),
            release_version=str(data.get("release_version", "")),
            updated_utc=str(data.get("updated_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class RankedSpecializationComboV1:
    """Scored and ban-checked (role, overlay_ids, model_tier) recommendation."""

    role: str
    overlay_ids: tuple[str, ...] = ()
    model_tier: str = ""
    resolved_model: str = ""
    task_family: str = ""
    score: float = 0.0
    thompson_sample: float = 0.0
    ucb_score: float = 0.0
    posterior_mean: float = 0.5
    epistemic_uncertainty: float = 1.0
    expected_cost_usd: float = 0.0
    cost_provenance: str = "unmeasured"
    n_observations: int = 0
    effective_n: float = 0.0
    eligible: bool = True
    reject_reason: str = ""
    rationale: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "overlay_ids": list(self.overlay_ids),
            "model_tier": self.model_tier,
            "resolved_model": self.resolved_model,
            "task_family": self.task_family,
            "score": float(self.score),
            "thompson_sample": float(self.thompson_sample),
            "ucb_score": float(self.ucb_score),
            "posterior_mean": float(self.posterior_mean),
            "epistemic_uncertainty": float(self.epistemic_uncertainty),
            "expected_cost_usd": float(self.expected_cost_usd),
            "cost_provenance": self.cost_provenance,
            "n_observations": int(self.n_observations),
            "effective_n": float(self.effective_n),
            "eligible": bool(self.eligible),
            "reject_reason": self.reject_reason,
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RankedSpecializationComboV1:
        expected_cost = max(0.0, _as_float(data.get("expected_cost_usd"), 0.0))
        return cls(
            role=str(data.get("role", "")),
            overlay_ids=_as_str_tuple(data.get("overlay_ids")),
            model_tier=str(data.get("model_tier", "")),
            resolved_model=str(data.get("resolved_model", "")),
            task_family=normalize_task_family(data.get("task_family", "")),
            score=_as_float(data.get("score"), 0.0),
            thompson_sample=_as_float(data.get("thompson_sample"), 0.0),
            ucb_score=_as_float(data.get("ucb_score"), 0.0),
            posterior_mean=_clamp(_as_float(data.get("posterior_mean"), 0.5), 0.0, 1.0),
            epistemic_uncertainty=_clamp(_as_float(data.get("epistemic_uncertainty"), 1.0), 0.0, 1.0),
            expected_cost_usd=expected_cost,
            cost_provenance=_normalize_cost_provenance(
                data.get("cost_provenance"), expected_cost
            ),
            n_observations=max(0, _as_int(data.get("n_observations"), 0)),
            effective_n=max(0.0, _as_float(data.get("effective_n"), 0.0)),
            eligible=bool(data.get("eligible", True)),
            reject_reason=str(data.get("reject_reason", "")),
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class SpecialistArchetypeV1:
    """Immutable built-in specialist archetype overlay definition."""

    archetype_id: str
    display_name: str
    default_base_role: str
    compatible_base_roles: tuple[str, ...]
    task_families: tuple[str, ...]
    keywords: tuple[str, ...]
    glob_patterns: tuple[str, ...]
    stack_signals: tuple[str, ...]
    non_applicability_bounds: tuple[str, ...]
    instructions: str
    instructions_sha256: str = ""
    max_chars: int = 800
    version: str = "1.0"

    def __post_init__(self) -> None:
        if not self.instructions_sha256:
            object.__setattr__(self, "instructions_sha256", _sha256_text(self.instructions))

    def to_dict(self) -> dict[str, Any]:
        return {
            "archetype_id": self.archetype_id,
            "display_name": self.display_name,
            "default_base_role": self.default_base_role,
            "compatible_base_roles": list(self.compatible_base_roles),
            "task_families": list(self.task_families),
            "keywords": list(self.keywords),
            "glob_patterns": list(self.glob_patterns),
            "stack_signals": list(self.stack_signals),
            "non_applicability_bounds": list(self.non_applicability_bounds),
            "instructions": self.instructions,
            "instructions_sha256": self.instructions_sha256,
            "max_chars": int(self.max_chars),
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpecialistArchetypeV1:
        instructions = str(data.get("instructions", ""))
        sha = str(data.get("instructions_sha256", "")) or _sha256_text(instructions)
        return cls(
            archetype_id=str(data.get("archetype_id", "")),
            display_name=str(data.get("display_name", "")),
            default_base_role=str(data.get("default_base_role", "builder")),
            compatible_base_roles=_as_str_tuple(data.get("compatible_base_roles"))
            or CORE_WORKFLOW_ROLES,
            task_families=_as_str_tuple(data.get("task_families")),
            keywords=_as_str_tuple(data.get("keywords")),
            glob_patterns=_as_str_tuple(data.get("glob_patterns")),
            stack_signals=_as_str_tuple(data.get("stack_signals")),
            non_applicability_bounds=_as_str_tuple(data.get("non_applicability_bounds")),
            instructions=instructions,
            instructions_sha256=sha,
            max_chars=_as_int(data.get("max_chars"), 800),
            version=str(data.get("version", "1.0")),
        )


@dataclass(frozen=True)
class AutoOverlayResolutionV1:
    """Immutable resolution receipt for project-agnostic auto-overlay selection."""

    overlay_id: str
    source: str
    base_role: str
    archetype_id: str
    domain_signature: str
    state: str
    instructions: str
    instructions_sha256: str
    firewall_allowed: bool
    firewall_receipt_sha256: str
    confidence: float
    scorecard_backed: bool
    overlays_jsonl_path: str
    auto_promoted_ids: tuple[str, ...] = ()
    auto_retired_ids: tuple[str, ...] = ()
    persisted: bool = False
    rationale: str = ""
    resolved_utc: str = ""

    def __post_init__(self) -> None:
        if not self.instructions_sha256 and self.instructions:
            object.__setattr__(self, "instructions_sha256", _sha256_text(self.instructions))
        object.__setattr__(self, "rationale", _clamp_rationale(self.rationale))

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id,
            "source": self.source,
            "base_role": self.base_role,
            "archetype_id": self.archetype_id,
            "domain_signature": self.domain_signature,
            "state": self.state,
            "instructions": self.instructions,
            "instructions_sha256": self.instructions_sha256,
            "firewall_allowed": bool(self.firewall_allowed),
            "firewall_receipt_sha256": self.firewall_receipt_sha256,
            "confidence": float(self.confidence),
            "scorecard_backed": bool(self.scorecard_backed),
            "overlays_jsonl_path": self.overlays_jsonl_path,
            "auto_promoted_ids": list(self.auto_promoted_ids),
            "auto_retired_ids": list(self.auto_retired_ids),
            "persisted": bool(self.persisted),
            "rationale": self.rationale,
            "resolved_utc": self.resolved_utc,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AutoOverlayResolutionV1:
        instructions = str(data.get("instructions", ""))
        return cls(
            overlay_id=str(data.get("overlay_id", "")),
            source=str(data.get("source", "abstained_generalist")),
            base_role=str(data.get("base_role", "builder")),
            archetype_id=str(data.get("archetype_id", "")),
            domain_signature=str(data.get("domain_signature", "")),
            state=str(data.get("state", "")),
            instructions=instructions,
            instructions_sha256=str(data.get("instructions_sha256", ""))
            or (_sha256_text(instructions) if instructions else ""),
            firewall_allowed=bool(data.get("firewall_allowed", True)),
            firewall_receipt_sha256=str(data.get("firewall_receipt_sha256", "")),
            confidence=_clamp(_as_float(data.get("confidence"), 0.0), 0.0, 1.0),
            scorecard_backed=bool(data.get("scorecard_backed", False)),
            overlays_jsonl_path=str(data.get("overlays_jsonl_path", "")),
            auto_promoted_ids=_as_str_tuple(data.get("auto_promoted_ids")),
            auto_retired_ids=_as_str_tuple(data.get("auto_retired_ids")),
            persisted=bool(data.get("persisted", False)),
            rationale=_clamp_rationale(str(data.get("rationale", ""))),
            resolved_utc=str(data.get("resolved_utc", "")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())


@dataclass(frozen=True)
class SquadMemberV1:
    """Immutable specialist member slot within a SquadBlueprintV1."""

    slot_suffix: str
    base_role: str
    overlay_id: str
    domain_focus: str
    owned_globs: tuple[str, ...] = ()
    level: str = "worker"
    instructions_delta: str = ""
    instructions_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.instructions_sha256 and self.instructions_delta:
            object.__setattr__(
                self, "instructions_sha256", _sha256_text(self.instructions_delta)
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot_suffix": self.slot_suffix,
            "base_role": self.base_role,
            "overlay_id": self.overlay_id,
            "domain_focus": self.domain_focus,
            "owned_globs": list(self.owned_globs),
            "level": self.level,
            "instructions_delta": self.instructions_delta,
            "instructions_sha256": self.instructions_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SquadMemberV1:
        delta = str(data.get("instructions_delta", ""))
        return cls(
            slot_suffix=str(data.get("slot_suffix", "")),
            base_role=str(data.get("base_role", "builder")),
            overlay_id=str(data.get("overlay_id", "")),
            domain_focus=str(data.get("domain_focus", "")),
            owned_globs=_as_str_tuple(data.get("owned_globs")),
            level=str(data.get("level", "worker")),
            instructions_delta=delta,
            instructions_sha256=str(data.get("instructions_sha256", ""))
            or (_sha256_text(delta) if delta else ""),
        )


@dataclass(frozen=True)
class SquadBlueprintV1:
    """Immutable versioned blueprint for an emergent specialist squad."""

    squad_id: str
    version: str
    domain_signature: str
    task_families: tuple[str, ...]
    state: str
    topology_mode: str
    members: tuple[SquadMemberV1, ...]
    parent_squad_sha256: str = ""
    causal_synergy_score: float = 0.0
    solo_baseline_pass_rate: float = 0.0
    squad_pass_rate: float = 0.0
    evidence_count: int = 0
    firewall_receipt_sha256: str = ""
    reason: str = ""
    expiry_utc: str = ""
    blueprint_sha256: str = ""
    created_utc: str = ""
    updated_utc: str = ""
    schema_version: str = "1.0"

    def _payload_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "squad_id": self.squad_id,
            "version": self.version,
            "domain_signature": self.domain_signature,
            "task_families": list(self.task_families),
            "state": self.state,
            "topology_mode": self.topology_mode,
            "members": [m.to_dict() for m in self.members],
            "parent_squad_sha256": self.parent_squad_sha256,
            "causal_synergy_score": float(self.causal_synergy_score),
            "solo_baseline_pass_rate": float(self.solo_baseline_pass_rate),
            "squad_pass_rate": float(self.squad_pass_rate),
            "evidence_count": int(self.evidence_count),
            "firewall_receipt_sha256": self.firewall_receipt_sha256,
            "reason": self.reason,
            "expiry_utc": self.expiry_utc,
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
        }

    def __post_init__(self) -> None:
        if not self.blueprint_sha256:
            object.__setattr__(
                self,
                "blueprint_sha256",
                canonical_json_sha256(self._payload_dict()),
            )

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_dict()
        payload["blueprint_sha256"] = self.blueprint_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SquadBlueprintV1:
        raw_members = data.get("members") or ()
        members = tuple(
            m if isinstance(m, SquadMemberV1) else SquadMemberV1.from_dict(m)
            for m in raw_members
        )
        return cls(
            squad_id=str(data.get("squad_id", "")),
            version=str(data.get("version", "1.0")),
            domain_signature=str(data.get("domain_signature", "")),
            task_families=_as_str_tuple(data.get("task_families")),
            state=str(data.get("state", "ACTIVE")),
            topology_mode=str(data.get("topology_mode", "horizontal_vertical")),
            members=members,
            parent_squad_sha256=str(data.get("parent_squad_sha256", "")),
            causal_synergy_score=_as_float(data.get("causal_synergy_score"), 0.0),
            solo_baseline_pass_rate=_as_float(data.get("solo_baseline_pass_rate"), 0.0),
            squad_pass_rate=_as_float(data.get("squad_pass_rate"), 0.0),
            evidence_count=max(0, _as_int(data.get("evidence_count"), 0)),
            firewall_receipt_sha256=str(data.get("firewall_receipt_sha256", "")),
            reason=str(data.get("reason", "")),
            expiry_utc=str(data.get("expiry_utc", "")),
            blueprint_sha256=str(data.get("blueprint_sha256", "")),
            created_utc=str(data.get("created_utc", "")),
            updated_utc=str(data.get("updated_utc", "")),
            schema_version=str(data.get("schema_version", "1.0")),
        )

    def canonical_sha256(self) -> str:
        return canonical_json_sha256(self.to_dict())

    def to_manifest_entries(
        self,
        *,
        epic_issue: str | int = "",
        ticket_issues: Sequence[str | int] = (),
        base_output_dir: str = "",
        parent_cid: str = "",
        model_by_level: Mapping[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Convert squad members into manifest conversation entries."""
        policy_tiers = load_banned_models_from_config(is_child=True)["tier_models"]
        tier_map: dict[str, str] = {
            k.lower(): str(v) for k, v in policy_tiers.items()
        }
        if model_by_level is not None:
            for k, v in model_by_level.items():
                tier_map[str(k).strip().lower()] = str(v).strip()
        tickets = [str(t) for t in ticket_issues if str(t).strip()]
        entries: list[dict[str, Any]] = []
        for idx, member in enumerate(self.members):
            lvl_key = _normalize_tier_key(member.level) or "worker"
            model_name = tier_map.get(lvl_key) or tier_map.get("worker", "gemini-helium-low")
            is_read_only = member.base_role in _READ_ONLY_ROLES or (
                member.base_role == "architect" and not member.owned_globs
            )
            axis = (
                "vertical"
                if member.base_role in ("architect", "verifier", "mutation_verifier", "coordinator", "integrator")
                or member.level in ("L2", "L3")
                else "horizontal"
            )
            entry: dict[str, Any] = {
                "slot_suffix": member.slot_suffix,
                "role": member.base_role,
                "base_role": member.base_role,
                "overlay_id": member.overlay_id,
                "squad_id": self.squad_id,
                "domain_focus": member.domain_focus,
                "owned_globs": list(member.owned_globs),
                "level": member.level,
                "model": model_name,
                "instructions_delta": member.instructions_delta,
                "instructions_sha256": member.instructions_sha256,
                "topology_mode": self.topology_mode,
                "traversal_axis": axis,
                "read_only": is_read_only,
            }
            if epic_issue != "":
                entry["epic_issue"] = str(epic_issue)
            if tickets:
                entry["ticket_issue"] = tickets[idx % len(tickets)]
                entry["ticket_issues"] = list(tickets)
            if base_output_dir:
                _sep = "/\\"
                entry["output_dir"] = f"{base_output_dir.rstrip(_sep)}/{member.slot_suffix}"
            if parent_cid:
                entry["parent_cid"] = parent_cid
            entries.append(entry)
        return entries
