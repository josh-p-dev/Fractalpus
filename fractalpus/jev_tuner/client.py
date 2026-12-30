"""Hosted jev-1.16.0 client, deterministic test evaluator, and verifiable API receipts."""

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from fractalpus import jev_adapter
from fractalpus.jev_receipts import redact_error_summary

DEFAULT_MODEL = "jev-1.16.0"
DEFAULT_BASE_URL = "https://api.typesafe.ai"
DEFAULT_ENDPOINT = "/v1/systemone"

_API_KEY_ENV_NAMES: tuple[str, ...] = ("JEV_API_KEY", "SYSTEMONE_API_KEY")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_canonical(payload: Any) -> str:
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _clamp_prob(value: float) -> float:
    return min(1.0, max(0.0, float(value)))


@dataclass(frozen=True)
class JevApiReceipt:
    """Verifiable receipt emitted for every evaluator invocation."""

    provider: str
    model: str
    endpoint: str
    status_code: int | None
    request_id: str | None
    latency_ms: int
    timestamp_utc: str
    live_hosted: bool
    input_sha256: str
    output_sha256: str
    harness: str
    ok: bool
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "endpoint": self.endpoint,
            "status_code": self.status_code,
            "request_id": self.request_id,
            "latency_ms": int(self.latency_ms),
            "timestamp_utc": self.timestamp_utc,
            "live_hosted": bool(self.live_hosted),
            "input_sha256": self.input_sha256,
            "output_sha256": self.output_sha256,
            "harness": self.harness,
            "ok": bool(self.ok),
            "error": self.error,
        }


class HostedJevError(RuntimeError):
    """Raised when a hosted Jev evaluation cannot complete."""

    def __init__(
        self,
        message: str,
        *,
        status: str = "error",
        error_code: str = "hosted_jev_error",
        receipt: JevApiReceipt | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.receipt = receipt


@dataclass(frozen=True)
class HostedJevConfig:
    """Configuration for :class:`HostedJevClient`."""

    api_key: str | None = None
    model: str = DEFAULT_MODEL
    base_url: str = DEFAULT_BASE_URL
    endpoint: str = DEFAULT_ENDPOINT
    timeout_s: float = 30.0
    receipts_path: Path | None = None


@dataclass(frozen=True)
class EvaluationResult:
    """Normalized probability and decision output with verifiable receipt."""

    probabilities: dict[str, float]
    decision: str
    receipt: JevApiReceipt
    raw_answer: dict[str, Any]


class EvaluatorProtocol(Protocol):
    """Protocol implemented by hosted and deterministic test evaluators."""

    def evaluate(
        self,
        case: Mapping[str, Any],
        pack: Mapping[str, Any],
    ) -> EvaluationResult: ...


def _synthesize_questions(
    case: Mapping[str, Any],
    pack: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], str, list[str] | None]:
    raw_questions = pack.get("questions")
    if isinstance(raw_questions, list) and raw_questions:
        questions = [dict(q) for q in raw_questions if isinstance(q, Mapping)]
        if questions:
            first = questions[0]
            qid = str(first.get("id") or "eval")
            raw_labels = first.get("options") or first.get("labels") or pack.get("labels") or case.get("labels")
            labels = (
                [str(lbl) for lbl in raw_labels]
                if isinstance(raw_labels, (list, tuple)) and raw_labels
                else None
            )
            return questions, qid, labels

    raw_labels = pack.get("labels")
    if raw_labels is None:
        raw_labels = case.get("labels")
    labels = (
        [str(lbl) for lbl in raw_labels]
        if isinstance(raw_labels, (list, tuple)) and raw_labels
        else None
    )

    qid = str(pack.get("question_id") or case.get("question_id") or "eval")
    instructions = str(
        pack.get("instructions")
        or pack.get("prompt")
        or case.get("instructions")
        or case.get("prompt")
        or case.get("text")
        or "Evaluate the case according to the rubric."
    )

    if labels and len(labels) >= 2:
        q_type = str(pack.get("question_type") or "choice")
        question: dict[str, Any] = {
            "id": qid,
            "type": q_type,
            "instructions": instructions,
        }
        if q_type == "choice":
            raw_criteria = pack.get("criteria")
            if isinstance(raw_criteria, Mapping) and raw_criteria:
                question["criteria"] = {
                    str(k): str(v) for k, v in raw_criteria.items()
                }
            else:
                question["criteria"] = {lbl: lbl for lbl in labels}
    else:
        question = {
            "id": qid,
            "type": str(pack.get("question_type") or "noul"),
            "instructions": instructions,
        }

    return [question], qid, labels


def _normalize_probs(probs: Mapping[str, float]) -> dict[str, float]:
    cleaned = {str(k): _clamp_prob(v) for k, v in probs.items()}
    total = sum(cleaned.values())
    if total > 0.0 and abs(total - 1.0) > 1e-6:
        return {k: v / total for k, v in cleaned.items()}
    return cleaned


def _extract_probs_and_decision(
    answer: Any,
    question_id: str,
    labels: list[str] | None,
) -> tuple[dict[str, float], str, dict[str, Any]]:
    raw_answer: dict[str, Any] = (
        dict(answer) if isinstance(answer, Mapping) else {"value": answer}
    )

    candidate: Any = answer
    if isinstance(answer, Mapping):
        nested_answers = answer.get("answers")
        if isinstance(nested_answers, Mapping) and question_id in nested_answers:
            candidate = nested_answers[question_id]
        elif question_id in answer:
            candidate = answer[question_id]

    if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
        p = _clamp_prob(float(candidate))
        probs = {"yes": p, "no": 1.0 - p}
        return probs, ("yes" if p >= 0.5 else "no"), raw_answer

    if isinstance(candidate, Mapping):
        if "noul" in candidate and isinstance(candidate["noul"], (int, float)) and not isinstance(candidate["noul"], bool):
            p = _clamp_prob(float(candidate["noul"]))
            probs = {"yes": p, "no": 1.0 - p}
            return probs, ("yes" if p >= 0.5 else "no"), raw_answer

        if "yes" in candidate and "no" in candidate:
            y_val, n_val = candidate.get("yes"), candidate.get("no")
            if isinstance(y_val, (int, float)) and isinstance(n_val, (int, float)):
                probs = _normalize_probs({"yes": float(y_val), "no": float(n_val)})
                decision = "yes" if probs["yes"] >= probs["no"] else "no"
                return probs, decision, raw_answer

        prob_map = candidate.get("probabilities")
        if isinstance(prob_map, Mapping) and prob_map:
            numeric = {
                str(k): float(v)
                for k, v in prob_map.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            if numeric:
                probs = _normalize_probs(numeric)
                pick = candidate.get("pick") or candidate.get("choice")
                decision = (
                    str(pick)
                    if pick is not None
                    else max(probs.items(), key=lambda kv: (kv[1], kv[0]))[0]
                )
                return probs, decision, raw_answer

        pick = candidate.get("pick") or candidate.get("choice")
        if pick is not None:
            decision = str(pick)
            if labels:
                probs = {lbl: (1.0 if lbl == decision else 0.0) for lbl in labels}
            else:
                probs = {decision: 1.0}
            return probs, decision, raw_answer

        if "probability" in candidate:
            p_val = candidate.get("probability")
            if isinstance(p_val, (int, float)) and not isinstance(p_val, bool):
                p = _clamp_prob(float(p_val))
                probs = {"yes": p, "no": 1.0 - p}
                return probs, ("yes" if p >= 0.5 else "no"), raw_answer

    return {}, "", raw_answer


class HostedJevClient:
    """Hosted ``jev-1.16.0`` client wrapping ``fractalpus.jev_adapter.ask_pack``."""

    def __init__(self, config: HostedJevConfig | None = None) -> None:
        self.config = config if config is not None else HostedJevConfig()

    @classmethod
    def from_env(
        cls,
        *,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        endpoint: str = DEFAULT_ENDPOINT,
        timeout_s: float = 30.0,
        receipts_path: Path | None = None,
    ) -> HostedJevClient:
        api_key: str | None = None
        for env_name in _API_KEY_ENV_NAMES:
            val = os.environ.get(env_name, "").strip()
            if val:
                api_key = val
                break
        return cls(
            HostedJevConfig(
                api_key=api_key,
                model=model,
                base_url=base_url,
                endpoint=endpoint,
                timeout_s=timeout_s,
                receipts_path=receipts_path,
            )
        )

    def is_configured(self) -> bool:
        """Return True iff a non-empty API key is configured."""
        return bool(self.config.api_key and self.config.api_key.strip())

    def evaluate(
        self,
        case: Mapping[str, Any],
        pack: Mapping[str, Any],
    ) -> EvaluationResult:
        """Evaluate ``case`` with ``pack`` against the hosted Jev API.

        Fails closed with a structured ``JevApiReceipt`` and raises
        :class:`HostedJevError` when the API key is missing or the call fails.
        """
        questions, question_id, labels = _synthesize_questions(case, pack)
        state = dict(case)
        input_sha256 = _sha256_canonical(
            {"model": self.config.model, "state": state, "questions": questions}
        )
        full_endpoint = f"{self.config.base_url.rstrip('/')}/{self.config.endpoint.lstrip('/')}"
        now_utc = _utc_now_iso()

        if not self.is_configured():
            error_msg = (
                "Hosted Jev API key is not configured (set JEV_API_KEY or SYSTEMONE_API_KEY)."
            )
            receipt = JevApiReceipt(
                provider="typesafe",
                model=self.config.model,
                endpoint=full_endpoint,
                status_code=None,
                request_id=None,
                latency_ms=0,
                timestamp_utc=now_utc,
                live_hosted=False,
                input_sha256=input_sha256,
                output_sha256=_sha256_canonical({"error": "missing_api_key"}),
                harness="hosted_jev_api",
                ok=False,
                error=error_msg,
            )
            raise HostedJevError(
                error_msg,
                status="unconfigured",
                error_code="missing_api_key",
                receipt=receipt,
            )

        started = time.perf_counter()
        try:
            decision = jev_adapter.ask_pack(
                state,
                questions,
                model=self.config.model,
                base_url=self.config.base_url,
                timeout_s=self.config.timeout_s,
                caller_scope="fractalpus.jev_tuner",
                receipt_ledger_path=self.config.receipts_path,
                emit_receipt=self.config.receipts_path is not None,
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000)
            err_summary = redact_error_summary(f"{type(exc).__name__}: {exc}")
            receipt = JevApiReceipt(
                provider="typesafe",
                model=self.config.model,
                endpoint=full_endpoint,
                status_code=None,
                request_id=None,
                latency_ms=elapsed_ms,
                timestamp_utc=now_utc,
                live_hosted=False,
                input_sha256=input_sha256,
                output_sha256=_sha256_canonical({"error": err_summary}),
                harness="hosted_jev_api",
                ok=False,
                error=err_summary,
            )
            raise HostedJevError(
                err_summary,
                status="error",
                error_code="ask_pack_exception",
                receipt=receipt,
            ) from exc

        elapsed_ms = int(
            getattr(decision, "latency_ms", None)
            if getattr(decision, "latency_ms", None) is not None
            else round((time.perf_counter() - started) * 1000)
        )
        ok = getattr(decision, "status", None) == "ok"
        status_code_raw = getattr(decision, "http_status", None)
        status_code = 200 if (ok and status_code_raw is None) else (
            int(status_code_raw) if isinstance(status_code_raw, int) else None
        )
        request_id_raw = getattr(decision, "call_id", None)
        request_id = str(request_id_raw) if request_id_raw is not None else None
        answered_model = str(
            getattr(decision, "answered_model", None)
            or getattr(decision, "requested_model", None)
            or self.config.model
        )

        if not ok:
            err_summary = redact_error_summary(
                getattr(decision, "http_error_summary", None)
                or getattr(decision, "fallback_reason", None)
                or getattr(decision, "error_code", None)
                or f"jev_status_{getattr(decision, 'status', 'error')}"
            )
            receipt = JevApiReceipt(
                provider="typesafe",
                model=answered_model,
                endpoint=full_endpoint,
                status_code=status_code,
                request_id=request_id,
                latency_ms=elapsed_ms,
                timestamp_utc=now_utc,
                live_hosted=False,
                input_sha256=input_sha256,
                output_sha256=_sha256_canonical({"error": err_summary}),
                harness="hosted_jev_api",
                ok=False,
                error=err_summary,
            )
            raise HostedJevError(
                err_summary,
                status=str(getattr(decision, "status", "error")),
                error_code=str(getattr(decision, "error_code", None) or "jev_api_error"),
                receipt=receipt,
            )

        probs, picked, raw_answer = _extract_probs_and_decision(
            getattr(decision, "answer", None),
            question_id,
            labels,
        )
        receipt = JevApiReceipt(
            provider="typesafe",
            model=answered_model,
            endpoint=full_endpoint,
            status_code=status_code,
            request_id=request_id,
            latency_ms=elapsed_ms,
            timestamp_utc=now_utc,
            live_hosted=True,
            input_sha256=input_sha256,
            output_sha256=_sha256_canonical(raw_answer),
            harness="hosted_jev_api",
            ok=True,
            error=None,
        )
        return EvaluationResult(
            probabilities=probs,
            decision=picked,
            receipt=receipt,
            raw_answer=raw_answer,
        )


class DeterministicTestEvaluator:
    """Deterministic test-only evaluator; never emits ``live_hosted=True``."""

    def __init__(
        self,
        fn: Callable[
            [Mapping[str, Any], Mapping[str, Any]],
            Mapping[str, float] | tuple[Mapping[str, float], str],
        ],
        *,
        model: str = DEFAULT_MODEL,
    ) -> None:
        self._fn = fn
        self.model = model

    def evaluate(
        self,
        case: Mapping[str, Any],
        pack: Mapping[str, Any],
    ) -> EvaluationResult:
        started = time.perf_counter()
        input_sha256 = _sha256_canonical(
            {"model": self.model, "case": dict(case), "pack": dict(pack)}
        )
        out = self._fn(case, pack)
        if isinstance(out, tuple) and len(out) == 2:
            raw_probs, decision = out
            probs = _normalize_probs(raw_probs)
            picked = str(decision)
        else:
            probs = _normalize_probs(out)
            picked = (
                max(probs.items(), key=lambda kv: (kv[1], kv[0]))[0]
                if probs
                else ""
            )

        raw_answer = {"probabilities": dict(probs), "decision": picked}
        elapsed_ms = round((time.perf_counter() - started) * 1000)
        receipt = JevApiReceipt(
            provider="deterministic_test",
            model=self.model,
            endpoint="local://deterministic-test",
            status_code=200,
            request_id=f"det-{uuid.uuid4().hex[:12]}",
            latency_ms=elapsed_ms,
            timestamp_utc=_utc_now_iso(),
            live_hosted=False,
            input_sha256=input_sha256,
            output_sha256=_sha256_canonical(raw_answer),
            harness="deterministic_test",
            ok=True,
            error=None,
        )
        return EvaluationResult(
            probabilities=probs,
            decision=picked,
            receipt=receipt,
            raw_answer=raw_answer,
        )


__all__ = [
    "DEFAULT_BASE_URL",
    "DEFAULT_ENDPOINT",
    "DEFAULT_MODEL",
    "DeterministicTestEvaluator",
    "EvaluationResult",
    "EvaluatorProtocol",
    "HostedJevClient",
    "HostedJevConfig",
    "HostedJevError",
    "JevApiReceipt",
]
