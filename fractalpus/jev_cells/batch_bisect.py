"""Request/response payload validation, choice rotation, and batch bisection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import hashlib
import json
import math
import time
from typing import Any, Callable

from ._facade import _facade_attr
from .cache_keys import (
    _check_depth_and_finiteness,
    _redact_secrets,
    _sha256_json,
    scrub_egress_payload,
)
from .receipts import _estimate_cost_usd, _extract_input_tokens, _extract_output_tokens
from .transport_retry import (
    DecisionStatus,
    MAX_BODY_BYTES,
    _execute_post_with_retry,
    generate_uuidv7,
)
from .vision_assets import _BOX_COORD_KEYS, _validate_assets_mapping

__all__ = [
    "BatchMergeError",
    "validate_request_payload",
    "_validate_probability_range",
    "_validate_box_mapping",
    "_validate_answers_node",
    "validate_response_payload",
    "_normalize_choice_criteria_body",
    "_build_systemone_payload",
    "_normalize_questions_map",
    "_rotate_choice_questions",
    "_extract_choice_picks",
    "_extract_answer_qids",
    "_is_max_tokens_exceeded",
    "_execute_batch_with_bisection",
    "_execute_batches_with_bisection",
    "_merge_batch_records",
    "_estimate_cost_usd",
]


def validate_request_payload(payload: Mapping[str, Any]) -> bytes:
    """Validate request hygiene and return UTF-8 JSON bytes without BOM."""
    _check_depth_and_finiteness(payload, depth=0)
    if "assets" in payload:
        _validate_assets_mapping(payload["assets"])
    questions_node = payload.get("questions")
    if isinstance(questions_node, Mapping):
        for qid, q_body in questions_node.items():
            if not isinstance(q_body, Mapping):
                raise ValueError(f"question {qid!r} must be a mapping")
            q_type = q_body.get("type")
            if q_type is not None and q_type not in {"noul", "choice", "score", "box"}:
                raise ValueError(f"question {qid!r} has unsupported type: {q_type!r}")
            if q_type == "choice" and "criteria" in q_body:
                criteria = q_body["criteria"]
                if not isinstance(criteria, Mapping) or not criteria:
                    raise ValueError(
                        f"question {qid!r} choice criteria must be a non-empty mapping"
                    )
    encoded_str = json.dumps(
        payload,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    if encoded_str.startswith("\ufeff"):
        raise ValueError("request payload must not start with UTF-8 BOM")
    raw_bytes = encoded_str.encode("utf-8")
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        raise ValueError("request payload must not contain UTF-8 BOM")
    if len(raw_bytes) > MAX_BODY_BYTES:
        raise ValueError(f"request body exceeds {MAX_BODY_BYTES} bytes")
    return raw_bytes


def _validate_probability_range(value: Any, label: str) -> None:
    """Ensure a probability or noul value is a finite number in [0.0, 1.0]."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a numeric value")
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if value < 0.0 or value > 1.0:
        raise ValueError(f"{label} must be within [0.0, 1.0]")


def _validate_box_mapping(box_obj: Any, label: str) -> None:
    """Ensure a box answer mapping has valid normalized coordinates in [0.0, 1.0]."""
    if not isinstance(box_obj, Mapping):
        raise ValueError(f"{label} must be a mapping")
    for key in _BOX_COORD_KEYS:
        if key not in box_obj:
            raise ValueError(f"{label} missing required key: {key}")
        _validate_probability_range(box_obj[key], f"{label}.{key}")
    if box_obj["top"] > box_obj["bottom"]:
        raise ValueError(f"{label}.top must be <= {label}.bottom")
    if box_obj["left"] > box_obj["right"]:
        raise ValueError(f"{label}.left must be <= {label}.right")
    if "confidence" in box_obj:
        _validate_probability_range(box_obj["confidence"], f"{label}.confidence")


def _validate_answers_node(node: Any) -> None:
    """Recursively validate probability, noul, and box ranges in response answers."""
    if isinstance(node, Mapping):
        if all(key in node for key in _BOX_COORD_KEYS):
            _validate_box_mapping(node, "box")
        if "box" in node and "confidence" in node:
            _validate_probability_range(node["confidence"], "box.confidence")
        for k, v in node.items():
            if k == "box":
                if isinstance(v, Mapping):
                    _validate_box_mapping(v, "box")
                elif (
                    isinstance(v, list)
                    and len(v) == 4
                    and all(
                        isinstance(x, (int, float))
                        and not isinstance(x, bool)
                        and math.isfinite(x)
                        for x in v
                    )
                ):
                    pass
                else:
                    _validate_box_mapping(v, "box")
            elif k == "noul":
                _validate_probability_range(v, "noul")
            elif k == "probabilities" and isinstance(v, Mapping):
                for opt, prob in v.items():
                    _validate_probability_range(prob, f"probabilities[{opt}]")
            elif k == "probabilities" and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                for idx, prob in enumerate(v):
                    _validate_probability_range(prob, f"probabilities[{idx}]")
            elif k == "probability":
                _validate_probability_range(v, "probability")
            else:
                _validate_answers_node(v)
    elif isinstance(node, list):
        for item in node:
            _validate_answers_node(item)


def validate_response_payload(data: Any) -> dict[str, Any]:
    """Validate response structure, model field, finiteness, and probability bounds."""
    if not isinstance(data, Mapping):
        raise ValueError("response must be a JSON object")
    if "model" not in data or "answers" not in data:
        raise ValueError("response missing required keys: model, answers")
    model = data["model"]
    if not isinstance(model, str) or not model.strip():
        raise ValueError("response 'model' must be a non-empty string")
    _check_depth_and_finiteness(data, depth=0)
    _validate_answers_node(data["answers"])
    return dict(data)


def _normalize_choice_criteria_body(q_body: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a question body, normalizing sequence choice.criteria to an ordered dict."""
    out = copy.deepcopy(dict(q_body))
    if out.get("type") == "choice" and "criteria" in out:
        criteria = out["criteria"]
        if isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
            out["criteria"] = {str(item): str(item) for item in criteria}
    return out


def _build_systemone_payload(
    model: str,
    state: Mapping[str, Any],
    normalized_questions: Mapping[str, Mapping[str, Any]],
    *,
    assets: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the System-1 wire payload preserving exact dict insertion order."""
    payload: dict[str, Any] = {
        "model": model,
        "state": scrub_egress_payload(dict(state)),
        "questions": {
            str(qid): scrub_egress_payload(_normalize_choice_criteria_body(q_body))
            for qid, q_body in normalized_questions.items()
        },
    }
    if assets:
        payload["assets"] = copy.deepcopy(dict(assets))
    return payload


def _normalize_questions_map(questions: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Deep-copy a sequence of question dicts into an ordered {id: body} map."""
    questions_map: dict[str, dict[str, Any]] = {}
    for idx, q in enumerate(questions):
        q_copy = copy.deepcopy(dict(q))
        qid = str(q_copy.pop("id", f"q_{idx}"))
        questions_map[qid] = q_copy
    return questions_map


def _rotate_choice_questions(
    questions: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Cyclically rotate criteria order for choice questions.

    Returns ``(rotated_questions, did_rotate, has_single_choice)``.
    Supports both Mapping and Sequence (non-str/bytes) criteria.
    Non-choice questions are preserved verbatim.
    """
    rotated: list[dict[str, Any]] = []
    did_rotate = False
    has_single_choice = False
    for q in questions:
        q_copy = copy.deepcopy(dict(q))
        if q_copy.get("type") == "choice":
            criteria = q_copy.get("criteria")
            if isinstance(criteria, Mapping):
                items = list(criteria.items())
                if len(items) >= 2:
                    q_copy["criteria"] = dict(items[1:] + items[:1])
                    did_rotate = True
                else:
                    has_single_choice = True
            elif isinstance(criteria, Sequence) and not isinstance(criteria, (str, bytes)):
                seq = list(criteria)
                if len(seq) >= 2:
                    q_copy["criteria"] = seq[1:] + seq[:1]
                    did_rotate = True
                else:
                    has_single_choice = True
        rotated.append(q_copy)
    return rotated, did_rotate, has_single_choice


def _extract_choice_picks(
    answers: Any,
    *,
    rotated_seq_lengths: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Extract selected choice values per question id for order comparison.

    When ``rotated_seq_lengths`` is provided and a choice pick is a positional
    integer index on a rotated sequence, maps ``(idx + 1) % n`` back to the
    original semantic option index before comparison.
    """
    picks: dict[str, Any] = {}

    def _maybe_unrotate(qid: str, pick: Any) -> Any:
        if (
            rotated_seq_lengths
            and qid in rotated_seq_lengths
            and isinstance(pick, int)
            and not isinstance(pick, bool)
        ):
            n = rotated_seq_lengths[qid]
            if n >= 2:
                return (pick + 1) % n
        return pick

    if isinstance(answers, Mapping):
        for qid, val in answers.items():
            key = str(qid)
            if isinstance(val, Mapping):
                if "choice" in val:
                    picks[key] = _maybe_unrotate(key, val["choice"])
                elif "answer" in val:
                    picks[key] = _maybe_unrotate(key, val["answer"])
                elif isinstance(val.get("probabilities"), Mapping) and val["probabilities"]:
                    picks[key] = max(val["probabilities"].items(), key=lambda kv: kv[1])[0]
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if isinstance(val, Mapping):
                key = str(val.get("id", idx))
                if "choice" in val:
                    picks[key] = _maybe_unrotate(key, val["choice"])
                elif "answer" in val:
                    picks[key] = _maybe_unrotate(key, val["answer"])
                elif isinstance(val.get("probabilities"), Mapping) and val["probabilities"]:
                    picks[key] = max(val["probabilities"].items(), key=lambda kv: kv[1])[0]
    return picks


class BatchMergeError(ValueError):
    """ValueError carrying accumulated batch accounting when sub-batch merge fails."""

    def __init__(
        self,
        message: str,
        *,
        total_attempts: int = 0,
        total_input_tokens: int | None = None,
        total_output_tokens: int | None = None,
    ) -> None:
        super().__init__(message)
        self.total_attempts = total_attempts
        self.total_input_tokens = total_input_tokens
        self.total_output_tokens = total_output_tokens


def _extract_batch_answer_qids(
    answers: Any,
    *,
    require_explicit_list_ids: bool = False,
) -> list[str]:
    """Extract answer IDs in order, preserving duplicates for per-batch validation."""
    qids: list[str] = []
    if isinstance(answers, Mapping):
        for qid in answers.keys():
            qids.append(str(qid))
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if not isinstance(val, Mapping):
                raise ValueError(
                    f"list-form answer entry at index {idx} must be a mapping"
                )
            if require_explicit_list_ids:
                raw_id = val.get("id")
                if raw_id is None or not str(raw_id).strip():
                    raise ValueError(
                        f"list-form answer entry at index {idx} is missing a non-empty 'id'"
                    )
                qids.append(str(raw_id))
            else:
                qids.append(str(val.get("id", idx)))
    elif require_explicit_list_ids:
        raise ValueError(
            f"response 'answers' must be a mapping or list, got {type(answers).__name__}"
        )
    return qids


def _extract_answer_qids(answers: Any) -> set[str]:
    """Extract all question ids present in a response answers object."""
    qids: set[str] = set()
    if isinstance(answers, Mapping):
        for qid in answers.keys():
            qids.add(str(qid))
    elif isinstance(answers, list):
        for idx, val in enumerate(answers):
            if isinstance(val, Mapping):
                qids.add(str(val.get("id", idx)))
    return qids


def _is_max_tokens_exceeded(
    status: DecisionStatus,
    fallback_reason: str | None,
    http_error_summary: str | None,
) -> bool:
    """Return True for a non-retryable HTTP 400 max_tokens_exceeded error."""
    return (
        status == "invalid"
        and fallback_reason == "http_400"
        and isinstance(http_error_summary, str)
        and "max_tokens_exceeded" in http_error_summary.lower()
    )


def _execute_batch_with_bisection(
    *,
    model: str,
    state: Mapping[str, Any],
    batch_qmap: Mapping[str, Mapping[str, Any]],
    wire_assets: Mapping[str, Any] | None,
    url: str,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
    prevalidated_bytes: bytes | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Execute a question batch, recursively bisecting on HTTP 400 max_tokens_exceeded.

    Returns ``(all_ok, records)`` where ``records`` contains every HTTP call executed
    (including failed calls prior to bisection) in execution order.
    """
    extra = (secret,) if secret else ()
    if prevalidated_bytes is not None:
        batch_bytes = prevalidated_bytes
    else:
        batch_payload = _build_systemone_payload(model, state, batch_qmap, assets=wire_assets)
        try:
            batch_bytes = validate_request_payload(batch_payload)
        except (TypeError, ValueError) as exc:
            redacted_exc = _redact_secrets(str(exc), extra_secrets=extra)
            return False, [
                {
                    "qmap": dict(batch_qmap),
                    "requested_model": model,
                    "validated": None,
                    "attempts": 0,
                    "status": "invalid",
                    "fallback_reason": f"invalid_request: {redacted_exc[:120]}",
                    "http_error_summary": None,
                    "raw_response_sha256": None,
                    "input_sha256": None,
                    "latency_ms": 0,
                    "input_tokens": None,
                    "output_tokens": None,
                    "call_id": generate_uuidv7(),
                }
            ]

    batch_input_sha = hashlib.sha256(batch_bytes).hexdigest()
    batch_t0 = time.monotonic()
    post_fn = _facade_attr("_execute_post_with_retry", _execute_post_with_retry)
    validated, attempts, status, fallback_reason, http_error_summary, raw_resp_sha = post_fn(
        url=url,
        body_bytes=batch_bytes,
        headers=headers,
        timeout_s=timeout_s,
        max_retries=max_retries,
        secret=secret,
        opener=opener,
    )
    batch_elapsed = int((time.monotonic() - batch_t0) * 1000)
    record: dict[str, Any] = {
        "qmap": dict(batch_qmap),
        "requested_model": model,
        "validated": validated,
        "attempts": attempts,
        "status": status,
        "fallback_reason": fallback_reason,
        "http_error_summary": http_error_summary,
        "raw_response_sha256": raw_resp_sha,
        "input_sha256": batch_input_sha,
        "latency_ms": batch_elapsed,
        "input_tokens": _extract_input_tokens(validated) if isinstance(validated, Mapping) else None,
        "output_tokens": _extract_output_tokens(validated) if isinstance(validated, Mapping) else None,
        "call_id": generate_uuidv7(),
    }

    if status == "ok" and validated is not None:
        answered_model = str(validated.get("model") or "").strip()
        requested_model = str(model or "").strip()
        if requested_model and answered_model != requested_model:
            record["status"] = "invalid"
            record["validated"] = None
            record["fallback_reason"] = (
                f"answered_model_mismatch:{answered_model or 'empty'}!=expected:{requested_model}"
            )
            return False, [record]
        try:
            raw_qids = _extract_batch_answer_qids(validated.get("answers"))
        except ValueError as exc:
            record["status"] = "invalid"
            record["validated"] = None
            record["fallback_reason"] = f"invalid_answer_entries:{str(exc)[:100]}"
            return False, [record]
        batch_seen: set[str] = set()
        for qid in raw_qids:
            if qid in batch_seen:
                record["status"] = "invalid"
                record["validated"] = None
                record["fallback_reason"] = f"duplicate_answer_id:{qid}"
                return False, [record]
            batch_seen.add(qid)
        if batch_qmap:
            expected_batch_qids = {str(k) for k in batch_qmap.keys()}
            unexpected_qids = batch_seen - expected_batch_qids
            if unexpected_qids:
                record["status"] = "invalid"
                record["validated"] = None
                record["fallback_reason"] = (
                    f"unexpected_answer_ids:{','.join(sorted(unexpected_qids))}"
                )
                return False, [record]
        return True, [record]

    if _is_max_tokens_exceeded(status, fallback_reason, http_error_summary) and len(batch_qmap) > 1:
        items = list(batch_qmap.items())
        mid = len(items) // 2
        left_qmap = dict(items[:mid])
        right_qmap = dict(items[mid:])
        bisect_fn = _facade_attr("_execute_batch_with_bisection", _execute_batch_with_bisection)
        left_ok, left_records = bisect_fn(
            model=model,
            state=state,
            batch_qmap=left_qmap,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
        )
        if not left_ok:
            return False, [record, *left_records]
        right_ok, right_records = bisect_fn(
            model=model,
            state=state,
            batch_qmap=right_qmap,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
        )
        return right_ok, [record, *left_records, *right_records]

    return False, [record]


def _execute_batches_with_bisection(
    *,
    model: str,
    state: Mapping[str, Any],
    batches: Sequence[Mapping[str, Mapping[str, Any]]],
    wire_assets: Mapping[str, Any] | None,
    url: str,
    headers: dict[str, str],
    timeout_s: float,
    max_retries: int,
    secret: str,
    opener: Callable[..., Any] | None,
    single_prevalidated_bytes: bytes | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Execute one or more planned question batches with reactive bisection."""
    all_records: list[dict[str, Any]] = []
    use_prevalidated = len(batches) == 1 and single_prevalidated_bytes is not None
    bisect_fn = _facade_attr("_execute_batch_with_bisection", _execute_batch_with_bisection)
    for batch_qmap in batches:
        ok, recs = bisect_fn(
            model=model,
            state=state,
            batch_qmap=batch_qmap,
            wire_assets=wire_assets,
            url=url,
            headers=headers,
            timeout_s=timeout_s,
            max_retries=max_retries,
            secret=secret,
            opener=opener,
            prevalidated_bytes=single_prevalidated_bytes if use_prevalidated else None,
        )
        all_records.extend(recs)
        if not ok:
            return False, all_records
    return True, all_records


def _merge_batch_records(
    records: Sequence[Mapping[str, Any]],
    *,
    expected_model: str | None = None,
) -> tuple[dict[str, Any], int, int | None, int | None, str | None]:
    """Validate and merge successful sub-batch responses while summing attempts/tokens.

    Validates every successful sub-batch payload before merging so contradictory
    or unexpected model identities across sub-batches cannot disappear.

    Returns ``(merged_answer, total_attempts, total_input_tokens, total_output_tokens, response_sha256)``.
    """
    total_attempts = sum(int(r.get("attempts", 0)) for r in records)
    in_vals = [r["input_tokens"] for r in records if r.get("input_tokens") is not None]
    out_vals = [r["output_tokens"] for r in records if r.get("output_tokens") is not None]
    total_in = sum(in_vals) if in_vals else None
    total_out = sum(out_vals) if out_vals else None

    def _merge_err(message: str) -> BatchMergeError:
        return BatchMergeError(
            message,
            total_attempts=total_attempts,
            total_input_tokens=total_in,
            total_output_tokens=total_out,
        )

    ok_records = [r for r in records if r["status"] == "ok" and isinstance(r.get("validated"), Mapping)]
    if not ok_records:
        raise _merge_err("no successful batch records to merge")

    expected_clean = (
        expected_model.strip()
        if isinstance(expected_model, str) and expected_model.strip()
        else None
    )
    validated_batches: list[dict[str, Any]] = []
    batch_models: list[str] = []
    seen_answer_qids: set[str] = set()
    is_multi_batch = len(ok_records) > 1
    for rec in ok_records:
        try:
            validated_rec = validate_response_payload(rec["validated"])
        except ValueError as exc:
            raise _merge_err(str(exc)) from exc
        batch_model = str(validated_rec["model"]).strip()
        if expected_clean is not None and batch_model != expected_clean:
            raise _merge_err(
                f"batch answered model {batch_model!r} does not match expected model {expected_clean!r}"
            )
        rec_requested = rec.get("requested_model")
        rec_expected = (
            rec_requested.strip()
            if isinstance(rec_requested, str) and rec_requested.strip()
            else None
        )
        if rec_expected is not None and batch_model != rec_expected:
            raise _merge_err(
                f"batch answered model {batch_model!r} does not match requested model {rec_expected!r}"
            )

        try:
            raw_qids = _extract_batch_answer_qids(
                validated_rec.get("answers"),
                require_explicit_list_ids=is_multi_batch,
            )
        except ValueError as exc:
            raise _merge_err(str(exc)) from exc
        batch_seen: set[str] = set()
        for qid in raw_qids:
            if qid in batch_seen:
                raise _merge_err(f"duplicate answer ID within sub-batch: {qid!r}")
            batch_seen.add(qid)
        overlap = seen_answer_qids & batch_seen
        if overlap:
            raise _merge_err(
                f"duplicate answer IDs across sub-batches: {', '.join(sorted(overlap))}"
            )
        seen_answer_qids.update(batch_seen)

        rec_qmap = rec.get("qmap")
        if isinstance(rec_qmap, Mapping):
            expected_batch_qids = {str(k) for k in rec_qmap.keys()}
            unexpected_qids = batch_seen - expected_batch_qids
            if unexpected_qids:
                raise _merge_err(
                    f"sub-batch returned unexpected answer IDs: {', '.join(sorted(unexpected_qids))}"
                )
            if is_multi_batch:
                missing_qids = expected_batch_qids - batch_seen
                if missing_qids:
                    raise _merge_err(
                        f"sub-batch missing requested answer IDs: {', '.join(sorted(missing_qids))}"
                    )

        validated_batches.append(validated_rec)
        batch_models.append(batch_model)

    unique_models = list(dict.fromkeys(batch_models))
    if len(unique_models) > 1:
        raise _merge_err(
            f"contradictory answered models across sub-batches: {', '.join(unique_models)}"
        )

    if len(records) == 1 and len(ok_records) == 1:
        single = copy.deepcopy(validated_batches[0])
        return single, total_attempts, total_in, total_out, ok_records[0].get("raw_response_sha256")

    first_model = unique_models[0]
    answer_nodes = [v.get("answers") for v in validated_batches]
    if all(isinstance(node, Mapping) for node in answer_nodes):
        merged_answers: Any = {}
        for node in answer_nodes:
            for k, v in node.items():
                key = str(k)
                if key in merged_answers:
                    raise _merge_err(f"duplicate answer ID during merge: {key!r}")
                merged_answers[key] = copy.deepcopy(v)
    elif all(isinstance(node, list) for node in answer_nodes):
        merged_answers = []
        for node in answer_nodes:
            for item in node:
                merged_answers.append(copy.deepcopy(item))
    else:
        merged_answers_map: dict[str, Any] = {}
        for node in answer_nodes:
            if isinstance(node, Mapping):
                for k, v in node.items():
                    key = str(k)
                    if key in merged_answers_map:
                        raise _merge_err(f"duplicate answer ID during merge: {key!r}")
                    merged_answers_map[key] = copy.deepcopy(v)
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    if not isinstance(item, Mapping):
                        raise _merge_err(
                            f"list-form answer entry at index {idx} must be a mapping with an explicit 'id'"
                        )
                    raw_id = item.get("id")
                    if raw_id is None or not str(raw_id).strip():
                        raise _merge_err(
                            f"list-form answer entry at index {idx} is missing a non-empty 'id'"
                        )
                    key = str(raw_id)
                    if key in merged_answers_map:
                        raise _merge_err(f"duplicate answer ID during merge: {key!r}")
                    merged_answers_map[key] = copy.deepcopy(item)
            else:
                raise _merge_err(
                    f"unsupported answers container type during merge: {type(node).__name__}"
                )
        merged_answers = merged_answers_map

    try:
        merged_qids = _extract_batch_answer_qids(
            merged_answers,
            require_explicit_list_ids=is_multi_batch,
        )
    except ValueError as exc:
        raise _merge_err(str(exc)) from exc
    if len(merged_qids) != len(seen_answer_qids) or set(merged_qids) != seen_answer_qids:
        raise _merge_err("merged answer IDs do not match validated sub-batch IDs")
    if is_multi_batch and all(isinstance(r.get("qmap"), Mapping) for r in ok_records):
        expected_all_qids = {str(k) for r in ok_records for k in r["qmap"].keys()}
        if set(merged_qids) != expected_all_qids:
            raise _merge_err("merged answer IDs do not match requested question IDs")

    merged: dict[str, Any] = {
        "model": first_model,
        "answers": merged_answers,
    }
    usage: dict[str, int] = {}
    if total_in is not None:
        usage["input_tokens"] = total_in
    if total_out is not None:
        usage["output_tokens"] = total_out
    if usage:
        merged["usage"] = usage

    return merged, total_attempts, total_in, total_out, _sha256_json(merged)
