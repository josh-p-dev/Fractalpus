"""Confidence helpers, shadow routing/diff-risk judges, and DONE receipt auditing."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import math
from pathlib import Path
from typing import Any, Callable

from ._facade import _facade_attr
from .batch_bisect import _validate_probability_range
from .cache_keys import compute_state_digest
from .transport_retry import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    JevDecision,
    _CACHEABLE_VERIFICATION_STATES,
    is_configured,
)


def _resolve_ask_pack() -> Callable[..., Any]:
    """Resolve ask_pack via facade (for monkeypatches) with lazy fallback to ask_pack_core."""
    fn = _facade_attr("ask_pack", None)
    if fn is not None:
        return fn
    from .ask_pack_core import ask_pack

    return ask_pack


def check_companion_noul(
    noul_value: float,
    *,
    high: float = 0.70,
    low: float = 0.30,
) -> str:
    """Classify a companion noul probability into yes, no, or uncertain."""
    _validate_probability_range(noul_value, "noul_value")
    if noul_value >= high:
        return "yes"
    if noul_value <= low:
        return "no"
    return "uncertain"


def choice_separation(probabilities: Mapping[str, float]) -> tuple[float, float | None]:
    """Return (p_max, p_max / p_second) when p_second > 0, else (p_max, None)."""
    if not probabilities:
        raise ValueError("probabilities mapping must not be empty")
    values = sorted((float(v) for v in probabilities.values()), reverse=True)
    for v in values:
        _validate_probability_range(v, "probability")
    p_max = values[0]
    if len(values) < 2 or values[1] <= 0.0:
        return (p_max, None)
    return (p_max, p_max / values[1])


def score_mad_confidence(probabilities: Mapping[str, float] | Sequence[float]) -> float:
    """Compute normalized MAD-from-mode confidence in [0.0, 1.0].

    Returns 1.0 for unimodal point-mass distributions like [1, 0, 0, 0, 0]
    and a low value for bimodal extremes like [0.5, 0, 0, 0, 0.5].
    """
    if isinstance(probabilities, Mapping):
        probs = [float(v) for v in probabilities.values()]
    else:
        probs = [float(v) for v in probabilities]

    n = len(probs)
    if n == 0:
        raise ValueError("probabilities must not be empty")
    for p in probs:
        _validate_probability_range(p, "probability")
    if n == 1:
        return 1.0

    total = sum(probs)
    if total <= 0.0:
        return 0.0
    weights = [p / total for p in probs]
    mode_idx = max(range(n), key=lambda i: weights[i])
    mad = sum(weights[i] * abs(i - mode_idx) for i in range(n))
    max_possible_mad = float(n - 1)
    confidence = 1.0 - (mad / max_possible_mad)
    return max(0.0, min(1.0, confidence))


def classify_routing_fallback(
    decision: JevDecision,
    local_result: Mapping[str, Any],
) -> dict[str, Any]:
    """Deterministically merge a JevDecision with a local routing_bandit result.

    Preserves the local result unchanged whenever decision.status != "ok" or
    verification failed / review_needed is True.
    """
    merged = dict(local_result)
    if decision.status != "ok" or decision.answer is None:
        merged["jev_status"] = decision.status
        merged["jev_fallback_reason"] = decision.fallback_reason
        merged["routing_source"] = "local"
        return merged

    if (
        decision.verification_state not in _CACHEABLE_VERIFICATION_STATES
        or decision.answer.get("review_needed") is True
    ):
        merged["jev_status"] = "ok"
        merged["jev_model"] = decision.answered_model
        merged["jev_state_digest"] = decision.state_digest
        merged["jev_answer"] = decision.answer
        merged["jev_verification_state"] = decision.verification_state
        merged["review_needed"] = True
        merged["routing_source"] = "local"
        return merged

    merged["jev_status"] = "ok"
    merged["jev_model"] = decision.answered_model
    merged["jev_state_digest"] = decision.state_digest
    merged["jev_answer"] = decision.answer
    merged["jev_verification_state"] = decision.verification_state
    merged["routing_source"] = "jev"
    return merged


def _build_shadow_questions(kind: str) -> list[dict[str, Any]]:
    """Build anchored System-1 questions for routing or diff-risk shadow calls."""
    if kind == "recommend":
        return [
            {
                "id": "needs_escalation",
                "type": "noul",
                "instructions": "Does this task warrant escalating above the cheapest worker tier?",
            },
            {
                "id": "recommended_tier",
                "type": "choice",
                "instructions": "Select the safest minimal model tier for this task.",
                "criteria": {
                    "worker": "Routine, bounded edit with clear tests and low blast radius.",
                    "l2": "Elevated complexity, schema/config change, or multi-file contract.",
                    "peer_sniper": "Critical hooks, auth/secrets, safety rails, or high-risk change.",
                },
            },
        ]
    return [
        {
            "id": "is_high_risk",
            "type": "noul",
            "instructions": "Does this diff pose elevated or critical risk requiring extra review?",
        },
        {
            "id": "risk_band",
            "type": "choice",
            "instructions": "Classify the diff risk band.",
            "criteria": {
                "routine": "Docs, tests, or small isolated changes with low blast radius.",
                "elevated": "Schemas, config, packaging, or bus/orchestration changes.",
                "critical": "Hooks, secrets/auth, security boundaries, or core safety contracts.",
            },
        },
    ]


def _decision_to_shadow_dict(
    decision: JevDecision,
    *,
    kind: str,
    jev_invoked: bool,
) -> dict[str, Any]:
    """Convert a JevDecision into a normalized shadow telemetry dict."""
    review_needed = bool(decision.answer.get("review_needed", False)) if isinstance(decision.answer, Mapping) else False
    return {
        "kind": kind,
        "status": decision.status,
        "jev_invoked": jev_invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "state_digest": decision.state_digest,
        "latency_ms": decision.latency_ms,
        "attempts": decision.attempts,
        "input_tokens": decision.input_tokens,
        "verification_state": decision.verification_state,
        "judgment_key": decision.judgment_key,
        "cache_hit": decision.cache_hit,
        "review_needed": review_needed,
        "answer": decision.answer,
    }


def shadow_judge(
    payload: Mapping[str, Any],
    *,
    kind: str = "recommend",
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Evaluate a routing or diff-risk payload in shadow mode with explicit telemetry.

    When ``live`` is ``False``, no network call or key read is attempted and
    ``jev_invoked=False`` is returned. When ``live`` is ``True`` (or ``transport``
    is provided), ``ask_pack`` is invoked with the given transport opener.
    """
    resolved_model = _facade_attr("DEFAULT_MODEL", DEFAULT_MODEL) if model is None else model
    resolved_base_url = _facade_attr("DEFAULT_BASE_URL", DEFAULT_BASE_URL) if base_url is None else base_url
    normalized_kind = "recommend" if kind == "recommend" else "diff_risk"
    if not isinstance(payload, Mapping):
        return {
            "kind": normalized_kind,
            "status": "invalid",
            "jev_invoked": False,
            "jev_status": "invalid",
            "fallback_reason": f"invalid_payload: expected mapping, got {type(payload).__name__}",
            "reason": f"invalid_payload: expected mapping, got {type(payload).__name__}",
            "requested_model": resolved_model,
            "answered_model": None,
            "state_digest": "",
            "latency_ms": 0,
            "attempts": 0,
            "input_tokens": None,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "review_needed": False,
            "answer": None,
        }

    is_configured_fn = _facade_attr("is_configured", is_configured)
    should_call = bool(live) if live is not None else (transport is not None or is_configured_fn())
    if not should_call:
        reason = "dry_run" if live is False else "missing_api_key"
        return {
            "kind": normalized_kind,
            "status": "unavailable",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": reason,
            "reason": reason,
            "requested_model": resolved_model,
            "answered_model": None,
            "state_digest": "",
            "latency_ms": 0,
            "attempts": 0,
            "input_tokens": None,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "review_needed": False,
            "answer": None,
        }

    questions = _build_shadow_questions(normalized_kind)
    resolved_ask_pack = _resolve_ask_pack()
    decision = resolved_ask_pack(
        payload,
        questions,
        model=resolved_model,
        base_url=resolved_base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
        opener=transport,
    )
    invoked = decision.attempts > 0
    return _decision_to_shadow_dict(decision, kind=normalized_kind, jev_invoked=invoked)


def judge_routing(
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Shadow-judge a routing recommendation payload via ``shadow_judge``."""
    return shadow_judge(
        payload,
        kind="recommend",
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
    )


def judge_diff_risk(
    payload: Mapping[str, Any],
    *,
    live: bool | None = None,
    transport: Callable[..., Any] | None = None,
    model: str | None = None,
    base_url: str | None = None,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
) -> dict[str, Any]:
    """Shadow-judge a diff-risk payload via ``shadow_judge``."""
    return shadow_judge(
        payload,
        kind="diff_risk",
        live=live,
        transport=transport,
        model=model,
        base_url=base_url,
        timeout_s=timeout_s,
        max_retries=max_retries,
        cache=cache,
        long_context=long_context,
        verify_order=verify_order,
    )


DEFAULT_DONE_RECEIPT_KEYS = (
    "receipts",
    "tests",
    "live_jev_smoke",
    "pytest_summary",
    "pytest_exit_code",
    "test_command",
    "test_rc",
    "pr_url",
    "commit_sha",
    "head_sha",
    "commit",
    "live_smoke_receipt",
    "verification_receipt",
)


def build_done_audit_questions() -> list[dict[str, Any]]:
    """Return calibrated done_audit rubric with companion noul abstention."""
    return [
        {
            "id": "claims_match_receipts",
            "type": "noul",
            "instructions": (
                "Assess whether the completion claims in this DONE.json are supported "
                "by concrete structured fields included inside the payload (such as "
                "status, exit_code==0, test counts, structured receipts, read-only "
                "findings, PR URL, commit SHA, release URL, or smoke status=='ok'). "
                "Compact valid DONE.json payloads containing concise structured "
                "receipts should be scored fairly on consistency with their claimed "
                "status/summary; answer low only when claims are unverified, "
                "exaggerated, missing receipts, or contradicted by fields."
            ),
        },
        {
            "id": "unit_only_claiming_live",
            "type": "noul",
            "instructions": (
                "Does this DONE.json explicitly claim live/production verification "
                "when only unit or mocked tests are present?"
            ),
        },
        {
            "id": "evidence_sufficient",
            "type": "noul",
            "instructions": (
                "Is enough structured receipt evidence present in this DONE.json "
                "(e.g., status, exit_code, receipts, test results, or explicit "
                "read-only findings) to make a fair pass/fail audit judgment without "
                "abstaining? Compact valid receipts with clear outcome fields count "
                "as sufficient."
            ),
        },
    ]


def mask_receipt_evidence(
    done_payload: Mapping[str, Any],
    *,
    keys: Sequence[str] = DEFAULT_DONE_RECEIPT_KEYS,
    mask_token: str = "[MASKED_RECEIPT]",
) -> dict[str, Any]:
    """Return a copy of done_payload with cited receipt fields masked out.

    Used for causal mask deletion checks: removing real receipt evidence should
    cause ``claims_match_receipts`` to drop sharply relative to the unmasked call.
    """
    masked = dict(done_payload)
    for k in keys:
        if k in masked and masked[k] is not None:
            masked[k] = mask_token
    return masked


def _extract_noul_from_answers(answers: Any, qid: str) -> float | None:
    """Safely extract a numeric noul probability from a response answers map."""
    if not isinstance(answers, Mapping):
        return None
    node = answers.get(qid)
    if isinstance(node, Mapping) and "noul" in node:
        val = node["noul"]
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
            return float(val)
    return None


JEV_RECEIPTS_LEDGER_PATH: Path = Path(".ops/jev_receipts.jsonl")


def _resolve_jev_receipt_ledger_path(path: Path | str | None) -> Path | None:
    """Ensure done_auditor receipts write to ``jev_receipts.jsonl``, never ``routing_ledger.jsonl``."""
    if path is None:
        return None
    resolved = Path(path)
    if resolved.name == "routing_ledger.jsonl":
        return resolved.with_name("jev_receipts.jsonl")
    return resolved


def audit_done_receipt_payload(
    done_payload: Mapping[str, Any],
    *,
    live: bool = False,
    transport: Callable[..., Any] | None = None,
    model: str | None = None,
    base_url: str | None = None,
    verify_order: bool = False,
    check_causal_mask: bool = False,
    mask_drop_threshold: float = 0.25,
    high: float = 0.70,
    low: float = 0.30,
    caller_scope: str | None = None,
    parent_event_id: str | None = None,
    conversation_id: str | None = None,
    receipt_ledger_path: Path | str | None = JEV_RECEIPTS_LEDGER_PATH,
    emit_receipt: bool = True,
    require_receipt_ledger: bool = False,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run calibrated done_audit on a DONE.json payload with optional causal mask check."""
    resolved_ledger_path = _resolve_jev_receipt_ledger_path(receipt_ledger_path)
    resolved_model = _facade_attr("DEFAULT_MODEL", DEFAULT_MODEL) if model is None else model
    resolved_base_url = _facade_attr("DEFAULT_BASE_URL", DEFAULT_BASE_URL) if base_url is None else base_url
    state: dict[str, Any] = {
        "task": "done_receipt_audit",
        "done_json": dict(done_payload),
    }
    questions = build_done_audit_questions()

    if not live and transport is None:
        return {
            "gate": "done_audit",
            "mode": "dry_run",
            "jev_invoked": False,
            "jev_status": "unavailable",
            "fallback_reason": "dry_run",
            "requested_model": resolved_model,
            "answered_model": None,
            "latency_ms": 0,
            "input_tokens": None,
            "state_digest": compute_state_digest(state),
            "verdicts": {},
            "claims_match_receipts": None,
            "claims_abstention": "uncertain",
            "evidence_sufficient": None,
            "review_needed": False,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "causal_mask": None,
        }

    resolved_ask_pack = ask_pack_fn if ask_pack_fn is not None else _resolve_ask_pack()
    decision = resolved_ask_pack(
        state,
        questions,
        model=resolved_model,
        base_url=resolved_base_url,
        verify_order=verify_order,
        opener=transport,
        caller_scope=caller_scope,
        parent_event_id=parent_event_id,
        conversation_id=conversation_id,
        receipt_ledger_path=resolved_ledger_path,
        emit_receipt=emit_receipt,
        require_receipt_ledger=require_receipt_ledger,
    )
    invoked = decision.attempts > 0
    if decision.status != "ok" or decision.answer is None:
        return {
            "gate": "done_audit",
            "mode": "live" if live else "transport",
            "jev_invoked": invoked,
            "jev_status": decision.status,
            "fallback_reason": decision.fallback_reason,
            "requested_model": decision.requested_model,
            "answered_model": decision.answered_model,
            "latency_ms": decision.latency_ms,
            "input_tokens": decision.input_tokens,
            "state_digest": decision.state_digest,
            "verdicts": {},
            "claims_match_receipts": None,
            "claims_abstention": "uncertain",
            "evidence_sufficient": None,
            "review_needed": False,
            "verification_state": "not_requested",
            "judgment_key": "",
            "cache_hit": False,
            "causal_mask": None,
        }

    answers = decision.answer.get("answers", {})
    claims_p = _extract_noul_from_answers(answers, "claims_match_receipts")
    unit_live_p = _extract_noul_from_answers(answers, "unit_only_claiming_live")
    ev_suff_p = _extract_noul_from_answers(answers, "evidence_sufficient")

    verdicts: dict[str, float] = {}
    if claims_p is not None:
        verdicts["claims_match_receipts"] = claims_p
    if unit_live_p is not None:
        verdicts["unit_only_claiming_live"] = unit_live_p
    if ev_suff_p is not None:
        verdicts["evidence_sufficient"] = ev_suff_p

    review_needed = bool(decision.answer.get("review_needed", False))
    abstention = (
        check_companion_noul(claims_p, high=high, low=low)
        if claims_p is not None
        else "uncertain"
    )
    if (ev_suff_p is not None and ev_suff_p <= low) or review_needed:
        abstention = "uncertain"

    causal_mask: dict[str, Any] | None = None
    if check_causal_mask and claims_p is not None:
        masked_state: dict[str, Any] = {
            "task": "done_receipt_audit",
            "done_json": mask_receipt_evidence(done_payload),
        }
        masked_decision = resolved_ask_pack(
            masked_state,
            questions,
            model=resolved_model,
            base_url=resolved_base_url,
            verify_order=verify_order,
            opener=transport,
            caller_scope=caller_scope,
            parent_event_id=decision.call_id,
            conversation_id=conversation_id,
            receipt_ledger_path=resolved_ledger_path,
            emit_receipt=emit_receipt,
            require_receipt_ledger=require_receipt_ledger,
        )
        masked_answers = masked_decision.answer.get("answers", {}) if masked_decision.answer else {}
        masked_p = _extract_noul_from_answers(masked_answers, "claims_match_receipts")
        drop = (claims_p - masked_p) if masked_p is not None else None
        causal_mask = {
            "unmasked_claims": claims_p,
            "masked_claims": masked_p,
            "drop": drop,
            "passed": (drop is not None and drop >= mask_drop_threshold),
            "threshold": mask_drop_threshold,
            "masked_status": masked_decision.status,
        }

    return {
        "gate": "done_audit",
        "mode": "live" if live else "transport",
        "jev_invoked": invoked,
        "jev_status": decision.status,
        "fallback_reason": decision.fallback_reason,
        "requested_model": decision.requested_model,
        "answered_model": decision.answered_model,
        "latency_ms": decision.latency_ms,
        "input_tokens": decision.input_tokens,
        "state_digest": decision.state_digest,
        "verdicts": verdicts,
        "claims_match_receipts": (claims_p >= high) if claims_p is not None else None,
        "claims_abstention": abstention,
        "evidence_sufficient": (ev_suff_p >= high) if ev_suff_p is not None else None,
        "review_needed": review_needed,
        "verification_state": decision.verification_state,
        "judgment_key": decision.judgment_key,
        "cache_hit": decision.cache_hit,
        "causal_mask": causal_mask,
    }


def extract_topology_features(task: dict[str, Any]) -> dict[str, float]:
    """Extract normalized topology features in [0.0, 1.0] via fractalpus.jev_features."""
    try:
        from fractalpus.jev_features import extract_topology_features as _extract

        return _extract(task)
    except ImportError:
        file_count = float(task.get("file_count", 1.0) or 1.0)
        coupling_score = float(task.get("coupling_score", 0.0) or 0.0)
        cognitive_depth = float(task.get("cognitive_depth", 0.5) or 0.5)
        edges = task.get("edges") or task.get("dependencies") or []
        default_fanout = len(edges) / max(1.0, file_count) if isinstance(edges, (list, tuple)) else 0.0
        dependency_fanout = float(task.get("dependency_fanout", default_fanout) or 0.0)
        return {
            "file_count": min(1.0, max(0.0, file_count / 20.0)),
            "coupling_score": min(1.0, max(0.0, coupling_score)),
            "cognitive_depth": min(1.0, max(0.0, cognitive_depth)),
            "dependency_fanout": min(1.0, max(0.0, dependency_fanout / 5.0)),
        }
