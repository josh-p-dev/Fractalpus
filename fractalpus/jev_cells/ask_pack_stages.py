"""Composable stages for ``ask_pack``: early-exit receipts, cache lookup, budget reservation, and order verification."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import copy
import hashlib
import math
from pathlib import Path
import time
from typing import Any, Callable

from ._facade import _facade_attr
from .batch_bisect import (
    _build_systemone_payload,
    _execute_batches_with_bisection,
    _extract_answer_qids,
    _extract_choice_picks,
    _merge_batch_records,
    _normalize_questions_map,
    _rotate_choice_questions,
    validate_request_payload,
)
from .cache_keys import _redact_secrets, compute_judgment_cache_key, scrub_egress_text
from .craft_advisor import (
    DEFAULT_ACT_THRESHOLD,
    DEFAULT_HOLD_THRESHOLD,
    DEFAULT_MIN_CHOICE_MARGIN,
    classify_jev_answers_three_outcome,
    reduce_permuted_choice,
    strip_volatile_fields_for_cache,
)
from .cyclic_permutation import (
    debiased_choice_aggregate,
    generate_cyclic_permutations,
)
from .receipts import (
    _emit_jev_receipt,
    _emit_sub_batch_receipts,
    _estimate_cost_usd,
    _finalize_decision,
)
from .transport_retry import (
    DecisionStatus,
    JevDecision,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    VerificationState,
    _CACHEABLE_VERIFICATION_STATES,
    _load_budget_ledger_module,
    generate_uuidv7,
)
from .vision_assets import (
    estimate_vision_request_tokens,
    plan_vision_question_batches,
)


def canonicalize_state_for_cache(state: Mapping[str, Any]) -> dict[str, Any]:
    """Strip volatile timestamp/UUID/request-metadata fields before cache keying."""
    cleaned = strip_volatile_fields_for_cache(state)
    if not isinstance(cleaned, Mapping):
        raise TypeError(
            f"canonicalized state must be a mapping, got {type(cleaned).__name__}"
        )
    return dict(cleaned)


def compute_volatile_free_cache_key(
    state: Mapping[str, Any],
    questions: Any,
    **kwargs: Any,
) -> str:
    """Compute a judgment cache key after stripping volatile fields from state."""
    clean_state = canonicalize_state_for_cache(state)
    return compute_judgment_cache_key(state=clean_state, questions=questions, **kwargs)


def apply_three_outcome_band_guard(
    answer_dict: MutableMapping[str, Any],
    questions_map: Mapping[str, Mapping[str, Any]],
    *,
    act_threshold: float = DEFAULT_ACT_THRESHOLD,
    hold_threshold: float = DEFAULT_HOLD_THRESHOLD,
    min_margin: float = DEFAULT_MIN_CHOICE_MARGIN,
    permuted_consensus: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify answers with a three-outcome act/escalate/hold guard and flag escalation."""
    raw_answers = answer_dict.get("answers")
    answers_map: dict[str, Any]
    if isinstance(raw_answers, Mapping):
        answers_map = {str(k): v for k, v in raw_answers.items()}
    elif isinstance(raw_answers, list):
        answers_map = {
            str(item["id"]): item
            for item in raw_answers
            if isinstance(item, Mapping) and "id" in item and item["id"] is not None
        }
    else:
        answers_map = {}

    consensus_src = permuted_consensus if permuted_consensus is not None else answer_dict.get("permuted_choice_consensus")
    if isinstance(consensus_src, Mapping):
        for qid, cons in consensus_src.items():
            qid_str = str(qid)
            if not isinstance(cons, Mapping):
                continue
            mean_probs = cons.get("mean_probabilities")
            if isinstance(mean_probs, Mapping) and mean_probs and qid_str in answers_map:
                orig_ans = answers_map[qid_str]
                adjusted = dict(orig_ans) if isinstance(orig_ans, Mapping) else {}
                adjusted["probabilities"] = {str(k): float(v) for k, v in mean_probs.items()}
                if "margin" in cons and cons["margin"] is not None:
                    adjusted["margin"] = cons["margin"]
                if "order_sensitive" in cons:
                    adjusted["order_sensitive"] = bool(cons["order_sensitive"])
                answers_map[qid_str] = adjusted

    guard = classify_jev_answers_three_outcome(
        answers_map,
        questions_map,
        act_threshold=act_threshold,
        hold_threshold=hold_threshold,
        min_margin=min_margin,
    )
    answer_dict["three_outcome_guard"] = guard
    if guard.get("decision") == "escalate":
        answer_dict["review_needed"] = True
    return guard


def _extract_choice_prob_responses(
    answers: Any,
    choice_qids: set[str],
    *,
    rotated_seq_lengths: Mapping[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """Extract normalized choice probability mappings per qid for consensus reduction."""
    entries: dict[str, Any] = {}
    if isinstance(answers, Mapping):
        for qid, val in answers.items():
            entries[str(qid)] = val
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if isinstance(val, Mapping):
                entries[str(val.get("id", idx))] = val

    responses: dict[str, dict[str, Any]] = {}
    for qid in choice_qids:
        val = entries.get(qid)
        if not isinstance(val, Mapping):
            continue
        probs = val.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            norm_probs = {str(k): float(v) for k, v in probs.items()}
            resp: dict[str, Any] = {"probabilities": norm_probs}
            if "choice" in val and val["choice"] is not None:
                resp["choice"] = str(val["choice"])
            elif "answer" in val and val["answer"] is not None:
                resp["choice"] = str(val["answer"])
            responses[qid] = resp
        elif (
            isinstance(probs, Sequence)
            and not isinstance(probs, (str, bytes))
            and probs
        ):
            n = len(probs)
            rot_len = rotated_seq_lengths.get(qid) if rotated_seq_lengths else None
            unrotate = rot_len == n and n >= 2
            norm_probs = {
                str((idx + 1) % n if unrotate else idx): float(p)
                for idx, p in enumerate(probs)
            }
            resp = {"probabilities": norm_probs}
            raw_pick = val.get("choice", val.get("answer"))
            if raw_pick is not None:
                if unrotate and isinstance(raw_pick, int) and not isinstance(raw_pick, bool):
                    resp["choice"] = str((raw_pick + 1) % n)
                else:
                    resp["choice"] = str(raw_pick)
            responses[qid] = resp
    return responses


def _emit_and_finalize_early(
    *,
    t0: float,
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    require_receipt_ledger: bool,
    primary_call_id: str,
    parent_event_id: str | None,
    conversation_id: str | None,
    model: str,
    endpoint_url: str,
    receipt_caller_scope: str,
    effective_scope: str,
    modality: str,
    status: DecisionStatus,
    attempts: int = 0,
    state_digest: str = "",
    input_sha256: str | None = None,
    judgment_key: str = "",
    image_digests: tuple[str, ...] = (),
    fallback_reason: str | None = None,
    error_code: str | None = None,
    http_error_summary: str | None = None,
) -> JevDecision:
    """Emit a receipt and return a finalized early-exit ``JevDecision``."""
    elapsed = int((time.monotonic() - t0) * 1000)
    emit_fn = _facade_attr("_emit_jev_receipt", _emit_jev_receipt)
    finalize_fn = _facade_attr("_finalize_decision", _finalize_decision)
    emitted, rec_path, err_code = emit_fn(
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        call_id=primary_call_id,
        parent_event_id=parent_event_id,
        conversation_id=conversation_id,
        provider="typesafe",
        requested_model=model,
        answered_model=None,
        endpoint_url=endpoint_url,
        caller_scope=receipt_caller_scope,
        modality=modality,
        status=status,
        latency_ms=elapsed,
        attempts=attempts,
        input_tokens=None,
        output_tokens=None,
        cost_usd_est=None,
        cache_hit=False,
        state_digest=state_digest,
        input_sha256=input_sha256,
        response_sha256=None,
        judgment_key=judgment_key,
        verification_state="not_requested",
        image_digests=image_digests,
        fallback_reason=fallback_reason,
        error_code=error_code,
        http_error_summary=http_error_summary,
    )
    return finalize_fn(
        JevDecision(
            status=status,
            answer=None,
            requested_model=model,
            answered_model=None,
            state_digest=state_digest,
            latency_ms=elapsed,
            attempts=attempts,
            input_tokens=None,
            fallback_reason=fallback_reason,
            judgment_key=judgment_key,
            caller_scope=effective_scope,
            call_id=primary_call_id,
            input_sha256=input_sha256,
            image_digests=image_digests,
            endpoint_url=endpoint_url,
            receipt_path=rec_path,
            receipt_emitted=emitted,
            error_code=err_code,
            http_error_summary=http_error_summary,
        ),
        require_receipt_ledger=require_receipt_ledger,
    )


def store_cached_decision(
    cache: MutableMapping[str, JevDecision] | None,
    judgment_key: str,
    decision: JevDecision,
    *,
    volatile_free_key: str | None = None,
) -> None:
    """Atomically store a decision under both exact and optional volatile-free cache keys."""
    if cache is None:
        return
    cache[judgment_key] = decision
    if volatile_free_key is not None and volatile_free_key != judgment_key:
        cache[volatile_free_key] = decision


def _lookup_cached_decision(
    *,
    t0: float,
    cache: MutableMapping[str, JevDecision] | None,
    bypass_cache: bool,
    judgment_key: str,
    model: str,
    effective_scope: str,
    expected_qids: set[str],
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    require_receipt_ledger: bool,
    primary_call_id: str,
    parent_event_id: str | None,
    conversation_id: str | None,
    endpoint_url: str,
    receipt_caller_scope: str,
    modality: str,
    input_sha256: str,
    image_digests: tuple[str, ...],
    volatile_free_key: str | None = None,
) -> JevDecision | None:
    """Return a finalized cached ``JevDecision`` on a valid cache hit, else ``None``."""
    if cache is None or bypass_cache:
        return None
    if judgment_key in cache:
        cache_key = judgment_key
    elif volatile_free_key is not None and volatile_free_key in cache:
        cache_key = volatile_free_key
    else:
        return None
    entry = cache[cache_key]
    entry_answer_qids = (
        _extract_answer_qids(entry.answer.get("answers"))
        if isinstance(entry.answer, Mapping)
        else set()
    )
    if not (
        entry.status == "ok"
        and entry.answer is not None
        and entry.requested_model == model
        and entry.caller_scope == effective_scope
        and entry.verification_state in _CACHEABLE_VERIFICATION_STATES
        and not entry.answer.get("review_needed", False)
        and expected_qids.issubset(entry_answer_qids)
    ):
        return None

    lookup_ms = int((time.monotonic() - t0) * 1000)
    hit_parent = entry.call_id or parent_event_id
    emit_fn = _facade_attr("_emit_jev_receipt", _emit_jev_receipt)
    finalize_fn = _facade_attr("_finalize_decision", _finalize_decision)
    emitted, rec_path, err_code = emit_fn(
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        call_id=primary_call_id,
        parent_event_id=hit_parent,
        conversation_id=conversation_id,
        provider=entry.provider,
        requested_model=entry.requested_model,
        answered_model=entry.answered_model,
        endpoint_url=endpoint_url,
        caller_scope=receipt_caller_scope,
        modality=modality,
        status=entry.status,
        latency_ms=lookup_ms,
        attempts=0,
        input_tokens=0,
        output_tokens=0,
        cost_usd_est=0.0,
        cache_hit=True,
        state_digest=entry.state_digest,
        input_sha256=input_sha256,
        response_sha256=entry.response_sha256,
        judgment_key=entry.judgment_key,
        verification_state=entry.verification_state,
        image_digests=image_digests,
        fallback_reason=entry.fallback_reason,
        error_code=None,
        http_error_summary=None,
    )
    return finalize_fn(
        JevDecision(
            status=entry.status,
            answer=copy.deepcopy(entry.answer),
            requested_model=entry.requested_model,
            answered_model=entry.answered_model,
            state_digest=entry.state_digest,
            latency_ms=lookup_ms,
            attempts=0,
            input_tokens=0,
            fallback_reason=entry.fallback_reason,
            verification_state=entry.verification_state,
            judgment_key=entry.judgment_key,
            cache_hit=True,
            caller_scope=entry.caller_scope,
            verification_detail=copy.deepcopy(entry.verification_detail),
            call_id=primary_call_id,
            output_tokens=0,
            provider=entry.provider,
            input_sha256=input_sha256,
            image_digests=image_digests,
            cost_usd_est=0.0,
            endpoint_url=endpoint_url,
            response_sha256=entry.response_sha256,
            receipt_path=rec_path,
            receipt_emitted=emitted,
            error_code=err_code,
        ),
        require_receipt_ledger=require_receipt_ledger,
    )


class _BudgetReservation:
    """Fail-closed BudgetLedger reservation lifecycle for a single ``ask_pack`` call."""

    def __init__(self) -> None:
        self.active_ledger: Any | None = None
        self.owns_ledger: bool = False
        self.reserved_handles: list[Any] = []
        self.pre_call_est_usd: float = 0.0
        self.committed_or_rolled_back: bool = False

    def rollback(self, reason: str) -> None:
        if self.committed_or_rolled_back or self.active_ledger is None or not self.reserved_handles:
            return
        self.committed_or_rolled_back = True
        try:
            if hasattr(self.active_ledger, "rollback_scopes"):
                self.active_ledger.rollback_scopes(self.reserved_handles, reason=reason)
            else:
                for handle in self.reserved_handles:
                    rid = getattr(handle, "reservation_id", handle)
                    self.active_ledger.rollback(rid, reason=reason)
        except Exception:
            pass

    def commit(self, actual_usd: float) -> None:
        if self.committed_or_rolled_back or self.active_ledger is None or not self.reserved_handles:
            return
        self.committed_or_rolled_back = True
        try:
            if hasattr(self.active_ledger, "commit_scopes"):
                self.active_ledger.commit_scopes(self.reserved_handles, actual_usd)
            else:
                for handle in self.reserved_handles:
                    rid = getattr(handle, "reservation_id", handle)
                    self.active_ledger.commit(rid, actual_usd)
        except Exception:
            pass

    def close(self) -> None:
        if not self.committed_or_rolled_back:
            self.rollback("unhandled_exit")
        if self.owns_ledger and self.active_ledger is not None:
            try:
                self.active_ledger.close()
            except Exception:
                pass
            self.active_ledger = None

    def reserve(
        self,
        *,
        modality: str,
        state_copy: dict[str, Any],
        questions_map: dict[str, dict[str, Any]],
        image_digests: tuple[str, ...],
        body_bytes: bytes,
        verify_order: bool,
        budget_ledger: Any | None,
        budget_ledger_path: Path | str | None,
        budget_run_scope: str,
        budget_daily_scope: str,
        budget_run_cap_usd: float | None,
        budget_daily_cap_usd: float | None,
        receipt_caller_scope: str,
    ) -> tuple[bool, str | None, str | None]:
        """Reserve budget across scopes. Returns ``(ok, error_code, error_summary)``."""
        if modality == "vision":
            est_tokens_fn = _facade_attr("estimate_vision_request_tokens", estimate_vision_request_tokens)
            pre_call_tokens = est_tokens_fn(state_copy, questions_map, image_digests)
        else:
            pre_call_tokens = math.ceil(len(body_bytes) / 3.0) + 180 * max(1, len(questions_map))
        if verify_order:
            pre_call_tokens *= 2
        input_rate = _facade_attr("TYPESAFE_STD_2027_INPUT_USD_PER_1M", TYPESAFE_STD_2027_INPUT_USD_PER_1M) or 0.0
        self.pre_call_est_usd = max(
            1e-8,
            round(pre_call_tokens * input_rate / 1_000_000.0, 10),
        )
        cap_overrides: dict[str, float] = {}
        if budget_run_cap_usd is not None:
            cap_overrides[budget_run_scope] = float(budget_run_cap_usd)
        if budget_daily_cap_usd is not None:
            cap_overrides[budget_daily_scope] = float(budget_daily_cap_usd)
        scope_keys = (budget_run_scope, budget_daily_scope)

        insufficient_cls: tuple[type[BaseException], ...] = ()
        try:
            if budget_ledger is not None:
                self.active_ledger = budget_ledger
                self.owns_ledger = False
            elif budget_ledger_path is None:
                raise ValueError("budget_ledger_path is None")
            else:
                load_ledger_fn = _facade_attr("_load_budget_ledger_module", _load_budget_ledger_module)
                ledger_mod = load_ledger_fn()
                if ledger_mod is None:
                    raise ImportError("fractalpus.budget.ledger is unavailable in standalone plugin mode")
                insufficient_cls = (ledger_mod.InsufficientBudgetError,)
                self.active_ledger = ledger_mod.BudgetLedger(budget_ledger_path)
                self.owns_ledger = True

            if hasattr(self.active_ledger, "reserve_scopes"):
                self.reserved_handles = list(
                    self.active_ledger.reserve_scopes(
                        agent_id=receipt_caller_scope,
                        scope_keys=scope_keys,
                        estimated_usd=self.pre_call_est_usd,
                        cap_overrides=cap_overrides or None,
                    )
                )
            else:
                for sk in dict.fromkeys(scope_keys):
                    handle = self.active_ledger.reserve(
                        agent_id=receipt_caller_scope,
                        scope_key=sk,
                        estimated_usd=self.pre_call_est_usd,
                        cap_usd=cap_overrides.get(sk),
                    )
                    self.reserved_handles.append(handle)
            return True, None, None
        except Exception as exc:
            self.rollback("budget_reserve_failed")
            if self.owns_ledger and self.active_ledger is not None:
                try:
                    self.active_ledger.close()
                except Exception:
                    pass
                self.active_ledger = None
            is_insufficient = (
                (insufficient_cls and isinstance(exc, insufficient_cls))
                or type(exc).__name__ == "InsufficientBudgetError"
            )
            b_code = "budget_exceeded" if is_insufficient else "budget_ledger_unavailable"
            return False, b_code, scrub_egress_text(f"{type(exc).__name__}: {exc}")[:240]


def _run_order_verification(
    *,
    model: str,
    state_copy: dict[str, Any],
    questions_copy: list[Any],
    questions_map: dict[str, dict[str, Any]],
    wire_assets: dict[str, dict[str, Any]] | None,
    body_bytes: bytes,
    is_vision_proactive: bool,
    image_digests: tuple[str, ...],
    url: str,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
    validated: dict[str, Any],
    answer_dict: dict[str, Any],
    pass1_attempts: int,
    pass1_tokens: int | None,
    total_attempts: int,
    total_tokens: int | None,
    total_output_tokens: int | None,
    primary_call_id: str,
    receipt_ledger_path: Path | str | None,
    emit_receipt: bool,
    conversation_id: str | None,
    endpoint_url: str,
    receipt_caller_scope: str,
    modality: str,
    state_digest: str,
    judgment_key: str,
    pass2_receipt_failed: bool,
) -> tuple[
    VerificationState,
    str | None,
    str | None,
    dict[str, Any] | None,
    int,
    int | None,
    int | None,
    bool,
]:
    """Run pass-2 cyclic choice-order verification and return updated aggregates."""
    verification_state: VerificationState = "not_requested"
    decision_fallback_reason: str | None = None
    decision_http_error_summary: str | None = None
    verification_detail: dict[str, Any] | None = None

    rotated_questions, did_rotate, has_single_choice = _rotate_choice_questions(questions_copy)
    rotated_seq_lengths: dict[str, int] = {}
    for qid, q_body in questions_map.items():
        if q_body.get("type") == "choice":
            crit = q_body.get("criteria")
            if isinstance(crit, Sequence) and not isinstance(crit, (str, bytes)) and len(crit) >= 2:
                rotated_seq_lengths[qid] = len(crit)

    if has_single_choice and not did_rotate:
        verification_state = "unverifiable_single_choice"
        answer_dict["review_needed"] = True
        answer_dict["verification_state"] = verification_state
        decision_fallback_reason = "unverifiable_single_choice"
        verification_detail = {
            "passes_sent": 1,
            "wire_orders_distinct": False,
            "pass1_attempts": pass1_attempts,
            "pass2_attempts": 0,
            "pass1_tokens": pass1_tokens,
            "pass2_tokens": None,
            "second_status": None,
            "second_fallback_reason": None,
        }
        apply_three_outcome_band_guard(answer_dict, questions_map)
        return (
            verification_state,
            decision_fallback_reason,
            decision_http_error_summary,
            verification_detail,
            total_attempts,
            total_tokens,
            total_output_tokens,
            pass2_receipt_failed,
        )

    if not did_rotate:
        verification_detail = {
            "passes_sent": 1,
            "wire_orders_distinct": False,
            "pass1_attempts": pass1_attempts,
            "pass2_attempts": 0,
            "pass1_tokens": pass1_tokens,
            "pass2_tokens": None,
            "second_status": None,
            "second_fallback_reason": None,
        }
        apply_three_outcome_band_guard(answer_dict, questions_map)
        return (
            verification_state,
            decision_fallback_reason,
            decision_http_error_summary,
            verification_detail,
            total_attempts,
            total_tokens,
            total_output_tokens,
            pass2_receipt_failed,
        )

    rot_questions_map = _normalize_questions_map(rotated_questions)
    rot_payload = _build_systemone_payload(model, state_copy, rot_questions_map, assets=wire_assets)
    validate_req_fn = _facade_attr("validate_request_payload", validate_request_payload)
    try:
        rot_bytes = validate_req_fn(rot_payload)
    except (TypeError, ValueError) as exc:
        verification_state = "second_response_invalid"
        answer_dict["review_needed"] = True
        answer_dict["verification_state"] = verification_state
        extra = (secret,) if secret else ()
        redacted_exc = _redact_secrets(str(exc), extra_secrets=extra)
        decision_fallback_reason = _redact_secrets(
            f"second_response_invalid: {redacted_exc[:120]}",
            extra_secrets=extra,
        )
        verification_detail = {
            "passes_sent": 1,
            "wire_orders_distinct": False,
            "pass1_attempts": pass1_attempts,
            "pass2_attempts": 0,
            "pass1_tokens": pass1_tokens,
            "pass2_tokens": None,
            "second_status": "invalid",
            "second_fallback_reason": decision_fallback_reason,
        }
        apply_three_outcome_band_guard(answer_dict, questions_map)
        return (
            verification_state,
            decision_fallback_reason,
            decision_http_error_summary,
            verification_detail,
            total_attempts,
            total_tokens,
            total_output_tokens,
            pass2_receipt_failed,
        )

    wire_orders_distinct = rot_bytes != body_bytes
    plan_batches_fn = _facade_attr("plan_vision_question_batches", plan_vision_question_batches)
    pass2_batches: list[dict[str, dict[str, Any]]] = (
        plan_batches_fn(state_copy, rot_questions_map, image_digests)
        if is_vision_proactive
        else [rot_questions_map]
    )
    pass2_t0 = time.monotonic()
    exec_batches_fn = _facade_attr("_execute_batches_with_bisection", _execute_batches_with_bisection)
    pass2_ok, pass2_records = exec_batches_fn(
        model=model,
        state=state_copy,
        batches=pass2_batches,
        wire_assets=wire_assets,
        url=url,
        headers=headers,
        timeout_s=timeout_s,
        max_retries=max_retries,
        secret=secret,
        opener=opener,
        single_prevalidated_bytes=rot_bytes,
    )
    pass2_elapsed = int((time.monotonic() - pass2_t0) * 1000)
    uuid_fn = _facade_attr("generate_uuidv7", generate_uuidv7)
    pass2_call_id = uuid_fn()

    if len(pass2_records) > 1:
        emit_sub_fn = _facade_attr("_emit_sub_batch_receipts", _emit_sub_batch_receipts)
        if emit_sub_fn(
            pass2_records,
            parent_event_id=pass2_call_id,
            receipt_ledger_path=receipt_ledger_path,
            emit_receipt=emit_receipt,
            conversation_id=conversation_id,
            requested_model=model,
            endpoint_url=endpoint_url,
            caller_scope=receipt_caller_scope,
            modality=modality,
            state_digest=state_digest,
            judgment_key=judgment_key,
            verification_state="verified" if pass2_ok else "second_transport_failed",
            image_digests=image_digests,
            secret=secret,
        ):
            pass2_receipt_failed = True

    if pass2_ok:
        merge_fn = _facade_attr("_merge_batch_records", _merge_batch_records)
        rot_validated, rot_attempts, rot_tokens, rot_output_tokens, rot_raw_response_sha256 = merge_fn(pass2_records)
        rot_status: DecisionStatus = "ok"
        rot_err: str | None = None
        rot_http_summary: str | None = None
    else:
        rot_failed = pass2_records[-1]
        rot_validated = None
        rot_attempts = sum(int(r.get("attempts", 0)) for r in pass2_records)
        rot_in_vals = [r["input_tokens"] for r in pass2_records if r.get("input_tokens") is not None]
        rot_out_vals = [r["output_tokens"] for r in pass2_records if r.get("output_tokens") is not None]
        rot_tokens = sum(rot_in_vals) if rot_in_vals else None
        rot_output_tokens = sum(rot_out_vals) if rot_out_vals else None
        rot_status = rot_failed["status"]
        rot_err = rot_failed.get("fallback_reason")
        rot_http_summary = rot_failed.get("http_error_summary")
        rot_raw_response_sha256 = None

    total_attempts += rot_attempts
    rot_resp_sha256 = rot_raw_response_sha256 if rot_status == "ok" else None
    if total_tokens is not None and rot_tokens is not None:
        total_tokens += rot_tokens
    elif rot_tokens is not None:
        total_tokens = rot_tokens
    if total_output_tokens is not None and rot_output_tokens is not None:
        total_output_tokens += rot_output_tokens
    elif rot_output_tokens is not None:
        total_output_tokens = rot_output_tokens

    safe_rot_err = (
        _redact_secrets(rot_err, extra_secrets=(secret,) if secret else ())
        if rot_err is not None
        else None
    )
    emit_fn = _facade_attr("_emit_jev_receipt", _emit_jev_receipt)
    est_cost_fn = _facade_attr("_estimate_cost_usd", _estimate_cost_usd)
    pass2_emitted, _pass2_path, pass2_err_code = emit_fn(
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        call_id=pass2_call_id,
        parent_event_id=primary_call_id,
        conversation_id=conversation_id,
        provider="typesafe",
        requested_model=model,
        answered_model=str(rot_validated["model"]) if isinstance(rot_validated, Mapping) and "model" in rot_validated else None,
        endpoint_url=endpoint_url,
        caller_scope=receipt_caller_scope,
        modality=modality,
        status=rot_status,
        latency_ms=pass2_elapsed,
        attempts=rot_attempts,
        input_tokens=rot_tokens,
        output_tokens=rot_output_tokens,
        cost_usd_est=est_cost_fn(rot_tokens, rot_output_tokens),
        cache_hit=False,
        state_digest=state_digest,
        input_sha256=hashlib.sha256(rot_bytes).hexdigest(),
        response_sha256=rot_resp_sha256,
        judgment_key=judgment_key,
        verification_state="verified" if rot_status == "ok" else "second_transport_failed",
        image_digests=image_digests,
        fallback_reason=safe_rot_err,
        error_code=safe_rot_err,
        http_error_summary=rot_http_summary,
    )
    if emit_receipt and receipt_ledger_path is not None and not pass2_emitted and pass2_err_code == "receipt_write_failed":
        pass2_receipt_failed = True

    permuted_consensus: dict[str, dict[str, Any]] = {}
    if rot_status != "ok" or rot_validated is None:
        decision_http_error_summary = rot_http_summary
        if rot_err and "timeout" in rot_err.lower():
            verification_state = "timeout_or_budget"
            decision_fallback_reason = "timeout_or_budget"
        elif rot_status == "invalid":
            verification_state = "second_response_invalid"
            decision_fallback_reason = f"second_response_invalid: {rot_err or 'invalid'}"
        else:
            verification_state = "second_transport_failed"
            decision_fallback_reason = f"second_transport_failed: {rot_err or 'unavailable'}"
        answer_dict["review_needed"] = True
        answer_dict["verification_state"] = verification_state
    else:
        orig_picks = _extract_choice_picks(validated.get("answers"))
        rot_picks = _extract_choice_picks(
            rot_validated.get("answers"),
            rotated_seq_lengths=rotated_seq_lengths,
        )
        choice_qids = {
            qid for qid, q_body in questions_map.items() if q_body.get("type") == "choice"
        }
        p1_prob_resps = _extract_choice_prob_responses(validated.get("answers"), choice_qids)
        p2_prob_resps = _extract_choice_prob_responses(
            rot_validated.get("answers"),
            choice_qids,
            rotated_seq_lengths=rotated_seq_lengths,
        )
        for qid in sorted(choice_qids):
            p1_resp = p1_prob_resps.get(qid)
            p2_resp = p2_prob_resps.get(qid)
            if p1_resp and p2_resp:
                consensus = reduce_permuted_choice([p1_resp, p2_resp])
                p1_probs = p1_resp.get("probabilities")
                p2_probs = p2_resp.get("probabilities")
                if (
                    isinstance(p1_probs, Mapping)
                    and isinstance(p2_probs, Mapping)
                    and len(p1_probs) == 2
                    and set(p1_probs.keys()) == set(p2_probs.keys())
                ):
                    options = tuple(str(k) for k in p1_probs)
                    perms = generate_cyclic_permutations(options)
                    dist_s0 = [float(p1_probs[options[idx]]) for idx in perms[0].slot_to_canonical]
                    dist_s1 = [float(p2_probs[options[idx]]) for idx in perms[1].slot_to_canonical]
                    debiased_result = debiased_choice_aggregate(options, [dist_s0, dist_s1])
                    consensus["cyclic_debiased"] = debiased_result.to_dict()
                permuted_consensus[qid] = consensus
        if permuted_consensus:
            answer_dict["permuted_choice_consensus"] = permuted_consensus
        missing_in_either = any(
            qid not in orig_picks or qid not in rot_picks for qid in choice_qids
        )
        if missing_in_either:
            verification_state = "missing_choice"
            answer_dict["review_needed"] = True
            answer_dict["verification_state"] = verification_state
            decision_fallback_reason = "missing_choice"
        elif orig_picks != rot_picks:
            verification_state = "disagreed"
            answer_dict["review_needed"] = True
            answer_dict["verification_state"] = verification_state
            decision_fallback_reason = "order_verification_disagreed"
        else:
            verification_state = "verified"

    verification_detail = {
        "passes_sent": 2,
        "wire_orders_distinct": wire_orders_distinct,
        "pass1_attempts": pass1_attempts,
        "pass2_attempts": rot_attempts,
        "pass1_tokens": pass1_tokens,
        "pass2_tokens": rot_tokens,
        "second_status": rot_status,
        "second_fallback_reason": safe_rot_err,
        "pass2_call_id": pass2_call_id,
        "pass2_http_error_summary": rot_http_summary,
    }
    if permuted_consensus:
        verification_detail["permuted_choice_consensus"] = permuted_consensus
    apply_three_outcome_band_guard(
        answer_dict,
        questions_map,
        permuted_consensus=permuted_consensus or None,
    )
    return (
        verification_state,
        decision_fallback_reason,
        decision_http_error_summary,
        verification_detail,
        total_attempts,
        total_tokens,
        total_output_tokens,
        pass2_receipt_failed,
    )
