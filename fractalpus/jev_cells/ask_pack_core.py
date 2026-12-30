"""Core ``ask_pack`` orchestrator and ``evaluate`` alias for ``fractalpus.jev_cells``."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping, Sequence
import copy
import hashlib
import math
import os
from pathlib import Path
import time
from typing import Any, Callable

from ._facade import _facade_attr
from .ask_pack_stages import (
    _BudgetReservation,
    _emit_and_finalize_early,
    _lookup_cached_decision,
    _run_order_verification,
)
from .batch_bisect import (
    _build_systemone_payload,
    _execute_batches_with_bisection,
    _extract_answer_qids,
    _merge_batch_records,
    _normalize_questions_map,
    validate_request_payload,
)
from .cache_keys import (
    _redact_secrets,
    compute_judgment_cache_key,
    compute_state_digest,
    scrub_egress_text,
)
from .receipts import (
    _emit_jev_receipt,
    _emit_sub_batch_receipts,
    _estimate_cost_usd,
    _finalize_decision,
)
from .semantic_dag import SemanticDependencyDAG
from .transport_retry import (
    DEFAULT_BASE_URL,
    DEFAULT_BUDGET_LEDGER_PATH,
    DEFAULT_MODEL,
    DEFAULT_RECEIPT_LEDGER_PATH,
    DEFAULT_WIRE_JPEG_QUALITY,
    DecisionStatus,
    JevDecision,
    VerificationState,
    _CACHEABLE_VERIFICATION_STATES,
    _DEFAULT_CALLER_SCOPE,
    _get_api_key,
    _normalize_endpoint,
    _strip_key_value,
    generate_uuidv7,
    is_configured,
)
from .vision_assets import (
    _normalize_assets,
    plan_vision_question_batches,
    validate_capture_provenance,
)


def ask_pack(
    state: Mapping[str, Any],
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str = DEFAULT_MODEL,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 5.0,
    max_retries: int = 1,
    cache: MutableMapping[str, JevDecision] | None = None,
    long_context: bool = False,
    verify_order: bool = False,
    opener: Callable[..., Any] | None = None,
    caller_scope: str | None = None,
    rubric_version: str | None = None,
    evidence_id: str | None = None,
    region_revision: str | None = None,
    isolate_cache: bool = False,
    require_scope: bool = False,
    assets: Mapping[str, Any] | None = None,
    enable_images: bool = False,
    parent_event_id: str | None = None,
    conversation_id: str | None = None,
    receipt_ledger_path: Path | str | None = DEFAULT_RECEIPT_LEDGER_PATH,
    emit_receipt: bool = True,
    require_receipt_ledger: bool = False,
    budget_ledger: Any | None = None,
    budget_ledger_path: Path | str | None = DEFAULT_BUDGET_LEDGER_PATH,
    budget_run_scope: str = "dogfood_run",
    budget_daily_scope: str = "daily_jev",
    budget_run_cap_usd: float | None = None,
    budget_daily_cap_usd: float | None = None,
    enforce_budget: bool = True,
    capture_provenance: str | None = None,
    require_capture_provenance: bool | None = None,
    wire_image_format: str | None = None,
    jpeg_quality: int = DEFAULT_WIRE_JPEG_QUALITY,
    mask_rects: Sequence[Any] | None = None,
) -> JevDecision:
    """Send a single batched structured evaluation request.

    Validates the request payload before cache lookup, checks the versioned
    judgment cache by order-preserving key, enforces retry semantics, optionally
    verifies choice-order stability by re-querying with cyclically rotated
    criteria, and acts as the single receipt emission chokepoint.
    """
    t0 = time.monotonic()
    max_retries = max(0, int(max_retries))
    effective_scope = _DEFAULT_CALLER_SCOPE if caller_scope is None else str(caller_scope)
    receipt_caller_scope = (
        str(caller_scope).strip()
        if (caller_scope is not None and str(caller_scope).strip())
        else "jev_adapter.ask_pack"
    )
    endpoint_url = _normalize_endpoint(base_url)
    uuid_fn = _facade_attr("generate_uuidv7", generate_uuidv7)
    primary_call_id = uuid_fn()
    bypass_cache = bool(isolate_cache) or (
        bool(require_scope) and (caller_scope is None or not str(caller_scope).strip())
    )

    effective_require_provenance = (
        bool(require_capture_provenance)
        if require_capture_provenance is not None
        else (opener is None)
    )
    effective_wire_format = (
        wire_image_format
        if wire_image_format is not None
        else ("jpeg" if (opener is None or capture_provenance is not None or bool(mask_rects)) else None)
    )

    early_ctx: dict[str, Any] = {
        "t0": t0,
        "receipt_ledger_path": receipt_ledger_path,
        "emit_receipt": emit_receipt,
        "require_receipt_ledger": require_receipt_ledger,
        "primary_call_id": primary_call_id,
        "parent_event_id": parent_event_id,
        "conversation_id": conversation_id,
        "model": model,
        "endpoint_url": endpoint_url,
        "receipt_caller_scope": receipt_caller_scope,
        "effective_scope": effective_scope,
    }

    # Stage 1: Input normalization, provenance check, asset normalization, payload validation.
    try:
        state_copy = copy.deepcopy(dict(state))
        questions_copy = copy.deepcopy(list(questions))
    except (TypeError, ValueError) as exc:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        redacted_exc = _redact_secrets(str(exc), extra_secrets=(env_key,) if env_key else ())
        return _emit_and_finalize_early(
            **early_ctx,
            modality="text",
            status="invalid",
            fallback_reason=f"invalid_state: {redacted_exc[:120]}",
            error_code="invalid_state",
        )

    validate_prov_fn = _facade_attr("validate_capture_provenance", validate_capture_provenance)
    prov_ok, prov_err, prov_detail = validate_prov_fn(
        capture_provenance,
        state=state_copy,
        assets=assets,
        require_explicit=effective_require_provenance,
    )
    if not prov_ok:
        safe_detail = scrub_egress_text(prov_detail or "privacy_egress_blocked")
        reason = prov_err or "privacy_egress_blocked"
        return _emit_and_finalize_early(
            **early_ctx,
            modality="vision" if assets else "text",
            status="unavailable",
            fallback_reason=reason,
            error_code=reason,
            http_error_summary=safe_detail,
        )

    try:
        norm_assets_fn = _facade_attr("_normalize_assets", _normalize_assets)
        wire_assets, image_digests = norm_assets_fn(
            assets,
            wire_image_format=effective_wire_format,
            jpeg_quality=jpeg_quality,
            mask_rects=mask_rects,
        )
        digest_fn = _facade_attr("compute_state_digest", compute_state_digest)
        state_digest = digest_fn(state_copy, image_digests=image_digests)
    except (TypeError, ValueError) as exc:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        redacted_exc = _redact_secrets(str(exc), extra_secrets=(env_key,) if env_key else ())
        return _emit_and_finalize_early(
            **early_ctx,
            modality="text",
            status="invalid",
            fallback_reason=f"invalid_state: {redacted_exc[:120]}",
            error_code="invalid_state",
        )

    modality = "vision" if image_digests else "text"
    questions_map = _normalize_questions_map(questions_copy)
    expected_qids = set(questions_map.keys())
    payload = _build_systemone_payload(model, state_copy, questions_map, assets=wire_assets)

    validate_req_fn = _facade_attr("validate_request_payload", validate_request_payload)
    try:
        body_bytes = validate_req_fn(payload)
    except (TypeError, ValueError) as exc:
        env_key = _strip_key_value(os.environ.get("JEV_API_KEY", ""))
        redacted_exc = _redact_secrets(str(exc), extra_secrets=(env_key,) if env_key else ())
        return _emit_and_finalize_early(
            **early_ctx,
            modality=modality,
            status="invalid",
            state_digest=state_digest,
            image_digests=image_digests,
            fallback_reason=f"invalid_request: {redacted_exc[:120]}",
            error_code="invalid_request",
        )

    input_sha256 = hashlib.sha256(body_bytes).hexdigest()

    # Stage 2: Judgment cache key computation & cache lookup.
    cache_key_fn = _facade_attr("compute_judgment_cache_key", compute_judgment_cache_key)
    judgment_key = cache_key_fn(
        state_digest=state_digest,
        model=model,
        base_url=base_url,
        questions=questions_map,
        long_context=long_context,
        verify_order=verify_order,
        caller_scope=caller_scope,
        rubric_version=rubric_version,
        evidence_id=evidence_id,
        region_revision=region_revision,
        assets=wire_assets,
        enable_images=enable_images,
    )

    cached_decision = _lookup_cached_decision(
        t0=t0,
        cache=cache,
        bypass_cache=bypass_cache,
        judgment_key=judgment_key,
        model=model,
        effective_scope=effective_scope,
        expected_qids=expected_qids,
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        require_receipt_ledger=require_receipt_ledger,
        primary_call_id=primary_call_id,
        parent_event_id=parent_event_id,
        conversation_id=conversation_id,
        endpoint_url=endpoint_url,
        receipt_caller_scope=receipt_caller_scope,
        modality=modality,
        input_sha256=input_sha256,
        image_digests=image_digests,
    )
    if cached_decision is not None:
        return cached_decision

    # Stage 3: Configuration check & fail-closed BudgetLedger reservation.
    is_cfg_fn = _facade_attr("is_configured", is_configured)
    if not is_cfg_fn():
        return _emit_and_finalize_early(
            **early_ctx,
            modality=modality,
            status="unavailable",
            state_digest=state_digest,
            input_sha256=input_sha256,
            judgment_key=judgment_key,
            image_digests=image_digests,
            fallback_reason="missing_api_key",
            error_code="missing_api_key",
        )

    budget = _BudgetReservation()
    if enforce_budget:
        ok, b_code, b_summary = budget.reserve(
            modality=modality,
            state_copy=state_copy,
            questions_map=questions_map,
            image_digests=image_digests,
            body_bytes=body_bytes,
            verify_order=verify_order,
            budget_ledger=budget_ledger,
            budget_ledger_path=budget_ledger_path,
            budget_run_scope=budget_run_scope,
            budget_daily_scope=budget_daily_scope,
            budget_run_cap_usd=budget_run_cap_usd,
            budget_daily_cap_usd=budget_daily_cap_usd,
            receipt_caller_scope=receipt_caller_scope,
        )
        if not ok:
            return _emit_and_finalize_early(
                **early_ctx,
                modality=modality,
                status="unavailable",
                state_digest=state_digest,
                input_sha256=input_sha256,
                judgment_key=judgment_key,
                image_digests=image_digests,
                fallback_reason=b_code,
                error_code=b_code,
                http_error_summary=b_summary,
            )

    # Stage 4 & 5: Pass 1 batch execution (+ bisection) and optional pass-2 order verification.
    try:
        get_key_fn = _facade_attr("_get_api_key", _get_api_key)
        secret = get_key_fn()
        url = f"{base_url.rstrip('/')}/v1/systemone"
        headers: dict[str, str] = {
            "Authorization": f"Bearer {secret}",
            "Content-Type": "application/json",
        }
        if long_context:
            headers["TypeSafe-Danger-Zone-Long-Context"] = "true"
        has_box_question = any(
            isinstance(q, Mapping) and q.get("type") == "box"
            for q in questions_map.values()
        )
        if bool(enable_images) or bool(wire_assets) or has_box_question:
            headers["TypeSafe-Danger-Zone-Images"] = "true"

        is_vision_proactive = (
            modality == "vision" or (bool(enable_images) and bool(wire_assets))
        ) and len(questions_map) > 1
        plan_batches_fn = _facade_attr("plan_vision_question_batches", plan_vision_question_batches)
        pass1_batches: list[dict[str, dict[str, Any]]] = (
            plan_batches_fn(state_copy, questions_map, image_digests)
            if is_vision_proactive
            else [questions_map]
        )

        batch_dag = SemanticDependencyDAG(default_project=receipt_caller_scope)
        profile_rev = rubric_version or "v1"
        batch_dag.register_node(
            "state_root",
            state_digest=state_digest,
            model=model,
            profile_rev=profile_rev,
            cell_rev=effective_scope,
        )
        batch_nodes: dict[str, dict[str, dict[str, Any]]] = {}
        for idx, batch in enumerate(pass1_batches):
            node_id = f"batch_{idx}"
            batch_nodes[node_id] = batch
            batch_dag.register_node(
                node_id,
                state_digest=compute_state_digest(batch),
                model=model,
                profile_rev=profile_rev,
                cell_rev=effective_scope,
                dependencies=("state_root",),
            )
        co_batches = batch_dag.plan_co_batches(list(batch_nodes.keys()))
        planned_pass1_batches: list[dict[str, dict[str, Any]]] = [
            batch_nodes[node_id]
            for group in co_batches
            for node_id in group.node_ids
        ]
        if len(planned_pass1_batches) == len(pass1_batches):
            pass1_batches = planned_pass1_batches

        exec_batches_fn = _facade_attr("_execute_batches_with_bisection", _execute_batches_with_bisection)
        pass1_ok, pass1_records = exec_batches_fn(
            model=model,
            state=state_copy,
            batches=pass1_batches,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
            single_prevalidated_bytes=body_bytes,
        )

        sub_receipt_failed = False
        if len(pass1_records) > 1:
            emit_sub_fn = _facade_attr("_emit_sub_batch_receipts", _emit_sub_batch_receipts)
            sub_receipt_failed = emit_sub_fn(
                pass1_records,
                parent_event_id=primary_call_id,
                receipt_ledger_path=receipt_ledger_path,
                emit_receipt=emit_receipt,
                conversation_id=conversation_id,
                requested_model=model,
                endpoint_url=endpoint_url,
                caller_scope=receipt_caller_scope,
                modality=modality,
                state_digest=state_digest,
                judgment_key=judgment_key,
                verification_state="not_requested",
                image_digests=image_digests,
                secret=secret,
            )

        if not pass1_ok:
            failed_rec = pass1_records[-1]
            status: DecisionStatus = failed_rec["status"]
            fallback_reason = failed_rec.get("fallback_reason")
            http_error_summary = failed_rec.get("http_error_summary")
            budget.rollback(str(fallback_reason or status))
            attempts = sum(int(r.get("attempts", 0)) for r in pass1_records)
            safe_fallback = (
                _redact_secrets(fallback_reason, extra_secrets=(secret,) if secret else ())
                if fallback_reason is not None
                else None
            )
            return _emit_and_finalize_early(
                **early_ctx,
                modality=modality,
                status=status,
                attempts=attempts,
                state_digest=state_digest,
                input_sha256=input_sha256,
                judgment_key=judgment_key,
                image_digests=image_digests,
                fallback_reason=safe_fallback,
                error_code="receipt_write_failed" if sub_receipt_failed else safe_fallback,
                http_error_summary=http_error_summary,
            )

        merge_fn = _facade_attr("_merge_batch_records", _merge_batch_records)
        try:
            if merge_fn is _merge_batch_records:
                validated, attempts, pass1_tokens, pass1_output_tokens, raw_response_sha256 = merge_fn(
                    pass1_records,
                    expected_model=model,
                )
            else:
                validated, attempts, pass1_tokens, pass1_output_tokens, raw_response_sha256 = merge_fn(
                    pass1_records
                )
        except ValueError as exc:
            attempts = sum(int(r.get("attempts", 0)) for r in pass1_records)
            redacted_exc = _redact_secrets(str(exc), extra_secrets=(secret,) if secret else ())
            reason = f"invalid_batch_merge: {redacted_exc[:120]}"
            budget.rollback(reason)
            return _emit_and_finalize_early(
                **early_ctx,
                modality=modality,
                status="invalid",
                attempts=attempts,
                state_digest=state_digest,
                input_sha256=input_sha256,
                judgment_key=judgment_key,
                image_digests=image_digests,
                fallback_reason=reason,
                error_code="receipt_write_failed" if sub_receipt_failed else "invalid_batch_merge",
            )
        answer_dict: dict[str, Any] = copy.deepcopy(validated)
        total_attempts = attempts
        total_tokens = pass1_tokens
        total_output_tokens = pass1_output_tokens
        response_sha256 = raw_response_sha256
        verification_state: VerificationState = "not_requested"
        decision_fallback_reason: str | None = None
        decision_http_error_summary: str | None = None
        verification_detail: dict[str, Any] | None = None
        pass2_receipt_failed = sub_receipt_failed

        if verify_order:
            try:
                (
                    verification_state,
                    decision_fallback_reason,
                    decision_http_error_summary,
                    verification_detail,
                    total_attempts,
                    total_tokens,
                    total_output_tokens,
                    pass2_receipt_failed,
                ) = _run_order_verification(
                    model=model,
                    state_copy=state_copy,
                    questions_copy=questions_copy,
                    questions_map=questions_map,
                    wire_assets=wire_assets,
                    body_bytes=body_bytes,
                    is_vision_proactive=is_vision_proactive,
                    image_digests=image_digests,
                    url=url,
                    headers=headers,
                    timeout_s=timeout_s,
                    max_retries=max_retries,
                    secret=secret,
                    opener=opener,
                    validated=validated,
                    answer_dict=answer_dict,
                    pass1_attempts=attempts,
                    pass1_tokens=pass1_tokens,
                    total_attempts=total_attempts,
                    total_tokens=total_tokens,
                    total_output_tokens=total_output_tokens,
                    primary_call_id=primary_call_id,
                    receipt_ledger_path=receipt_ledger_path,
                    emit_receipt=emit_receipt,
                    conversation_id=conversation_id,
                    endpoint_url=endpoint_url,
                    receipt_caller_scope=receipt_caller_scope,
                    modality=modality,
                    state_digest=state_digest,
                    judgment_key=judgment_key,
                    pass2_receipt_failed=pass2_receipt_failed,
                )
            except ValueError as exc:
                rot_attempts = int(getattr(exc, "total_attempts", 0) or 0)
                rot_in = getattr(exc, "total_input_tokens", None)
                rot_out = getattr(exc, "total_output_tokens", None)
                total_attempts += rot_attempts
                if total_tokens is not None and rot_in is not None:
                    total_tokens += rot_in
                elif rot_in is not None:
                    total_tokens = rot_in
                if total_output_tokens is not None and rot_out is not None:
                    total_output_tokens += rot_out
                elif rot_out is not None:
                    total_output_tokens = rot_out
                redacted_exc = _redact_secrets(str(exc), extra_secrets=(secret,) if secret else ())
                verification_state = "second_response_invalid"
                decision_fallback_reason = f"second_response_invalid: {redacted_exc[:120]}"
                answer_dict["review_needed"] = True
                answer_dict["verification_state"] = verification_state
                verification_detail = {
                    "passes_sent": 2,
                    "wire_orders_distinct": True,
                    "pass1_attempts": attempts,
                    "pass2_attempts": rot_attempts,
                    "pass1_tokens": pass1_tokens,
                    "pass2_tokens": rot_in,
                    "second_status": "invalid",
                    "second_fallback_reason": decision_fallback_reason,
                }

        safe_decision_fallback = (
            _redact_secrets(decision_fallback_reason, extra_secrets=(secret,) if secret else ())
            if decision_fallback_reason is not None
            else None
        )
        elapsed = int((time.monotonic() - t0) * 1000)
        est_cost_fn = _facade_attr("_estimate_cost_usd", _estimate_cost_usd)
        cost_usd_est = est_cost_fn(total_tokens, total_output_tokens)
        actual_commit_usd = (
            cost_usd_est
            if (cost_usd_est is not None and math.isfinite(cost_usd_est) and cost_usd_est > 0.0)
            else budget.pre_call_est_usd
        )
        budget.commit(actual_commit_usd)
    except Exception:
        budget.rollback("exception")
        raise
    finally:
        budget.close()

    # Stage 6: Primary receipt emission, finalization, and cache writeback.
    emit_fn = _facade_attr("_emit_jev_receipt", _emit_jev_receipt)
    emitted, rec_path, err_code = emit_fn(
        receipt_ledger_path=receipt_ledger_path,
        emit_receipt=emit_receipt,
        call_id=primary_call_id,
        parent_event_id=parent_event_id,
        conversation_id=conversation_id,
        provider="typesafe",
        requested_model=model,
        answered_model=str(validated["model"]),
        endpoint_url=endpoint_url,
        caller_scope=receipt_caller_scope,
        modality=modality,
        status="ok",
        latency_ms=elapsed,
        attempts=total_attempts,
        input_tokens=total_tokens,
        output_tokens=total_output_tokens,
        cost_usd_est=cost_usd_est,
        cache_hit=False,
        state_digest=state_digest,
        input_sha256=input_sha256,
        response_sha256=response_sha256,
        judgment_key=judgment_key,
        verification_state=verification_state,
        image_digests=image_digests,
        fallback_reason=safe_decision_fallback,
        error_code="receipt_write_failed" if pass2_receipt_failed else None,
        http_error_summary=decision_http_error_summary,
    )
    decision = JevDecision(
        status="ok",
        answer=answer_dict,
        requested_model=model,
        answered_model=str(validated["model"]),
        state_digest=state_digest,
        latency_ms=elapsed,
        attempts=total_attempts,
        input_tokens=total_tokens,
        fallback_reason=safe_decision_fallback,
        verification_state=verification_state,
        judgment_key=judgment_key,
        cache_hit=False,
        caller_scope=effective_scope,
        verification_detail=verification_detail,
        call_id=primary_call_id,
        output_tokens=total_output_tokens,
        provider="typesafe",
        input_sha256=input_sha256,
        image_digests=image_digests,
        cost_usd_est=cost_usd_est,
        endpoint_url=endpoint_url,
        response_sha256=response_sha256,
        receipt_path=rec_path,
        receipt_emitted=emitted,
        error_code=err_code,
        http_error_summary=decision_http_error_summary,
    )
    finalize_fn = _facade_attr("_finalize_decision", _finalize_decision)
    decision = finalize_fn(decision, require_receipt_ledger=require_receipt_ledger)

    answer_qids = _extract_answer_qids(decision.answer.get("answers")) if isinstance(decision.answer, Mapping) else set()
    can_cache = (
        cache is not None
        and not bypass_cache
        and decision.status == "ok"
        and decision.answer is not None
        and str(decision.answered_model or "").strip() == str(model).strip()
        and decision.verification_state in _CACHEABLE_VERIFICATION_STATES
        and decision.answer.get("review_needed") is not True
        and expected_qids.issubset(answer_qids)
    )
    if can_cache and cache is not None:
        cache[judgment_key] = copy.deepcopy(decision)
    return decision


evaluate = ask_pack
