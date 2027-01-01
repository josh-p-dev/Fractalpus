# wiring-exempt: reason=CW2 disjoint lane owns fractalpus/crystallizer/shadow_promoter.py; external CLI/MCP wiring queued in post-merge integration wave expiry=2027-03-31
"""Shadow-Verified Crystallizer Auto-Promotion & Strangler-Deleter Gate.

Enforces the strict monotonic promotion state machine:

    DRAFT -> SHADOW_VERIFIED -> PROMOTED -> RETIRED_LEGACY

A crystallized artifact may only invoke the strangler deleter after passing
differential equivalence verification (zero mismatches, 100% canonical parity,
non-empty replay corpus, verified oracle receipt when available) and
demonstrating measurable speedup or token improvement. Every promotion attempt
emits a canonically signed :class:`ShadowPromotionReceipt`.

Pure Python 3.10+ stdlib plus internal Fractalpus modules.
"""

from __future__ import annotations

import dataclasses
import hashlib
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.crystallizer.differential_oracle import (
    DifferentialOracleReport,
    canonical_json_bytes,
    verify_oracle_receipt,
)
from fractalpus.crystallizer.strangler_deleter import (
    DeletionCandidate,
    StranglerRollbackReceipt,
    plan_strangler_deletion,
)
from fractalpus.fs_atomic import atomic_write_json

__all__ = [
    "ALLOWED_PROMOTION_TRANSITIONS",
    "PromotionState",
    "ShadowPromotionReceipt",
    "promote_crystallized_artifact",
    "transition_promotion_state",
    "verify_shadow_promotion_receipt",
]


class PromotionState(str, Enum):
    """Monotonic lifecycle states for shadow-verified crystallizer promotion."""

    DRAFT = "DRAFT"
    SHADOW_VERIFIED = "SHADOW_VERIFIED"
    PROMOTED = "PROMOTED"
    RETIRED_LEGACY = "RETIRED_LEGACY"


ALLOWED_PROMOTION_TRANSITIONS: dict[PromotionState, frozenset[PromotionState]] = {
    PromotionState.DRAFT: frozenset({PromotionState.SHADOW_VERIFIED}),
    PromotionState.SHADOW_VERIFIED: frozenset({PromotionState.PROMOTED}),
    PromotionState.PROMOTED: frozenset({PromotionState.RETIRED_LEGACY}),
    PromotionState.RETIRED_LEGACY: frozenset(),
}


def transition_promotion_state(
    current: PromotionState,
    target: PromotionState,
) -> PromotionState:
    """Validate and perform a single monotonic promotion state transition.

    Raises :class:`ValueError` on invalid types or disallowed transitions
    (including self-transitions, skips, and backwards transitions).
    """
    if not isinstance(current, PromotionState) or not isinstance(target, PromotionState):
        raise ValueError(  # noqa: TRY004
            f"Promotion state transition requires PromotionState values; "
            f"got current={type(current).__name__}, target={type(target).__name__}"
        )
    allowed = ALLOWED_PROMOTION_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise ValueError(
            f"Disallowed promotion state transition: {current.value} -> {target.value}"
        )
    return target


def _core_receipt_payload(
    *,
    promoted: bool,
    reason: str,
    state: PromotionState,
    transitions: tuple[PromotionState, ...],
    parity: float,
    total_vectors: int,
    exact_matches: int,
    mismatch_count: int,
    canonical_equivalence: bool,
    speedup_ratio: float,
    token_improvement: float,
    deleter_invoked: bool,
    oracle_report_sha256: str,
    candidate_id: str,
    deleter_result: dict[str, Any] | None,
) -> dict[str, Any]:
    """Return the canonical payload dict covered by ``receipt_sha256``."""
    return {
        "promoted": promoted,
        "reason": reason,
        "state": state.value,
        "transitions": [s.value for s in transitions],
        "parity": parity,
        "total_vectors": total_vectors,
        "exact_matches": exact_matches,
        "mismatch_count": mismatch_count,
        "canonical_equivalence": canonical_equivalence,
        "speedup_ratio": speedup_ratio,
        "token_improvement": token_improvement,
        "deleter_invoked": deleter_invoked,
        "oracle_report_sha256": oracle_report_sha256,
        "candidate_id": candidate_id,
        "deleter_result": dict(deleter_result) if deleter_result is not None else None,
    }


def _compute_receipt_sha256(payload: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_json_bytes(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ShadowPromotionReceipt:
    """Immutable signed receipt emitted by :func:`promote_crystallized_artifact`."""

    promoted: bool
    reason: str
    state: PromotionState
    transitions: tuple[PromotionState, ...]
    parity: float
    total_vectors: int
    exact_matches: int
    mismatch_count: int
    canonical_equivalence: bool
    speedup_ratio: float
    token_improvement: float
    deleter_invoked: bool
    oracle_report_sha256: str
    receipt_sha256: str
    receipt_path: str | None = None
    candidate_id: str = ""
    deleter_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-compatible dictionary."""
        return {
            "promoted": self.promoted,
            "reason": self.reason,
            "state": self.state.value,
            "transitions": [s.value for s in self.transitions],
            "parity": self.parity,
            "total_vectors": self.total_vectors,
            "exact_matches": self.exact_matches,
            "mismatch_count": self.mismatch_count,
            "canonical_equivalence": self.canonical_equivalence,
            "speedup_ratio": self.speedup_ratio,
            "token_improvement": self.token_improvement,
            "deleter_invoked": self.deleter_invoked,
            "oracle_report_sha256": self.oracle_report_sha256,
            "receipt_sha256": self.receipt_sha256,
            "receipt_path": self.receipt_path,
            "candidate_id": self.candidate_id,
            "deleter_result": (
                dict(self.deleter_result) if self.deleter_result is not None else None
            ),
        }


def verify_shadow_promotion_receipt(
    receipt: ShadowPromotionReceipt,
) -> tuple[bool, str]:
    """Verify the SHA-256 signature and promotion invariants of a receipt."""
    payload = _core_receipt_payload(
        promoted=receipt.promoted,
        reason=receipt.reason,
        state=receipt.state,
        transitions=receipt.transitions,
        parity=receipt.parity,
        total_vectors=receipt.total_vectors,
        exact_matches=receipt.exact_matches,
        mismatch_count=receipt.mismatch_count,
        canonical_equivalence=receipt.canonical_equivalence,
        speedup_ratio=receipt.speedup_ratio,
        token_improvement=receipt.token_improvement,
        deleter_invoked=receipt.deleter_invoked,
        oracle_report_sha256=receipt.oracle_report_sha256,
        candidate_id=receipt.candidate_id,
        deleter_result=receipt.deleter_result,
    )
    expected_sha256 = _compute_receipt_sha256(payload)
    if receipt.receipt_sha256 != expected_sha256:
        return False, "receipt_sha256_mismatch"

    if receipt.promoted is True:
        if receipt.total_vectors <= 0:
            return False, "empty_replay_corpus"
        if receipt.parity != 1.0:
            return False, "parity_not_one"
        if receipt.exact_matches != receipt.total_vectors:
            return False, "exact_matches_mismatch"
        if receipt.mismatch_count != 0:
            return False, "nonzero_mismatches"
        if receipt.canonical_equivalence is not True:
            return False, "canonical_equivalence_false"
        if not (receipt.speedup_ratio > 1.0 or receipt.token_improvement > 0.0):
            return False, "no_measurable_improvement"
        if receipt.deleter_invoked is not True:
            return False, "deleter_not_invoked"
        if receipt.state != PromotionState.RETIRED_LEGACY:
            return False, "invalid_promoted_state"

    return True, "verified"


def _extract_candidate_id(candidate: Any) -> str:
    if isinstance(candidate, DeletionCandidate):
        return candidate.module_path
    if isinstance(candidate, Mapping):
        for key in ("module_path", "candidate_id", "name"):
            value = candidate.get(key)
            if isinstance(value, str):
                return value
    return ""


def _as_non_bool_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        raise TypeError(f"Expected int, got bool: {value!r}")
    if value is None:
        return default
    return int(value)


def _as_non_bool_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        raise TypeError(f"Expected float, got bool: {value!r}")
    if value is None:
        return default
    return float(value)


def _finalize_receipt(
    *,
    promoted: bool,
    reason: str,
    state: PromotionState,
    transitions: list[PromotionState],
    parity: float,
    total_vectors: int,
    exact_matches: int,
    mismatch_count: int,
    canonical_equivalence: bool,
    speedup_ratio: float,
    token_improvement: float,
    deleter_invoked: bool,
    oracle_report_sha256: str,
    candidate_id: str,
    deleter_result: dict[str, Any] | None,
    receipt_path: Path | str | None,
    ops_dir: Path | str | None,
) -> ShadowPromotionReceipt:
    transitions_tuple = tuple(transitions)
    payload = _core_receipt_payload(
        promoted=promoted,
        reason=reason,
        state=state,
        transitions=transitions_tuple,
        parity=parity,
        total_vectors=total_vectors,
        exact_matches=exact_matches,
        mismatch_count=mismatch_count,
        canonical_equivalence=canonical_equivalence,
        speedup_ratio=speedup_ratio,
        token_improvement=token_improvement,
        deleter_invoked=deleter_invoked,
        oracle_report_sha256=oracle_report_sha256,
        candidate_id=candidate_id,
        deleter_result=deleter_result,
    )
    receipt_sha256 = _compute_receipt_sha256(payload)

    target_path: Path | None = None
    if receipt_path is not None:
        target_path = Path(receipt_path)
    elif ops_dir is not None:
        target_path = Path(ops_dir) / f"shadow_promotion_{receipt_sha256[:12]}.json"

    persisted_path: str | None = None
    if target_path is not None:
        receipt = ShadowPromotionReceipt(
            promoted=promoted,
            reason=reason,
            state=state,
            transitions=transitions_tuple,
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            deleter_invoked=deleter_invoked,
            oracle_report_sha256=oracle_report_sha256,
            receipt_sha256=receipt_sha256,
            receipt_path=str(target_path),
            candidate_id=candidate_id,
            deleter_result=dict(deleter_result) if deleter_result is not None else None,
        )
        atomic_write_json(target_path, receipt.to_dict())
        persisted_path = str(target_path)
        return dataclasses.replace(receipt, receipt_path=persisted_path)

    return ShadowPromotionReceipt(
        promoted=promoted,
        reason=reason,
        state=state,
        transitions=transitions_tuple,
        parity=parity,
        total_vectors=total_vectors,
        exact_matches=exact_matches,
        mismatch_count=mismatch_count,
        canonical_equivalence=canonical_equivalence,
        speedup_ratio=speedup_ratio,
        token_improvement=token_improvement,
        deleter_invoked=deleter_invoked,
        oracle_report_sha256=oracle_report_sha256,
        receipt_sha256=receipt_sha256,
        receipt_path=persisted_path,
        candidate_id=candidate_id,
        deleter_result=dict(deleter_result) if deleter_result is not None else None,
    )


def promote_crystallized_artifact(
    candidate: Any,
    oracle_fn: Callable[[Any], Any],
    deleter_fn: Callable[[Any], Any],
    *,
    receipt_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
    min_speedup_ratio: float = 1.0,
) -> ShadowPromotionReceipt:
    """Evaluate a crystallized candidate through shadow verification and promotion.

    Enforces fail-closed semantics: ``deleter_fn`` is never invoked unless the
    oracle report is valid, non-empty, 100% canonically equivalent with zero
    mismatches, shows measurable improvement, and (for ``DeletionCandidate``
    with a ``DifferentialOracleReport``) passes ``plan_strangler_deletion``.
    """
    if isinstance(min_speedup_ratio, bool) or not isinstance(
        min_speedup_ratio, (int, float)
    ):
        raise ValueError(  # noqa: TRY004
            f"min_speedup_ratio must be a finite float/int >= 1.0, got {min_speedup_ratio!r}"
        )
    min_speedup = float(min_speedup_ratio)
    if not math.isfinite(min_speedup) or min_speedup < 1.0:
        raise ValueError(
            f"min_speedup_ratio must be a finite float/int >= 1.0, got {min_speedup_ratio!r}"
        )

    state = PromotionState.DRAFT
    transitions: list[PromotionState] = [state]
    candidate_id = _extract_candidate_id(candidate)

    def _fail(
        reason: str,
        *,
        parity: float = 0.0,
        total_vectors: int = 0,
        exact_matches: int = 0,
        mismatch_count: int = 0,
        canonical_equivalence: bool = False,
        speedup_ratio: float = 0.0,
        token_improvement: float = 0.0,
        deleter_invoked: bool = False,
        oracle_report_sha256: str = "",
        deleter_result: dict[str, Any] | None = None,
    ) -> ShadowPromotionReceipt:
        return _finalize_receipt(
            promoted=False,
            reason=reason,
            state=state,
            transitions=transitions,
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            deleter_invoked=deleter_invoked,
            oracle_report_sha256=oracle_report_sha256,
            candidate_id=candidate_id,
            deleter_result=deleter_result,
            receipt_path=receipt_path,
            ops_dir=ops_dir,
        )

    try:
        oracle_result = oracle_fn(candidate)
    except Exception as exc:  # noqa: BLE001
        return _fail(f"oracle_error:{type(exc).__name__}")

    if isinstance(oracle_result, DifferentialOracleReport):
        total_vectors = oracle_result.total_vectors
        exact_matches = oracle_result.exact_matches
        mismatch_count = len(oracle_result.mismatches)
        canonical_equivalence = oracle_result.canonical_equivalence
        speedup_ratio = float(oracle_result.speedup_ratio)
        token_improvement = 0.0
        oracle_report_sha256 = oracle_result.report_sha256
        oracle_passed = oracle_result.passed
        parity = exact_matches / total_vectors if total_vectors > 0 else 0.0
    elif isinstance(oracle_result, Mapping):
        try:
            total_vectors = _as_non_bool_int(oracle_result.get("total_vectors"), 0)
            exact_matches = _as_non_bool_int(oracle_result.get("exact_matches"), 0)
            raw_mismatches = oracle_result.get("mismatch_count")
            if raw_mismatches is not None:
                mismatch_count = _as_non_bool_int(raw_mismatches, 0)
            elif "mismatches" in oracle_result and oracle_result["mismatches"] is not None:
                mismatch_count = len(oracle_result["mismatches"])
            else:
                mismatch_count = 0
            speedup_ratio = _as_non_bool_float(oracle_result.get("speedup_ratio"), 1.0)
            token_improvement = _as_non_bool_float(
                oracle_result.get("token_improvement"), 0.0
            )
            provided_parity = oracle_result.get("parity")
            provided_parity_float = (
                _as_non_bool_float(provided_parity, 0.0)
                if provided_parity is not None
                else None
            )
        except (TypeError, ValueError):
            return _fail("invalid_oracle_report")

        raw_canon = oracle_result.get("canonical_equivalence")
        if raw_canon is None:
            canonical_equivalence = (
                mismatch_count == 0
                and exact_matches == total_vectors
                and total_vectors > 0
            )
        else:
            canonical_equivalence = bool(raw_canon)

        oracle_report_sha256 = str(oracle_result.get("oracle_report_sha256", ""))
        oracle_passed = oracle_result.get("oracle_passed", oracle_result.get("passed", True))
        parity = exact_matches / total_vectors if total_vectors > 0 else 0.0
        if (
            total_vectors > 0
            and provided_parity_float is not None
            and (not math.isfinite(provided_parity_float) or provided_parity_float != 1.0)
        ):
            return _fail(
                "non_finite_metric"
                if not math.isfinite(provided_parity_float)
                else "differential_divergence",
                parity=parity,
                total_vectors=total_vectors,
                exact_matches=exact_matches,
                mismatch_count=mismatch_count,
                canonical_equivalence=canonical_equivalence,
                speedup_ratio=speedup_ratio,
                token_improvement=token_improvement,
                oracle_report_sha256=oracle_report_sha256,
            )
    else:
        return _fail("invalid_oracle_report")

    if total_vectors <= 0:
        return _fail(
            "empty_replay_corpus",
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            oracle_report_sha256=oracle_report_sha256,
        )

    if (
        not math.isfinite(speedup_ratio)
        or not math.isfinite(token_improvement)
        or not math.isfinite(parity)
    ):
        return _fail(
            "non_finite_metric",
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            oracle_report_sha256=oracle_report_sha256,
        )

    if (
        mismatch_count > 0
        or exact_matches != total_vectors
        or parity < 1.0
        or not canonical_equivalence
    ):
        return _fail(
            "differential_divergence",
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            oracle_report_sha256=oracle_report_sha256,
        )

    if isinstance(oracle_result, DifferentialOracleReport):
        ok, why = verify_oracle_receipt(oracle_result)
        if not ok:
            return _fail(
                f"oracle_receipt_invalid:{why}",
                parity=parity,
                total_vectors=total_vectors,
                exact_matches=exact_matches,
                mismatch_count=mismatch_count,
                canonical_equivalence=canonical_equivalence,
                speedup_ratio=speedup_ratio,
                token_improvement=token_improvement,
                oracle_report_sha256=oracle_report_sha256,
            )

    if oracle_passed is not True:
        return _fail(
            "oracle_gate_failed",
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            oracle_report_sha256=oracle_report_sha256,
        )

    state = transition_promotion_state(state, PromotionState.SHADOW_VERIFIED)
    transitions.append(state)

    has_speedup = speedup_ratio > min_speedup
    has_token = token_improvement > 0.0
    if not (has_speedup or has_token):
        return _fail(
            "no_measurable_improvement",
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            oracle_report_sha256=oracle_report_sha256,
        )

    if isinstance(candidate, DeletionCandidate) and isinstance(
        oracle_result, DifferentialOracleReport
    ):
        effective = dataclasses.replace(candidate, oracle_report=oracle_result)
        manifest = plan_strangler_deletion([effective], ops_dir=ops_dir)
        if manifest.status != "approved_delete":
            block_reason = manifest.blocked_paths.get(candidate.module_path, "blocked")
            return _fail(
                f"strangler_plan_blocked:{block_reason}",
                parity=parity,
                total_vectors=total_vectors,
                exact_matches=exact_matches,
                mismatch_count=mismatch_count,
                canonical_equivalence=canonical_equivalence,
                speedup_ratio=speedup_ratio,
                token_improvement=token_improvement,
                oracle_report_sha256=oracle_report_sha256,
            )

    state = transition_promotion_state(state, PromotionState.PROMOTED)
    transitions.append(state)

    deleter_result_dict: dict[str, Any] | None = None
    try:
        res = deleter_fn(candidate)
    except Exception as exc:  # noqa: BLE001
        return _fail(
            f"deleter_error:{type(exc).__name__}",
            parity=parity,
            total_vectors=total_vectors,
            exact_matches=exact_matches,
            mismatch_count=mismatch_count,
            canonical_equivalence=canonical_equivalence,
            speedup_ratio=speedup_ratio,
            token_improvement=token_improvement,
            deleter_invoked=True,
            oracle_report_sha256=oracle_report_sha256,
        )

    if isinstance(res, StranglerRollbackReceipt):
        deleter_result_dict = res.to_dict()
        if res.status != "deleted":
            return _fail(
                "deleter_blocked",
                parity=parity,
                total_vectors=total_vectors,
                exact_matches=exact_matches,
                mismatch_count=mismatch_count,
                canonical_equivalence=canonical_equivalence,
                speedup_ratio=speedup_ratio,
                token_improvement=token_improvement,
                deleter_invoked=True,
                oracle_report_sha256=oracle_report_sha256,
                deleter_result=deleter_result_dict,
            )
    elif isinstance(res, Mapping):
        deleter_result_dict = dict(res)
    elif hasattr(res, "to_dict") and callable(res.to_dict):
        deleter_result_dict = res.to_dict()

    state = transition_promotion_state(state, PromotionState.RETIRED_LEGACY)
    transitions.append(state)

    return _finalize_receipt(
        promoted=True,
        reason="promoted",
        state=state,
        transitions=transitions,
        parity=parity,
        total_vectors=total_vectors,
        exact_matches=exact_matches,
        mismatch_count=mismatch_count,
        canonical_equivalence=canonical_equivalence,
        speedup_ratio=speedup_ratio,
        token_improvement=token_improvement,
        deleter_invoked=True,
        oracle_report_sha256=oracle_report_sha256,
        candidate_id=candidate_id,
        deleter_result=deleter_result_dict,
        receipt_path=receipt_path,
        ops_dir=ops_dir,
    )
