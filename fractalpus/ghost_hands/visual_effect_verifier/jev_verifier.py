"""Hosted-Jev Vision visual effect verifier for Ghost Hands actions.

Combines a cheap local pixel/dHash delta check (`.diff_hash`) with a
hosted Jev Vision `noul` verification call (`fractalpus.jev_adapter.ask_pack`)
and emits privacy-safe JSONL receipts (`.receipts`).
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .diff_hash import FrameDelta, compute_frame_delta
from .receipts import (
    VisualEffectReceipt,
    append_visual_effect_receipt,
    recommend_next_action,
)

ALLOWED_CAPTURE_PROVENANCES: frozenset[str] = frozenset(
    {"isolated_hdesk_hwnd", "sandbox_browser_tab", "repo_static_asset"}
)
DEFAULT_CAPTURE_PROVENANCE: str = "isolated_hdesk_hwnd"

HARD_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "missing_api_key",
        "invalid_api_key",
        "auth_error",
        "privacy_egress_blocked",
        "invalid_state",
        "invalid_request",
    }
)
PRE_HTTP_FAILURE_CODES: frozenset[str] = frozenset(
    {
        "missing_api_key",
        "privacy_egress_blocked",
        "invalid_state",
        "invalid_request",
        "budget_exceeded",
    }
)

_DEFAULT_JEV_LEDGER_PATH = ".ops/jev_receipts.jsonl"
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[=:]\s*['\"]?[^\s'\",;&]+"),
)
_NOUL_VALUE_KEYS: tuple[str, ...] = ("value", "probability", "p", "noul")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _load_bytes(source: Path | str | bytes) -> bytes:
    if isinstance(source, bytes):
        return source
    return Path(source).read_bytes()


def _redact_error_summary(text: Any) -> str | None:
    if text is None:
        return None
    raw = str(text)
    if not raw:
        return ""
    try:
        from fractalpus.jev_receipts import redact_error_summary  # type: ignore[import-not-found]

        return str(redact_error_summary(raw))
    except Exception:  # noqa: BLE001 - fall back to regex redaction so secrets never leak
        redacted = raw
        for pat in _SECRET_PATTERNS:
            if pat.pattern.startswith("(?i)\\b(api"):
                redacted = pat.sub(r"\1=[REDACTED]", redacted)
            elif "Bearer" in pat.pattern:
                redacted = pat.sub("Bearer [REDACTED]", redacted)
            else:
                redacted = pat.sub("[REDACTED]", redacted)
        return redacted


def _default_jev_caller(
    state: dict[str, Any],
    questions: list[dict[str, Any]],
    **kwargs: Any,
) -> Any:
    from fractalpus.jev_adapter import ask_pack  # type: ignore[import-not-found]

    return ask_pack(state, questions, **kwargs)


def _coerce_probability(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    if math.isnan(fval) or math.isinf(fval):
        return None
    if fval < 0.0 or fval > 1.0:
        return None
    return fval


def _extract_from_mapping(mapping: dict[str, Any], qid: str) -> float | None:
    if qid in mapping:
        entry = mapping[qid]
        scalar = _coerce_probability(entry)
        if scalar is not None:
            return scalar
        if isinstance(entry, dict):
            for key in _NOUL_VALUE_KEYS:
                if key in entry:
                    nested = _coerce_probability(entry[key])
                    if nested is not None:
                        return nested
    for key in _NOUL_VALUE_KEYS:
        if key in mapping:
            nested = _coerce_probability(mapping[key])
            if nested is not None:
                return nested
    return None


def _parse_noul_confidence(answer: Any, qid: str = "effect_verified") -> float | None:
    """Parse a Jev Vision `noul` confidence in [0.0, 1.0] from flexible payload shapes."""
    scalar = _coerce_probability(answer)
    if scalar is not None:
        return scalar

    if not isinstance(answer, dict):
        return None

    if "answers" in answer:
        answers = answer["answers"]
        if isinstance(answers, dict):
            parsed = _extract_from_mapping(answers, qid)
            if parsed is not None:
                return parsed
        elif isinstance(answers, list):
            for item in answers:
                if isinstance(item, dict) and item.get("id") == qid:
                    for key in _NOUL_VALUE_KEYS:
                        if key in item:
                            parsed = _coerce_probability(item[key])
                            if parsed is not None:
                                return parsed
            return None

    return _extract_from_mapping(answer, qid)


def _build_receipt(
    *,
    delta: FrameDelta,
    expected_effect: str,
    effect_verified: bool,
    action: str,
    reason: str,
    jev_receipt_id: str | None,
    hosted_api_called: bool,
    model: str | None,
    confidence: float | None,
    latency_ms: float,
    retry_count: int,
    max_retries: int,
    error: str | None,
    receipt_ledger_path: Path | str | None,
) -> VisualEffectReceipt:
    receipt = VisualEffectReceipt(
        timestamp_utc=_utc_now_iso(),
        before_hash=delta.before_hash,
        after_hash=delta.after_hash,
        before_phash=delta.before_phash,
        after_phash=delta.after_phash,
        changed_ratio=delta.changed_ratio,
        roi_delta=delta.roi_delta,
        expected_effect=expected_effect,
        effect_verified=effect_verified,
        action=action,
        reason=reason,
        jev_receipt_id=jev_receipt_id,
        hosted_api_called=hosted_api_called,
        model=model,
        confidence=confidence,
        latency_ms=round(max(0.0, latency_ms), 3),
        retry_count=retry_count,
        max_retries=max_retries,
        error=error,
    )
    if receipt_ledger_path is not None:
        append_visual_effect_receipt(receipt, receipt_ledger_path)
    return receipt


def verify_visual_effect(
    before: Path | str | bytes,
    after: Path | str | bytes,
    expected_effect: str,
    *,
    roi: tuple[int, int, int, int] | None = None,
    model: str | None = None,
    confidence_threshold: float = 0.7,
    zero_change_threshold: float = 0.0005,
    pixel_tolerance: int = 0,
    retry_count: int = 0,
    max_retries: int = 2,
    capture_provenance: str = DEFAULT_CAPTURE_PROVENANCE,
    receipt_ledger_path: Path | str | None = None,
    jev_receipt_ledger_path: Path | str | None = None,
    jev_caller: Callable[..., Any] | None = None,
    extra_kwargs: dict[str, Any] | None = None,
) -> VisualEffectReceipt:
    """Verify whether an action produced the expected visual effect."""
    if capture_provenance not in ALLOWED_CAPTURE_PROVENANCES:
        raise ValueError(
            f"Invalid capture_provenance {capture_provenance!r}; "
            f"must be one of {sorted(ALLOWED_CAPTURE_PROVENANCES)}"
        )

    t0 = time.perf_counter()
    before_bytes = _load_bytes(before)
    after_bytes = _load_bytes(after)

    delta = compute_frame_delta(
        before_bytes,
        after_bytes,
        roi=roi,
        pixel_tolerance=pixel_tolerance,
        zero_change_threshold=zero_change_threshold,
    )

    if delta.is_zero_change:
        latency_ms = (time.perf_counter() - t0) * 1000.0
        action = recommend_next_action(
            effect_verified=False,
            retry_count=retry_count,
            max_retries=max_retries,
        )
        return _build_receipt(
            delta=delta,
            expected_effect=expected_effect,
            effect_verified=False,
            action=action,
            reason="zero_visual_change_short_circuit",
            jev_receipt_id=None,
            hosted_api_called=False,
            model=None,
            confidence=0.0,
            latency_ms=latency_ms,
            retry_count=retry_count,
            max_retries=max_retries,
            error=None,
            receipt_ledger_path=receipt_ledger_path,
        )

    state: dict[str, Any] = {
        "task": "ghost_hands_visual_effect_verification",
        "expected_effect": expected_effect,
        "before_hash": delta.before_hash,
        "after_hash": delta.after_hash,
        "changed_ratio": delta.changed_ratio,
        "roi_delta": delta.roi_delta,
    }
    questions: list[dict[str, Any]] = [
        {
            "id": "effect_verified",
            "type": "noul",
            "instructions": (
                "Compare before.png (before the action) and after.png "
                "(after the action). Did the expected visual effect occur? "
                f"Expected effect: {expected_effect}"
            ),
        }
    ]

    caller = jev_caller if jev_caller is not None else _default_jev_caller
    call_kwargs: dict[str, Any] = {
        "assets": {"before.png": before_bytes, "after.png": after_bytes},
        "enable_images": True,
        "capture_provenance": capture_provenance,
        "caller_scope": "fractalpus.ghost_hands.visual_effect_verifier",
        "emit_receipt": True,
        "receipt_ledger_path": str(jev_receipt_ledger_path or _DEFAULT_JEV_LEDGER_PATH),
    }
    if model is not None:
        call_kwargs["model"] = model
    if extra_kwargs:
        call_kwargs.update(extra_kwargs)

    try:
        decision = caller(state, questions, **call_kwargs)
    except Exception as exc:  # noqa: BLE001 - fail closed on caller errors
        latency_ms = (time.perf_counter() - t0) * 1000.0
        redacted_err = _redact_error_summary(f"{type(exc).__name__}: {exc}")
        action = recommend_next_action(
            effect_verified=False,
            retry_count=retry_count,
            max_retries=max_retries,
        )
        return _build_receipt(
            delta=delta,
            expected_effect=expected_effect,
            effect_verified=False,
            action=action,
            reason="jev_vision_exception",
            jev_receipt_id=None,
            hosted_api_called=False,
            model=model,
            confidence=None,
            latency_ms=latency_ms,
            retry_count=retry_count,
            max_retries=max_retries,
            error=redacted_err,
            receipt_ledger_path=receipt_ledger_path,
        )

    latency_ms = (time.perf_counter() - t0) * 1000.0

    cache_hit = bool(getattr(decision, "cache_hit", False))
    status = getattr(decision, "status", None)
    attempts = int(getattr(decision, "attempts", 0) or 0)
    error_code = getattr(decision, "error_code", None)
    fallback_reason = getattr(decision, "fallback_reason", None)
    http_status = getattr(decision, "http_status", None)
    jev_receipt_id = getattr(decision, "call_id", None)
    model_used = (
        getattr(decision, "answered_model", None)
        or getattr(decision, "requested_model", None)
        or model
    )

    hosted_api_called = (
        (not cache_hit)
        and (status == "ok" or attempts > 0)
        and (error_code not in PRE_HTTP_FAILURE_CODES)
    )

    if status != "ok":
        hard_failure = (
            (error_code in HARD_FAILURE_CODES)
            or (fallback_reason in HARD_FAILURE_CODES)
            or (http_status in (401, 403))
        )
        action = recommend_next_action(
            effect_verified=False,
            retry_count=retry_count,
            max_retries=max_retries,
            hard_failure=hard_failure,
        )
        raw_error = (
            getattr(decision, "error", None)
            or getattr(decision, "error_summary", None)
            or fallback_reason
            or error_code
            or status
        )
        return _build_receipt(
            delta=delta,
            expected_effect=expected_effect,
            effect_verified=False,
            action=action,
            reason=f"jev_vision_error:{error_code or status or 'unknown'}",
            jev_receipt_id=jev_receipt_id,
            hosted_api_called=hosted_api_called,
            model=model_used,
            confidence=None,
            latency_ms=latency_ms,
            retry_count=retry_count,
            max_retries=max_retries,
            error=_redact_error_summary(raw_error),
            receipt_ledger_path=receipt_ledger_path,
        )

    answer_payload = getattr(decision, "answer", None)
    if answer_payload is None:
        answer_payload = getattr(decision, "answers", decision)
    confidence = _parse_noul_confidence(answer_payload, qid="effect_verified")

    if confidence is None:
        action = recommend_next_action(
            effect_verified=False,
            retry_count=retry_count,
            max_retries=max_retries,
        )
        return _build_receipt(
            delta=delta,
            expected_effect=expected_effect,
            effect_verified=False,
            action=action,
            reason="invalid_jev_noul_answer",
            jev_receipt_id=jev_receipt_id,
            hosted_api_called=hosted_api_called,
            model=model_used,
            confidence=None,
            latency_ms=latency_ms,
            retry_count=retry_count,
            max_retries=max_retries,
            error="invalid_jev_noul_answer",
            receipt_ledger_path=receipt_ledger_path,
        )

    if confidence >= confidence_threshold:
        return _build_receipt(
            delta=delta,
            expected_effect=expected_effect,
            effect_verified=True,
            action="confirmed",
            reason="jev_vision_confirmed",
            jev_receipt_id=jev_receipt_id,
            hosted_api_called=hosted_api_called,
            model=model_used,
            confidence=confidence,
            latency_ms=latency_ms,
            retry_count=retry_count,
            max_retries=max_retries,
            error=None,
            receipt_ledger_path=receipt_ledger_path,
        )

    action = recommend_next_action(
        effect_verified=False,
        retry_count=retry_count,
        max_retries=max_retries,
    )
    return _build_receipt(
        delta=delta,
        expected_effect=expected_effect,
        effect_verified=False,
        action=action,
        reason="jev_vision_below_threshold",
        jev_receipt_id=jev_receipt_id,
        hosted_api_called=hosted_api_called,
        model=model_used,
        confidence=confidence,
        latency_ms=latency_ms,
        retry_count=retry_count,
        max_retries=max_retries,
        error=None,
        receipt_ledger_path=receipt_ledger_path,
    )


class VisualEffectVerifier:
    """Stateful wrapper around `verify_visual_effect` with default settings."""

    def __init__(
        self,
        *,
        model: str | None = None,
        confidence_threshold: float = 0.7,
        zero_change_threshold: float = 0.0005,
        pixel_tolerance: int = 0,
        max_retries: int = 2,
        capture_provenance: str = DEFAULT_CAPTURE_PROVENANCE,
        receipt_ledger_path: Path | str | None = None,
        jev_receipt_ledger_path: Path | str | None = None,
        jev_caller: Callable[..., Any] | None = None,
    ) -> None:
        if capture_provenance not in ALLOWED_CAPTURE_PROVENANCES:
            raise ValueError(
                f"Invalid capture_provenance {capture_provenance!r}; "
                f"must be one of {sorted(ALLOWED_CAPTURE_PROVENANCES)}"
            )
        self.model = model
        self.confidence_threshold = confidence_threshold
        self.zero_change_threshold = zero_change_threshold
        self.pixel_tolerance = pixel_tolerance
        self.max_retries = max_retries
        self.capture_provenance = capture_provenance
        self.receipt_ledger_path = receipt_ledger_path
        self.jev_receipt_ledger_path = jev_receipt_ledger_path
        self.jev_caller = jev_caller

    def verify(
        self,
        before: Path | str | bytes,
        after: Path | str | bytes,
        expected_effect: str,
        *,
        roi: tuple[int, int, int, int] | None = None,
        retry_count: int = 0,
        model: str | None = None,
        confidence_threshold: float | None = None,
        zero_change_threshold: float | None = None,
        pixel_tolerance: int | None = None,
        max_retries: int | None = None,
        capture_provenance: str | None = None,
        receipt_ledger_path: Path | str | None = None,
        jev_receipt_ledger_path: Path | str | None = None,
        jev_caller: Callable[..., Any] | None = None,
        extra_kwargs: dict[str, Any] | None = None,
    ) -> VisualEffectReceipt:
        return verify_visual_effect(
            before,
            after,
            expected_effect,
            roi=roi,
            model=self.model if model is None else model,
            confidence_threshold=(
                self.confidence_threshold
                if confidence_threshold is None
                else confidence_threshold
            ),
            zero_change_threshold=(
                self.zero_change_threshold
                if zero_change_threshold is None
                else zero_change_threshold
            ),
            pixel_tolerance=(
                self.pixel_tolerance if pixel_tolerance is None else pixel_tolerance
            ),
            retry_count=retry_count,
            max_retries=self.max_retries if max_retries is None else max_retries,
            capture_provenance=(
                self.capture_provenance
                if capture_provenance is None
                else capture_provenance
            ),
            receipt_ledger_path=(
                self.receipt_ledger_path
                if receipt_ledger_path is None
                else receipt_ledger_path
            ),
            jev_receipt_ledger_path=(
                self.jev_receipt_ledger_path
                if jev_receipt_ledger_path is None
                else jev_receipt_ledger_path
            ),
            jev_caller=self.jev_caller if jev_caller is None else jev_caller,
            extra_kwargs=extra_kwargs,
        )


__all__ = [
    "ALLOWED_CAPTURE_PROVENANCES",
    "DEFAULT_CAPTURE_PROVENANCE",
    "HARD_FAILURE_CODES",
    "PRE_HTTP_FAILURE_CODES",
    "VisualEffectVerifier",
    "_parse_noul_confidence",
    "verify_visual_effect",
]
