"""Default-ON hosted Jev System-1 triage with honest fail-closed receipts.

Delegates candidate/task scoring to ``score_candidates_with_hosted_jev`` and
imports all model/endpoint/pricing SSOT constants from
``fractalpus.budget.ledger``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    estimate_hosted_jev_cost_usd,
)

DEFAULT_HOSTED_JEV_TRIAGE_ENABLED: bool = True
DEFAULT_TRIAGE_CALLER_SCOPE: str = "specialization.jev_triage"
DEFAULT_TRIAGE_TASK_FAMILY: str = "system_one_triage"
RECEIPTS_FILENAME: str = "jev_receipts.jsonl"


@dataclass(frozen=True)
class HostedJevTriageReceipt:
    """Immutable receipt envelope for hosted Jev System-1 triage."""

    status: str
    fail_closed: bool
    fail_closed_reason: str | None
    hosted_api: bool
    local_only: bool
    model_slug: str
    endpoint_url: str
    pricing_basis: str
    cost_provenance: str
    cost_usd: float | None
    scores: dict[str, float]
    call_id: str | None
    answered_model: str | None
    input_tokens: int | None
    latency_ms: float | None
    caller_scope: str
    ts_utc: str
    raw_rationale: str | None = None


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _append_triage_receipt_jsonl(
    ops_dir: Path | str,
    record: Mapping[str, Any],
) -> None:
    """Append a JSONL triage receipt to ``<ops_dir>/jev_receipts.jsonl``."""
    try:
        target_dir = Path(ops_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = target_dir / RECEIPTS_FILENAME
        line = json.dumps(dict(record), sort_keys=True, separators=(",", ":"))
        with receipt_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except (OSError, TypeError, ValueError):
        return


def triage_with_hosted_jev(
    task_text: str,
    candidates: Sequence[Mapping[str, Any]] | None = None,
    *,
    enabled: bool = DEFAULT_HOSTED_JEV_TRIAGE_ENABLED,
    ops_dir: Path | str | None = None,
    caller_scope: str = DEFAULT_TRIAGE_CALLER_SCOPE,
    transport: Callable[..., Mapping[str, Any]] | None = None,
    local_config_path: Path | str | None = None,
    timeout_s: float = 15.0,
) -> HostedJevTriageReceipt:
    """Run hosted Jev System-1 triage with default-ON, fail-closed semantics.

    Never claims local-only or zero-cost Jev execution: when the hosted API is
    disabled, unkeyed, unreachable, or returns no valid scores, this function
    fails closed with ``fail_closed=True``, ``status="fail_closed"``, and
    ``cost_provenance="hosted_api_fail_closed"``.
    """
    ts_utc = _utc_now_iso()
    effective_candidates: list[Mapping[str, Any]] = (
        list(candidates)
        if candidates is not None
        else [{"role_id": "triage_primary", "description": task_text}]
    )

    if not enabled:
        receipt = HostedJevTriageReceipt(
            status="fail_closed",
            fail_closed=True,
            fail_closed_reason="hosted_jev_triage_disabled",
            hosted_api=True,
            local_only=False,
            model_slug=HOSTED_JEV_MODEL_ID,
            endpoint_url=HOSTED_JEV_ENDPOINT,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            cost_provenance="hosted_api_fail_closed",
            cost_usd=None,
            scores={},
            call_id=None,
            answered_model=None,
            input_tokens=None,
            latency_ms=None,
            caller_scope=caller_scope,
            ts_utc=ts_utc,
            raw_rationale=None,
        )
        if ops_dir is not None:
            _append_triage_receipt_jsonl(
                ops_dir,
                {
                    "hosted_api": True,
                    "local_only": False,
                    "model_slug": HOSTED_JEV_MODEL_ID,
                    "endpoint_url": HOSTED_JEV_ENDPOINT,
                    "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                    "fail_closed": True,
                    "fail_closed_reason": receipt.fail_closed_reason,
                    "status": "fail_closed",
                    "cost_provenance": receipt.cost_provenance,
                    "caller_scope": caller_scope,
                    "ts_utc": ts_utc,
                },
            )
        return receipt

    from fractalpus.specialization.jev_scorer import score_candidates_with_hosted_jev

    result = score_candidates_with_hosted_jev(
        DEFAULT_TRIAGE_TASK_FAMILY,
        task_text,
        effective_candidates,
        timeout_s=timeout_s,
        ops_dir=None,
        local_config_path=local_config_path,
        http_post=transport,
    )

    succeeded = result.backend == "jev_hosted" and bool(result.scores)
    if succeeded:
        estimated = (
            estimate_hosted_jev_cost_usd(result.input_tokens, 0)
            if result.input_tokens is not None
            else result.cost_usd
        )
        cost_usd: float | None = float(estimated) if estimated is not None else result.cost_usd
        receipt = HostedJevTriageReceipt(
            status="ok",
            fail_closed=False,
            fail_closed_reason=None,
            hosted_api=True,
            local_only=False,
            model_slug=HOSTED_JEV_MODEL_ID,
            endpoint_url=HOSTED_JEV_ENDPOINT,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            cost_provenance="hosted_api_receipt",
            cost_usd=cost_usd,
            scores=dict(result.scores),
            call_id=result.call_id,
            answered_model=result.answered_model,
            input_tokens=result.input_tokens,
            latency_ms=result.latency_ms,
            caller_scope=caller_scope,
            ts_utc=ts_utc,
            raw_rationale=result.raw_rationale,
        )
    else:
        reason = result.fallback_reason or "hosted_api_unavailable"
        receipt = HostedJevTriageReceipt(
            status="fail_closed",
            fail_closed=True,
            fail_closed_reason=reason,
            hosted_api=True,
            local_only=False,
            model_slug=HOSTED_JEV_MODEL_ID,
            endpoint_url=HOSTED_JEV_ENDPOINT,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            cost_provenance="hosted_api_fail_closed",
            cost_usd=None,
            scores={},
            call_id=result.call_id,
            answered_model=result.answered_model,
            input_tokens=result.input_tokens,
            latency_ms=result.latency_ms,
            caller_scope=caller_scope,
            ts_utc=ts_utc,
            raw_rationale=None,
        )

    if ops_dir is not None:
        _append_triage_receipt_jsonl(
            ops_dir,
            {
                "hosted_api": True,
                "local_only": False,
                "model_slug": HOSTED_JEV_MODEL_ID,
                "endpoint_url": HOSTED_JEV_ENDPOINT,
                "pricing_basis": HOSTED_JEV_PRICING_BASIS,
                "fail_closed": receipt.fail_closed,
                "fail_closed_reason": receipt.fail_closed_reason,
                "status": receipt.status,
                "cost_provenance": receipt.cost_provenance,
                "cost_usd_est": receipt.cost_usd,
                "call_id": receipt.call_id,
                "answered_model": receipt.answered_model,
                "input_tokens": receipt.input_tokens,
                "latency_ms": receipt.latency_ms,
                "scores_count": len(receipt.scores),
                "caller_scope": caller_scope,
                "ts_utc": ts_utc,
            },
        )

    return receipt


__all__ = [
    "DEFAULT_HOSTED_JEV_TRIAGE_ENABLED",
    "DEFAULT_TRIAGE_CALLER_SCOPE",
    "DEFAULT_TRIAGE_TASK_FAMILY",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "HostedJevTriageReceipt",
    "estimate_hosted_jev_cost_usd",
    "triage_with_hosted_jev",
]
