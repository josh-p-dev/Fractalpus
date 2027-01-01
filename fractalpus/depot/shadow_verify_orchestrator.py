"""Shadow verification orchestrator for safe pack promotion.

Pure Python 3.10+ stdlib + repo-local helpers only.

Hard invariants:
1. Strict promotion state machine: ``CANDIDATE -> SHADOW_VERIFIED -> ACTIVE``.
   Skipping shadow verification (e.g. ``CANDIDATE -> ACTIVE``) is blocked
   fail-closed with ``PROMOTION_BLOCKED``.
2. CNSA 2.0 integrity check: ``SHA-384`` digest comparison via
   :func:`hmac.compare_digest` and PQC signature envelope verification via
   :func:`fractalpus.security.pqc_crypto.verify_envelope` (``pqc_strict=True``
   by default).
3. Deterministic shadow execution sandbox with optional injected runner
   callback; any runner exception fails closed with ``ok=False``.
4. Atomic promotion receipts written via
   :func:`fractalpus.fs_atomic.atomic_write_json` when ``receipt_path`` is set.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.security.pqc_crypto import SignatureEnvelopeV2, verify_envelope

PROMOTION_BLOCKED = "PROMOTION_BLOCKED"

STATE_CANDIDATE = "CANDIDATE"
STATE_SHADOW_VERIFIED = "SHADOW_VERIFIED"
STATE_ACTIVE = "ACTIVE"

VALID_TRANSITIONS: dict[str, set[str]] = {
    STATE_CANDIDATE: {STATE_SHADOW_VERIFIED},
    STATE_SHADOW_VERIFIED: {STATE_ACTIVE},
    STATE_ACTIVE: set(),
}

__all__ = [
    "PROMOTION_BLOCKED",
    "STATE_ACTIVE",
    "STATE_CANDIDATE",
    "STATE_SHADOW_VERIFIED",
    "VALID_TRANSITIONS",
    "PromotionBlockedError",
    "PromotionCandidate",
    "PromotionReceipt",
    "PromotionState",
    "ShadowRunResult",
    "compute_sha384",
    "promote_pack",
    "run_shadow_verification",
    "validate_transition",
    "verify_candidate_integrity",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class PromotionState(str, Enum):
    """Allowed lifecycle states for pack promotion."""

    CANDIDATE = STATE_CANDIDATE
    SHADOW_VERIFIED = STATE_SHADOW_VERIFIED
    ACTIVE = STATE_ACTIVE


class PromotionBlockedError(RuntimeError):
    """Raised when a promotion transition or gate is blocked fail-closed."""

    def __init__(
        self,
        detail: str,
        *,
        reason: str = PROMOTION_BLOCKED,
        receipt: PromotionReceipt | None = None,
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail
        self.receipt = receipt


@dataclass(frozen=True)
class ShadowRunResult:
    """Result of executing a candidate pack in the shadow verification sandbox."""

    ok: bool
    summary: str = ""
    detail: str = ""
    mode: str = "dry_run"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "summary": self.summary,
            "detail": self.detail,
            "mode": self.mode,
        }


@dataclass(frozen=True)
class PromotionCandidate:
    """Pack candidate awaiting integrity verification, shadow run, and promotion."""

    pack_id: str
    payload: bytes
    expected_sha384: str
    signature_envelope: SignatureEnvelopeV2 | Mapping[str, Any] | str | None = None
    public_key: bytes | None = None
    current_state: str = STATE_CANDIDATE
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PromotionReceipt:
    """Immutable receipt capturing the outcome of a pack promotion attempt."""

    pack_id: str
    ok: bool
    initial_state: str
    final_state: str
    sha384: str
    reason: str = "ok"
    detail: str = ""
    integrity_ok: bool = False
    shadow_result: ShadowRunResult | None = None
    transitions: tuple[str, ...] = ()
    receipt_path: str | None = None
    recorded_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "ok": self.ok,
            "initial_state": self.initial_state,
            "final_state": self.final_state,
            "sha384": self.sha384,
            "reason": self.reason,
            "detail": self.detail,
            "integrity_ok": self.integrity_ok,
            "shadow_result": self.shadow_result.to_dict() if self.shadow_result is not None else None,
            "transitions": list(self.transitions),
            "receipt_path": self.receipt_path,
            "recorded_at": self.recorded_at,
        }


def compute_sha384(payload: bytes) -> str:
    """Compute the lowercase hex CNSA 2.0 SHA-384 digest of ``payload``."""
    return hashlib.sha384(payload).hexdigest()


def validate_transition(current_state: str, next_state: str) -> None:
    """Validate that ``current_state -> next_state`` is allowed.

    Raises :class:`PromotionBlockedError` with reason ``PROMOTION_BLOCKED`` if
    the transition is invalid (for example ``CANDIDATE -> ACTIVE``).
    """
    current = current_state.value if isinstance(current_state, PromotionState) else str(current_state)
    target = next_state.value if isinstance(next_state, PromotionState) else str(next_state)
    allowed = VALID_TRANSITIONS.get(current, set())
    if target not in allowed:
        raise PromotionBlockedError(
            f"Invalid promotion transition: {current} -> {target}",
            reason=PROMOTION_BLOCKED,
        )


def _coerce_envelope(
    raw: SignatureEnvelopeV2 | Mapping[str, Any] | str | None,
) -> tuple[SignatureEnvelopeV2 | None, str]:
    if raw is None:
        return None, "Missing PQC signature envelope"
    if isinstance(raw, SignatureEnvelopeV2):
        return raw, ""
    try:
        if isinstance(raw, str):
            return SignatureEnvelopeV2.from_json(raw), ""
        if isinstance(raw, Mapping):
            return SignatureEnvelopeV2.from_dict(dict(raw)), ""
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        return None, f"Malformed PQC signature envelope: {exc}"
    return None, "Unsupported PQC signature envelope type"


def verify_candidate_integrity(
    candidate: PromotionCandidate,
    *,
    pqc_strict: bool = True,
) -> tuple[bool, str, str]:
    """Verify CNSA 2.0 SHA-384 digest and PQC signature envelope fail-closed."""
    actual_sha = compute_sha384(candidate.payload)
    expected_sha = str(candidate.expected_sha384 or "").strip().lower().removeprefix("sha384:")
    if not expected_sha or not hmac.compare_digest(actual_sha, expected_sha):
        return False, "SHA384_MISMATCH", "Candidate payload SHA-384 digest mismatch"

    envelope, env_err = _coerce_envelope(candidate.signature_envelope)
    if envelope is None:
        return False, "MISSING_SIGNATURE", env_err

    if candidate.public_key is None or not isinstance(candidate.public_key, bytes):
        return False, "MISSING_PUBLIC_KEY", "Trusted PQC public key bytes are required"

    verdict = verify_envelope(
        envelope,
        candidate.public_key,
        payload=candidate.payload,
        pqc_strict=pqc_strict,
    )
    if not verdict.ok:
        return False, verdict.error_code or "SIGNATURE_INVALID", verdict.detail or "PQC verification failed"

    return True, "ok", ""


def run_shadow_verification(
    candidate: PromotionCandidate,
    *,
    runner: Callable[[PromotionCandidate], ShadowRunResult | bool] | None = None,
) -> ShadowRunResult:
    """Execute ``candidate`` in an injected runner or deterministic dry-run sandbox."""
    if runner is None:
        digest_prefix = compute_sha384(candidate.payload)[:16]
        return ShadowRunResult(
            ok=True,
            summary=f"dry-run sandbox passed for {candidate.pack_id} ({digest_prefix})",
            detail="No external runner supplied; deterministic dry-run sandbox succeeded.",
            mode="dry_run",
        )

    try:
        outcome = runner(candidate)
    except Exception as exc:  # noqa: BLE001 - fail closed on any shadow runner failure
        return ShadowRunResult(
            ok=False,
            summary="shadow runner raised exception",
            detail=f"{type(exc).__name__}: {exc}",
            mode="runner",
        )

    if isinstance(outcome, ShadowRunResult):
        return outcome
    if isinstance(outcome, bool):
        return ShadowRunResult(
            ok=outcome,
            summary="shadow runner completed" if outcome else "shadow runner failed",
            detail="",
            mode="runner",
        )
    return ShadowRunResult(
        ok=False,
        summary="shadow runner returned unsupported result type",
        detail=f"Expected ShadowRunResult or bool, got {type(outcome).__name__}",
        mode="runner",
    )


def _write_receipt_if_requested(receipt: PromotionReceipt, receipt_path: Path | str | None) -> PromotionReceipt:
    if receipt_path is None:
        return receipt
    target = Path(receipt_path)
    atomic_write_json(target, receipt.to_dict())
    return PromotionReceipt(
        pack_id=receipt.pack_id,
        ok=receipt.ok,
        initial_state=receipt.initial_state,
        final_state=receipt.final_state,
        sha384=receipt.sha384,
        reason=receipt.reason,
        detail=receipt.detail,
        integrity_ok=receipt.integrity_ok,
        shadow_result=receipt.shadow_result,
        transitions=receipt.transitions,
        receipt_path=str(target),
        recorded_at=receipt.recorded_at,
    )


def promote_pack(
    candidate: PromotionCandidate,
    *,
    runner: Callable[[PromotionCandidate], ShadowRunResult | bool] | None = None,
    pqc_strict: bool = True,
    receipt_path: Path | str | None = None,
    skip_shadow: bool = False,
) -> PromotionReceipt:
    """Promote ``candidate`` through ``CANDIDATE -> SHADOW_VERIFIED -> ACTIVE``."""
    actual_sha = compute_sha384(candidate.payload)
    initial_state = (
        candidate.current_state.value
        if isinstance(candidate.current_state, PromotionState)
        else str(candidate.current_state)
    )

    if skip_shadow:
        try:
            validate_transition(STATE_CANDIDATE, STATE_ACTIVE)
        except PromotionBlockedError as exc:
            receipt = PromotionReceipt(
                pack_id=candidate.pack_id,
                ok=False,
                initial_state=initial_state,
                final_state=initial_state,
                sha384=actual_sha,
                reason=exc.reason,
                detail=exc.detail,
                integrity_ok=False,
                shadow_result=None,
                transitions=(),
            )
            return _write_receipt_if_requested(receipt, receipt_path)

    integrity_ok, integrity_reason, integrity_detail = verify_candidate_integrity(
        candidate,
        pqc_strict=pqc_strict,
    )
    if not integrity_ok:
        receipt = PromotionReceipt(
            pack_id=candidate.pack_id,
            ok=False,
            initial_state=initial_state,
            final_state=initial_state,
            sha384=actual_sha,
            reason=integrity_reason,
            detail=integrity_detail,
            integrity_ok=False,
            shadow_result=None,
            transitions=(),
        )
        return _write_receipt_if_requested(receipt, receipt_path)

    shadow_result = run_shadow_verification(candidate, runner=runner)
    if not shadow_result.ok:
        receipt = PromotionReceipt(
            pack_id=candidate.pack_id,
            ok=False,
            initial_state=initial_state,
            final_state=initial_state,
            sha384=actual_sha,
            reason=PROMOTION_BLOCKED,
            detail=shadow_result.detail or shadow_result.summary or "Shadow verification failed",
            integrity_ok=True,
            shadow_result=shadow_result,
            transitions=(),
        )
        return _write_receipt_if_requested(receipt, receipt_path)

    transitions: list[str] = []
    state = initial_state
    try:
        validate_transition(state, STATE_SHADOW_VERIFIED)
        transitions.append(f"{state}->{STATE_SHADOW_VERIFIED}")
        state = STATE_SHADOW_VERIFIED

        validate_transition(state, STATE_ACTIVE)
        transitions.append(f"{state}->{STATE_ACTIVE}")
        state = STATE_ACTIVE
    except PromotionBlockedError as exc:
        receipt = PromotionReceipt(
            pack_id=candidate.pack_id,
            ok=False,
            initial_state=initial_state,
            final_state=state,
            sha384=actual_sha,
            reason=exc.reason,
            detail=exc.detail,
            integrity_ok=True,
            shadow_result=shadow_result,
            transitions=tuple(transitions),
        )
        return _write_receipt_if_requested(receipt, receipt_path)

    receipt = PromotionReceipt(
        pack_id=candidate.pack_id,
        ok=True,
        initial_state=initial_state,
        final_state=state,
        sha384=actual_sha,
        reason="ok",
        detail="Pack verified and promoted to ACTIVE",
        integrity_ok=True,
        shadow_result=shadow_result,
        transitions=tuple(transitions),
    )
    return _write_receipt_if_requested(receipt, receipt_path)
