"""Token extraction, cost estimation, receipt emission, and decision finalization."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from ._facade import _facade_attr
from .cache_keys import (
    _SENSITIVE_KEY_NAMES,
    _redact_secrets,
    scrub_egress_payload,
    scrub_egress_text,
)
from .transport_retry import (
    RECEIPT_SCHEMA_VERSION,
    DecisionStatus,
    JevDecision,
    VerificationState,
    append_receipt,
    estimate_hosted_jev_cost_usd,
)


def _extract_input_tokens(data: Mapping[str, Any]) -> int | None:
    """Extract input token count from common usage shapes if present."""
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        for key in ("input_tokens", "prompt_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return None


def _extract_output_tokens(data: Mapping[str, Any]) -> int | None:
    """Extract output token count from common usage shapes if present."""
    usage = data.get("usage")
    if isinstance(usage, Mapping):
        for key in ("output_tokens", "completion_tokens"):
            val = usage.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                return val
    return None


def _estimate_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    cache_hit: bool = False,
) -> float | None:
    """Deterministic TypeSafe Std 2027 USD cost estimate from token counts."""
    cost_fn = _facade_attr("estimate_hosted_jev_cost_usd", estimate_hosted_jev_cost_usd)
    if cost_fn is None:
        return None
    return cost_fn(input_tokens, output_tokens, cache_hit=cache_hit)


def _emit_sub_batch_receipts(
    records: Sequence[Mapping[str, Any]],
    *,
    parent_event_id: str,
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    conversation_id: str | None,
    requested_model: str,
    endpoint_url: str | None,
    caller_scope: str,
    modality: str,
    state_digest: str,
    judgment_key: str,
    verification_state: VerificationState,
    image_digests: Sequence[Mapping[str, Any]],
    secret: str,
) -> bool:
    """Emit receipts for each sub-batch call. Returns True if any write failed."""
    any_failed = False
    extra = (secret,) if secret else ()
    emit_fn = _facade_attr("_emit_jev_receipt", _emit_jev_receipt)
    estimate_fn = _facade_attr("_estimate_cost_usd", _estimate_cost_usd)
    for rec in records:
        rec_status: DecisionStatus = rec["status"]
        rec_validated = rec.get("validated")
        rec_err = rec.get("fallback_reason")
        safe_rec_err = _redact_secrets(rec_err, extra_secrets=extra) if rec_err is not None else None
        rec_in = rec.get("input_tokens")
        rec_out = rec.get("output_tokens")
        rec_emitted, _rec_path, rec_err_code = emit_fn(
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            call_id=str(rec["call_id"]),
            parent_event_id=parent_event_id,
            conversation_id=conversation_id,
            provider="typesafe",
            requested_model=requested_model,
            answered_model=(
                str(rec_validated["model"])
                if isinstance(rec_validated, Mapping) and "model" in rec_validated
                else None
            ),
            endpoint_url=endpoint_url,
            caller_scope=caller_scope,
            modality=modality,
            status=rec_status,
            latency_ms=int(rec.get("latency_ms", 0)),
            attempts=int(rec.get("attempts", 0)),
            input_tokens=rec_in,
            output_tokens=rec_out,
            cost_usd_est=estimate_fn(rec_in, rec_out) if rec_status == "ok" else None,
            cache_hit=False,
            state_digest=state_digest,
            input_sha256=rec.get("input_sha256"),
            response_sha256=rec.get("raw_response_sha256") if rec_status == "ok" else None,
            judgment_key=judgment_key,
            verification_state=verification_state,
            image_digests=image_digests,
            fallback_reason=safe_rec_err,
            error_code=safe_rec_err,
            http_error_summary=rec.get("http_error_summary"),
        )
        if emit_receipt and receipt_ledger_path is not None and not rec_emitted and rec_err_code == "receipt_write_failed":
            any_failed = True
    return any_failed


def _emit_jev_receipt(
    *,
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    call_id: str,
    parent_event_id: str | None,
    conversation_id: str | None,
    provider: str,
    requested_model: str,
    answered_model: str | None,
    endpoint_url: str | None,
    caller_scope: str,
    modality: str,
    status: DecisionStatus,
    latency_ms: int,
    attempts: int,
    input_tokens: int | None,
    output_tokens: int | None,
    cost_usd_est: float | None,
    cache_hit: bool,
    state_digest: str,
    input_sha256: str | None,
    response_sha256: str | None,
    judgment_key: str,
    verification_state: VerificationState,
    image_digests: Sequence[Mapping[str, Any]],
    fallback_reason: str | None,
    error_code: str | None,
    http_error_summary: str | None,
) -> tuple[bool, str | None, str | None]:
    """Append a structured receipt to the JSONL ledger.

    Returns ``(receipt_emitted, receipt_path_str, error_code)``.
    """
    if not emit_receipt or receipt_ledger_path is None:
        return False, None, error_code
    path_str = str(receipt_ledger_path)
    safe_fallback = scrub_egress_text(fallback_reason) if isinstance(fallback_reason, str) else fallback_reason
    safe_error_code = scrub_egress_text(error_code) if isinstance(error_code, str) else error_code
    safe_http_summary = scrub_egress_text(http_error_summary) if isinstance(http_error_summary, str) else http_error_summary
    safe_digests: list[dict[str, Any]] = []
    for d in image_digests:
        if isinstance(d, Mapping):
            safe_digests.append({
                k: scrub_egress_payload(v)
                for k, v in d.items()
                if not isinstance(v, (bytes, bytearray))
                and str(k).strip().lower() not in _SENSITIVE_KEY_NAMES
                and str(k).strip().lower() not in {"data_base64", "raw_bytes", "image_bytes", "screenshot_bytes"}
            })
    receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "call_id": call_id,
        "parent_event_id": parent_event_id,
        "conversation_id": conversation_id,
        "provider": provider,
        "requested_model": requested_model,
        "answered_model": answered_model,
        "endpoint_url": endpoint_url,
        "caller_scope": caller_scope,
        "modality": modality,
        "status": status,
        "latency_ms": latency_ms,
        "attempts": attempts,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_usd_est": cost_usd_est,
        "cache_hit": cache_hit,
        "state_digest": state_digest,
        "input_sha256": input_sha256,
        "response_sha256": response_sha256,
        "judgment_key": judgment_key,
        "verification_state": verification_state,
        "image_digests": safe_digests,
        "fallback_reason": safe_fallback,
        "error_code": safe_error_code,
        "http_error_summary": safe_http_summary,
    }
    append_fn = _facade_attr("append_receipt", append_receipt)
    try:
        append_fn(receipt, path=receipt_ledger_path)
    except Exception:
        return False, path_str, "receipt_write_failed"
    return True, path_str, error_code


def _finalize_decision(
    decision: JevDecision,
    *,
    require_receipt_ledger: bool,
) -> JevDecision:
    """Apply fail-closed semantics when receipt persistence is required and failed."""
    if require_receipt_ledger and decision.error_code == "receipt_write_failed" and not decision.receipt_emitted:
        return JevDecision(
            status="unavailable",
            answer=None,
            requested_model=decision.requested_model,
            answered_model=None,
            state_digest=decision.state_digest,
            latency_ms=decision.latency_ms,
            attempts=decision.attempts,
            input_tokens=decision.input_tokens,
            fallback_reason="receipt_write_failed",
            verification_state=decision.verification_state,
            judgment_key=decision.judgment_key,
            cache_hit=decision.cache_hit,
            caller_scope=decision.caller_scope,
            verification_detail=decision.verification_detail,
            call_id=decision.call_id,
            output_tokens=decision.output_tokens,
            provider=decision.provider,
            input_sha256=decision.input_sha256,
            image_digests=decision.image_digests,
            cost_usd_est=decision.cost_usd_est,
            endpoint_url=decision.endpoint_url,
            response_sha256=decision.response_sha256,
            receipt_path=decision.receipt_path,
            receipt_emitted=False,
            error_code="receipt_write_failed",
            http_error_summary=decision.http_error_summary,
        )
    return decision
