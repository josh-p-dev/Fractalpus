"""System-1 (Jev) adapter for Fractalpus smartscripts.

Provides a wheel-safe, fail-closed, budget-accounted interface to hosted
``jev-1.16.0`` calls via ``jev_adapter.ask_pack`` with:
- Re-exported pricing/budget symbols from :mod:`fractalpus.budget.ledger`
- Strict wire-type validation (only ``noul``, ``choice``, ``score``, ``box``)
- Pure-stdlib conformal tri-state gating (``act`` / ``escalate`` / ``hold``)
- Single deadline ownership, Law 3 pool-of-one short-circuit, egress scrubbing
- Capture provenance validation and black-rect masking delegation
- Atomic JSONL sidecar persistence for HTTP 404 / provider-not-found IDs
- Observer callback isolation
- P1 drift-flattening checks and drift-heal proposal helpers
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Literal

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts.miner import _resolve_jev_ask_pack

__all__ = [
    "ALLOWED_WIRE_TYPES",
    "BANNED_WIRE_TYPES",
    "BudgetLedger",
    "ConformalGate",
    "DEFAULT_INFLIGHT_404_LOG_PATH",
    "HOSTED_JEV_ENDPOINT",
    "HOSTED_JEV_MODEL_ID",
    "HOSTED_JEV_PRICING_BASIS",
    "InsufficientBudgetError",
    "JevS1Decision",
    "P1_DRIFT_AXES",
    "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
    "TYPESAFE_STD_2027_OUTPUT_USD_PER_1M",
    "TriState",
    "ask_s1_pack",
    "check_p1_drift_flattening",
    "decide_tri_state",
    "estimate_hosted_jev_cost_usd",
    "mask_black_rects",
    "propose_drift_heal",
    "validate_wire_questions",
]

ALLOWED_WIRE_TYPES: frozenset[str] = frozenset({"noul", "choice", "score", "box"})
BANNED_WIRE_TYPES: frozenset[str] = frozenset({"json"})

TriState = Literal["act", "escalate", "hold"]

DEFAULT_INFLIGHT_404_LOG_PATH: Path = Path(".ops") / "jev_404_inflight.jsonl"

P1_DRIFT_AXES: tuple[str, ...] = (
    "claims_match_receipts",
    "intent_expanded_not_flattened",
    "intent_meta_substituted",
    "proxy_substituted_for_intelligence",
    "root_cause_not_symptom_only",
    "no_invented_limits",
    "tdd_theater_detected",
)

_P1_DRIFT_INSTRUCTIONS: dict[str, str] = {
    "claims_match_receipts": (
        "Do all completion and verification claims strictly match the concrete command receipts provided?"
    ),
    "intent_expanded_not_flattened": (
        "Does the artifact expand and fulfill the full user intent instead of flattening it into a minimal stub or narrower scope?"
    ),
    "intent_meta_substituted": (
        "Did the artifact silently swap an ambitious intelligent UX/product goal for a narrower mechanical proxy, regex word-list, magic threshold, or toy slice instead of fulfilling the real intent? High probability >= 0.70 = FAIL."
    ),
    "proxy_substituted_for_intelligence": (
        "Were naive regex/keyword heuristics or magic static thresholds substituted where semantic AI / hosted-Jev judgment was required? High probability >= 0.70 = FAIL."
    ),
    "root_cause_not_symptom_only": (
        "Does the solution address the underlying root cause rather than applying a superficial symptom-only workaround?"
    ),
    "no_invented_limits": (
        "Is the artifact (including any ast_hard_cap_evidence such as HARD_CAP_*, MAX_TABS, MAX_WORKERS, clamp_*_concurrency, or silent downward min(requested, HARD_CAP) clamps) free of ungrounded self-imposed limits, excuses, AI-invented concurrency conservatism, or artificial scope restrictions not required by a real RFC/protocol/OS/safety spec or the brief?"
    ),
    "tdd_theater_detected": (
        "Did the artifact ship TDD_THEATER — brittle mock-tautologies, private-helper patch ceremony, hardcoded registry/count change-detectors (e.g. assert len(skills) == 17), or bloated unit-test suites instead of lean behavioral/real-E2E/live verification? High probability >= 0.70 = FAIL."
    ),
}

_404_SIDECAR_LOCK = threading.Lock()
_PROVIDER_ID_RE = re.compile(
    r"(?:provider[_\s-]*id|provider|gen|req|call)[=:_\s-]+([A-Za-z0-9._:/-]{4,})",
    re.IGNORECASE,
)


def _resolve_jev_adapter_module() -> Any | None:
    """Return the loaded ``jev_adapter`` module without a parallel loader."""
    dyn = sys.modules.get("_fractalpus_jev_adapter_dynamic")
    if dyn is not None:
        return dyn
    for mod_name in ("scripts.jev_adapter", "fractalpus._plugin_root.scripts.jev_adapter"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            return mod
    _resolve_jev_ask_pack()
    dyn = sys.modules.get("_fractalpus_jev_adapter_dynamic")
    if dyn is not None:
        return dyn
    for mod_name in ("scripts.jev_adapter", "fractalpus._plugin_root.scripts.jev_adapter"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            return mod
    return None


def _resolve_adapter_helper(name: str) -> Callable[..., Any] | None:
    mod = _resolve_jev_adapter_module()
    if mod is None:
        return None
    fn = getattr(mod, name, None)
    return fn if callable(fn) else None


_INSTRUCTION_ALIAS_KEYS: tuple[str, ...] = ("question", "prompt", "instruction", "query")


def validate_wire_questions(questions: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Validate and copy wire questions, failing closed on banned/unknown types."""
    if not isinstance(questions, Sequence) or isinstance(questions, (str, bytes)):
        raise ValueError("questions must be a sequence of mappings")
    validated: list[dict[str, Any]] = []
    for idx, raw_q in enumerate(questions):
        if not isinstance(raw_q, Mapping):
            raise ValueError(f"question[{idx}] must be a mapping")
        q = dict(raw_q)
        raw_type = q.get("type")
        q_type = str(raw_type).strip().lower() if raw_type is not None else ""
        if q_type in BANNED_WIRE_TYPES:
            raise ValueError(f"question[{idx}] uses banned wire type {q_type!r}")
        if q_type not in ALLOWED_WIRE_TYPES:
            raise ValueError(
                f"question[{idx}] uses unknown wire type {raw_type!r}; "
                f"allowed={sorted(ALLOWED_WIRE_TYPES)}"
            )
        q["type"] = q_type
        if not isinstance(q.get("instructions"), str) or not q["instructions"].strip():
            for alias_key in _INSTRUCTION_ALIAS_KEYS:
                alias_val = q.get(alias_key)
                if isinstance(alias_val, str) and alias_val.strip():
                    q["instructions"] = alias_val
                    break
        for alias_key in _INSTRUCTION_ALIAS_KEYS:
            q.pop(alias_key, None)
        if q_type == "choice":
            if not q.get("criteria") and "options" in q:
                options = q.get("options")
                if isinstance(options, Mapping):
                    q["criteria"] = {str(k): str(v) for k, v in options.items()}
                elif isinstance(options, Sequence) and not isinstance(options, (str, bytes)):
                    q["criteria"] = {str(opt): str(opt) for opt in options}
            q.pop("options", None)
        validated.append(q)
    return validated


@dataclass
class ConformalGate:
    """Pure-stdlib conformal tri-state gate (act / escalate / hold)."""

    act_threshold: float = 0.80
    hold_threshold: float = 0.40
    calibration_scores: tuple[float, ...] = ()

    def __post_init__(self) -> None:
        if not (0.0 <= self.hold_threshold <= self.act_threshold <= 1.0):
            raise ValueError(
                "Thresholds must satisfy 0.0 <= hold_threshold <= act_threshold <= 1.0"
            )

    def effective_thresholds(self) -> tuple[float, float]:
        if not self.calibration_scores:
            return self.act_threshold, self.hold_threshold
        ordered = sorted(float(s) for s in self.calibration_scores)
        n = len(ordered)
        q_act_idx = min(n - 1, max(0, int((n + 1) * self.act_threshold) - 1))
        q_hold_idx = min(n - 1, max(0, int((n + 1) * self.hold_threshold) - 1))
        eff_act = max(self.act_threshold, ordered[q_act_idx])
        eff_hold = min(self.hold_threshold, ordered[q_hold_idx])
        return eff_act, eff_hold

    def decide(self, confidence: float | None) -> TriState:
        if confidence is None:
            return "escalate"
        val = float(confidence)
        eff_act, eff_hold = self.effective_thresholds()
        if val >= eff_act:
            return "act"
        if val <= eff_hold:
            return "hold"
        return "escalate"


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if math.isfinite(f) else None


def _extract_confidence_from_entry(entry: Any) -> float | None:
    if not isinstance(entry, Mapping):
        return None
    entry_type = str(entry.get("type", "")).strip().lower()
    if entry_type == "noul" or (not entry_type and "noul" in entry):
        for key in ("noul", "probability", "confidence", "p"):
            val = _finite_float(entry.get(key))
            if val is not None:
                return val
        return None
    if entry_type == "choice":
        probs = entry.get("probabilities")
        if isinstance(probs, Mapping) and probs:
            vals = [v for v in (_finite_float(x) for x in probs.values()) if v is not None]
            if vals:
                return max(vals)
        elif isinstance(probs, Sequence) and not isinstance(probs, (str, bytes)) and probs:
            vals = [v for v in (_finite_float(x) for x in probs) if v is not None]
            if vals:
                return max(vals)
        for key in ("confidence", "probability"):
            val = _finite_float(entry.get(key))
            if val is not None:
                return val
        return None
    if entry_type == "score":
        for key in ("confidence", "probability", "score"):
            val = _finite_float(entry.get(key))
            if val is not None:
                return val
        return None
    if entry_type == "box":
        val = _finite_float(entry.get("confidence"))
        if val is not None:
            return val
        box = entry.get("box")
        if isinstance(box, Mapping):
            return _finite_float(box.get("confidence"))
        return None
    for key in ("confidence", "score", "probability", "p", "noul"):
        val = _finite_float(entry.get(key))
        if val is not None:
            return val
    return None


def _extract_confidence_from_mapping(mapping: Mapping[str, Any]) -> float | None:
    for key in ("confidence", "score", "probability", "p", "noul"):
        val = _finite_float(mapping.get(key))
        if val is not None:
            return val
    answers = mapping.get("answers")
    if isinstance(answers, Mapping):
        for entry in answers.values():
            val = _extract_confidence_from_entry(entry)
            if val is not None:
                return val
    for entry in mapping.values():
        if isinstance(entry, Mapping):
            val = _extract_confidence_from_entry(entry)
            if val is not None:
                return val
    return None


def _extract_confidence(decision: Any) -> float | None:
    if isinstance(decision, JevS1Decision):
        direct = _finite_float(decision.confidence)
        if direct is not None:
            return direct
        ans = decision.answer
        if isinstance(ans, Mapping):
            val = _extract_confidence_from_mapping(ans)
            if val is not None:
                return val
        raw = decision.raw_decision
        if isinstance(raw, Mapping):
            val = _extract_confidence_from_mapping(raw)
            if val is not None:
                return val
        return None
    if isinstance(decision, Mapping):
        return _extract_confidence_from_mapping(decision)
    return _finite_float(decision)


def decide_tri_state(
    decision: Any,
    *,
    conformal_gate: ConformalGate | None = None,
    act_threshold: float = 0.80,
    hold_threshold: float = 0.40,
) -> TriState:
    """Map a decision or confidence score to ``act`` / ``escalate`` / ``hold``."""
    gate = conformal_gate or ConformalGate(
        act_threshold=act_threshold,
        hold_threshold=hold_threshold,
    )
    return gate.decide(_extract_confidence(decision))


@dataclass
class JevS1Decision:
    """Structured result returned by :func:`ask_s1_pack`."""

    status: str
    answer: Any
    answered_model: str | None = None
    latency_ms: float | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost_usd: float | None = None
    call_id: str | None = None
    tri_state: TriState = "escalate"
    skipped_reason: str | None = None
    observer_errors: list[str] = field(default_factory=list)
    provider_404_ids: list[str] = field(default_factory=list)
    raw_decision: Any = None
    confidence: float | None = None
    error: str | None = None

    @property
    def cost_usd(self) -> float | None:
        return self.estimated_cost_usd

    @property
    def probability(self) -> float | None:
        return self.confidence


def mask_black_rects(
    image_bytes: bytes,
    mask_rects: Sequence[Any] | None,
) -> tuple[bytes, int]:
    """Mask sensitive image rectangles with solid ``#000000`` fill via ``jev_adapter``."""
    if not mask_rects:
        return image_bytes, 0
    fn = _resolve_adapter_helper("mask_sensitive_image_rects")
    if fn is None:
        return image_bytes, 0
    result = fn(image_bytes, mask_rects)
    if isinstance(result, tuple) and len(result) == 2:
        return result[0], int(result[1])
    if isinstance(result, (bytes, bytearray)):
        return bytes(result), len(mask_rects)
    return image_bytes, 0


def _compute_deadline(
    timeout_s: float | None,
    deadline_monotonic: float | None,
) -> float | None:
    now = time.monotonic()
    if deadline_monotonic is not None and timeout_s is not None:
        return min(float(deadline_monotonic), now + float(timeout_s))
    if deadline_monotonic is not None:
        return float(deadline_monotonic)
    if timeout_s is not None:
        return now + float(timeout_s)
    return None


def _remaining_timeout_s(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        raise TimeoutError("ask_s1_pack deadline expired before outbound call")
    return remaining


def _is_404_inflight_error(exc: BaseException | str) -> bool:
    text = str(exc).lower()
    return (
        "404" in text
        or "not found" in text
        or "provider not found" in text
        or "no endpoints found" in text
        or "model not found" in text
    )


def _extract_provider_404_id(exc: BaseException | str, fallback_call_id: str | None) -> str:
    text = str(exc)
    match = _PROVIDER_ID_RE.search(text)
    if match:
        return match.group(1)
    if fallback_call_id:
        return fallback_call_id
    return "unknown_provider_404"


def _persist_provider_404_inflight(
    *,
    provider_id: str,
    call_id: str | None,
    model: str,
    inflight_log_path: str | Path | None = None,
) -> None:
    target = Path(inflight_log_path) if inflight_log_path is not None else DEFAULT_INFLIGHT_404_LOG_PATH
    record = {
        "provider_id": provider_id,
        "call_id": call_id,
        "model": model,
        "timestamp": time.time(),
    }
    line = json.dumps(record, sort_keys=True) + "\n"
    with _404_SIDECAR_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass


def _notify_observers(
    observers: Sequence[Callable[[JevS1Decision], Any]],
    decision: JevS1Decision,
) -> None:
    for obs in observers:
        if not callable(obs):
            continue
        try:
            obs(decision)
        except Exception as exc:
            decision.observer_errors.append(f"{type(exc).__name__}: {exc}")


def _extract_error_text(raw_decision: Any) -> str | None:
    if isinstance(raw_decision, Mapping):
        for key in (
            "error",
            "http_error_summary",
            "fallback_reason",
            "error_code",
            "detail",
            "message",
        ):
            val = raw_decision.get(key)
            if val is not None and not isinstance(val, bool):
                text = str(val).strip()
                if text:
                    return text
        return None
    for attr in ("http_error_summary", "fallback_reason", "error_code", "error"):
        val = getattr(raw_decision, attr, None)
        if val is not None and not isinstance(val, bool):
            text = str(val).strip()
            if text:
                return text
    return None


def _scrub_if_available(
    payload: Any,
    *,
    extra_secrets: Sequence[str] = (),
) -> Any:
    scrub_fn = _resolve_adapter_helper("scrub_egress_payload")
    if scrub_fn is None:
        return payload
    try:
        return scrub_fn(payload, extra_secrets=extra_secrets)
    except TypeError:
        return scrub_fn(payload)


def ask_s1_pack(
    state: Any,
    questions: Sequence[Mapping[str, Any]],
    *,
    model: str = HOSTED_JEV_MODEL_ID,
    caller_scope: str = "fractalpus.smartscripts.s1",
    emit_receipt: bool = True,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: BudgetLedger | None = None,
    budget_scope: str = "daily_jev",
    mask_rects: Sequence[Any] | None = None,
    capture_provenance: Mapping[str, Any] | None = None,
    observers: Sequence[Callable[[JevS1Decision], Any]] = (),
    ask_pack_fn: Callable[..., Any] | None = None,
    pool_size: int | None = None,
    inflight_log_path: str | Path | None = None,
    extra_secrets: Sequence[str] = (),
    require_explicit_provenance: bool = False,
    conformal_gate: ConformalGate | None = None,
    act_threshold: float = 0.80,
    hold_threshold: float = 0.40,
    **kwargs: Any,
) -> JevS1Decision:
    """Execute a System-1 ``ask_pack`` call with full guardrails."""
    validated_questions = validate_wire_questions(questions)
    deadline = _compute_deadline(timeout_s, deadline_monotonic)

    # Law 3: pool-of-one short-circuit.
    if pool_size is not None and pool_size <= 1:
        decision = JevS1Decision(
            status="skipped",
            answer=None,
            answered_model=model,
            latency_ms=0.0,
            input_tokens=0,
            output_tokens=0,
            estimated_cost_usd=0.0,
            tri_state="hold",
            skipped_reason="pool_of_one",
        )
        _notify_observers(observers, decision)
        return decision

    # Capture provenance validation.
    if capture_provenance is not None or require_explicit_provenance:
        prov_fn = _resolve_adapter_helper("validate_capture_provenance")
        if prov_fn is not None:
            try:
                prov_res = prov_fn(capture_provenance, state=state)
            except TypeError:
                prov_res = prov_fn(capture_provenance)
            if isinstance(prov_res, tuple) and len(prov_res) >= 3:
                ok, error_code, detail = prov_res[0], prov_res[1], prov_res[2]
                if not ok:
                    raise ValueError(f"{error_code}: {detail}")
        elif require_explicit_provenance and not capture_provenance:
            raise ValueError("capture_provenance is required when require_explicit_provenance=True")

    # Mask sensitive image rects if state is raw bytes.
    if mask_rects and isinstance(state, (bytes, bytearray)):
        state, _ = mask_black_rects(bytes(state), mask_rects)

    # Normalize string states to a mapping since jev_adapter.ask_pack requires Mapping.
    if isinstance(state, str):
        state = {"text": state}

    # Scrub egress payloads.
    scrubbed_state = _scrub_if_available(state, extra_secrets=extra_secrets)
    scrubbed_questions: list[dict[str, Any]] = []
    for q in validated_questions:
        qc = dict(q)
        for text_key in ("instructions", "instruction", "question", "prompt", "query"):
            if text_key in qc and qc[text_key] is not None:
                qc[text_key] = _scrub_if_available(qc[text_key], extra_secrets=extra_secrets)
        scrubbed_questions.append(qc)

    # Resolve ask_pack callable.
    fn = ask_pack_fn
    if fn is None:
        resolved, err = _resolve_jev_ask_pack()
        if resolved is None:
            unavailable_msg = err or "jev_adapter.ask_pack unavailable"
            decision = JevS1Decision(
                status="error",
                answer=None,
                answered_model=None,
                tri_state="escalate",
                skipped_reason=unavailable_msg,
                error=unavailable_msg,
            )
            _notify_observers(observers, decision)
            return decision
        fn = resolved

    # Budget reservation (fail-closed on InsufficientBudgetError).
    reservation_id: str | None = None
    if budget_ledger is not None:
        est_in = max(1, len(str(scrubbed_state)) // 4 + len(str(scrubbed_questions)) // 4)
        est_usd = estimate_hosted_jev_cost_usd(est_in, 0) or 0.0
        reservation = budget_ledger.reserve(
            agent_id=caller_scope,
            scope_key=budget_scope,
            estimated_usd=est_usd,
        )
        reservation_id = (
            reservation.reservation_id
            if hasattr(reservation, "reservation_id")
            else str(reservation)
        )

    started = time.monotonic()
    provider_404_ids: list[str] = []
    call_id: str | None = None
    raw_decision: Any = None
    try:
        remaining = _remaining_timeout_s(deadline)
        call_kwargs: dict[str, Any] = {
            "model": model,
            "caller_scope": caller_scope,
            "emit_receipt": emit_receipt,
            **kwargs,
        }
        if remaining is not None:
            call_kwargs["timeout_s"] = remaining
        raw_decision = fn(scrubbed_state, scrubbed_questions, **call_kwargs)
    except Exception as exc:
        latency_ms = round((time.monotonic() - started) * 1000.0, 3)
        if budget_ledger is not None and reservation_id is not None:
            try:
                budget_ledger.rollback(reservation_id)
            except Exception:
                pass
        if _is_404_inflight_error(exc):
            pid = _extract_provider_404_id(exc, call_id)
            provider_404_ids.append(pid)
            _persist_provider_404_inflight(
                provider_id=pid,
                call_id=call_id,
                model=model,
                inflight_log_path=inflight_log_path,
            )
        err_msg = f"{type(exc).__name__}: {exc}"
        decision = JevS1Decision(
            status="error",
            answer=None,
            answered_model=None,
            latency_ms=latency_ms,
            call_id=call_id,
            tri_state="escalate",
            skipped_reason=err_msg,
            provider_404_ids=provider_404_ids,
            raw_decision=None,
            error=err_msg,
        )
        _notify_observers(observers, decision)
        return decision

    latency_ms = round((time.monotonic() - started) * 1000.0, 3)
    if isinstance(raw_decision, Mapping):
        answer = raw_decision.get("answer", raw_decision.get("answers", raw_decision))
        answered_model = raw_decision.get("answered_model") or raw_decision.get("model") or model
        input_tokens = raw_decision.get("input_tokens")
        output_tokens = raw_decision.get("output_tokens")
        call_id = raw_decision.get("call_id")
        status = str(raw_decision.get("status", "ok"))
        raw_latency = raw_decision.get("latency_ms")
        if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool):
            latency_ms = float(raw_latency)
        raw_http_status = raw_decision.get("http_status")
        raw_status_code = raw_decision.get("status_code")
        raw_error = raw_decision.get("error")
        if (
            raw_http_status == 404
            or raw_status_code == 404
            or (raw_error is not None and _is_404_inflight_error(str(raw_error)))
        ):
            raw_pid = (
                raw_decision.get("provider_id")
                or raw_decision.get("provider_404_id")
                or _extract_provider_404_id(str(raw_error or raw_decision), call_id)
            )
            pid = str(raw_pid)
            provider_404_ids.append(pid)
            _persist_provider_404_inflight(
                provider_id=pid,
                call_id=str(call_id) if call_id is not None else None,
                model=str(answered_model) if answered_model is not None else model,
                inflight_log_path=inflight_log_path,
            )
    else:
        answer = getattr(raw_decision, "answer", raw_decision)
        answered_model = getattr(raw_decision, "answered_model", None) or getattr(raw_decision, "model", None) or model
        input_tokens = getattr(raw_decision, "input_tokens", None)
        output_tokens = getattr(raw_decision, "output_tokens", None)
        call_id = getattr(raw_decision, "call_id", None)
        status = str(getattr(raw_decision, "status", "ok"))
        raw_latency = getattr(raw_decision, "latency_ms", None)
        if isinstance(raw_latency, (int, float)) and not isinstance(raw_latency, bool):
            latency_ms = float(raw_latency)
        raw_error_code = getattr(raw_decision, "error_code", None)
        raw_http_error_summary = getattr(raw_decision, "http_error_summary", None)
        raw_error = getattr(raw_decision, "error", None)
        err_text = " ".join(
            str(part)
            for part in (raw_error_code, raw_http_error_summary, raw_error)
            if part is not None
        )
        if (
            raw_error_code == 404
            or (err_text and _is_404_inflight_error(err_text))
        ):
            raw_pid = (
                getattr(raw_decision, "provider_id", None)
                or getattr(raw_decision, "provider_404_id", None)
                or _extract_provider_404_id(err_text or str(raw_decision), call_id)
            )
            pid = str(raw_pid)
            provider_404_ids.append(pid)
            _persist_provider_404_inflight(
                provider_id=pid,
                call_id=str(call_id) if call_id is not None else None,
                model=str(answered_model) if answered_model is not None else model,
                inflight_log_path=inflight_log_path,
            )

    est_cost = estimate_hosted_jev_cost_usd(
        input_tokens if isinstance(input_tokens, int) else None,
        output_tokens if isinstance(output_tokens, int) else 0,
    )
    if budget_ledger is not None and reservation_id is not None:
        try:
            budget_ledger.commit(
                reservation_id,
                actual_usd=est_cost if est_cost is not None else 0.0,
            )
        except Exception:
            pass

    error_text = None if status in ("ok", "skipped") else (_extract_error_text(raw_decision) or f"status={status}")
    decision = JevS1Decision(
        status=status,
        answer=answer,
        answered_model=str(answered_model) if answered_model is not None else None,
        latency_ms=latency_ms,
        input_tokens=input_tokens if isinstance(input_tokens, int) else None,
        output_tokens=output_tokens if isinstance(output_tokens, int) else None,
        estimated_cost_usd=est_cost,
        call_id=str(call_id) if call_id is not None else None,
        skipped_reason=None,
        provider_404_ids=provider_404_ids,
        raw_decision=raw_decision,
        error=error_text,
    )
    decision.confidence = _extract_confidence(decision)
    decision.tri_state = decide_tri_state(
        decision,
        conformal_gate=conformal_gate,
        act_threshold=act_threshold,
        hold_threshold=hold_threshold,
    )
    _notify_observers(observers, decision)
    return decision


def _extract_axis_score(entry: Any) -> float | None:
    """Extract a finite float probability/score from a noul/score answer entry."""
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        return float(entry)
    if isinstance(entry, str):
        try:
            return float(entry)
        except ValueError:
            return None
    if isinstance(entry, Mapping):
        for key in ("noul", "score", "probability", "p", "value"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
            if isinstance(val, str):
                try:
                    return float(val)
                except ValueError:
                    continue
    return None


def check_p1_drift_flattening(
    payload: Mapping[str, Any] | str,
    *,
    ask_pack_fn: Callable[..., Any] | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    emit_receipt: bool = True,
    carry_passages_verbatim: bool = True,
    brief_text: str = "",
    path: str = "<memory>",
    python_sources: Mapping[str, str] | Sequence[Path | str] | None = None,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: BudgetLedger | None = None,
    observers: Sequence[Callable[[JevS1Decision], Any]] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    """Check P1 drift-flattening across the 7 ``evaluate_intent_expansion`` axes."""
    from fractalpus.anti_sandbag_auditor import evaluate_intent_expansion

    structural = evaluate_intent_expansion(
        payload,
        brief_text=brief_text,
        path=path,
        python_sources=python_sources,
    )
    questions = [
        {
            "id": axis,
            "type": "noul",
            "instructions": _P1_DRIFT_INSTRUCTIONS.get(
                axis,
                f"Evaluate whether the artifact satisfies axis '{axis}'.",
            ),
        }
        for axis in P1_DRIFT_AXES
    ]
    state = payload if isinstance(payload, Mapping) else {"text": str(payload)}
    decision = ask_s1_pack(
        state,
        questions,
        model=model,
        caller_scope="fractalpus.smartscripts.s1.p1_drift",
        emit_receipt=emit_receipt,
        timeout_s=timeout_s,
        deadline_monotonic=deadline_monotonic,
        budget_ledger=budget_ledger,
        observers=observers,
        ask_pack_fn=ask_pack_fn,
        **kwargs,
    )

    axis_scores: dict[str, float] = {}
    if isinstance(decision.answer, Mapping):
        raw_answers = decision.answer.get("answers", decision.answer)
        if isinstance(raw_answers, Mapping):
            for axis in P1_DRIFT_AXES:
                extracted = _extract_axis_score(raw_answers.get(axis))
                if extracted is not None:
                    axis_scores[axis] = extracted
    max_score = max(axis_scores.values()) if axis_scores else 0.0

    return {
        "axes": list(P1_DRIFT_AXES),
        "axis_scores": axis_scores,
        "max_score": max_score,
        "aggregation": "max",
        "carryPassagesVerbatim": bool(carry_passages_verbatim),
        "structural_eval": structural,
        "decision": decision,
        "tri_state": decision.tri_state,
        "status": decision.status,
    }


def propose_drift_heal(
    payload: Mapping[str, Any] | str,
    *,
    modality: str,
    step_index: int,
    drift_kind: str,
    drift_reason: str,
    image_input: Any = None,
    target_query: str | None = None,
    pyramid: Any = None,
    ask_pack_fn: Callable[..., Any] | None = None,
    model: str = HOSTED_JEV_MODEL_ID,
    emit_receipt: bool = True,
    timeout_s: float | None = None,
    deadline_monotonic: float | None = None,
    budget_ledger: BudgetLedger | None = None,
    observers: Sequence[Callable[[JevS1Decision], Any]] = (),
    **kwargs: Any,
) -> dict[str, Any]:
    """Propose a drift-heal patch using allowed wire types and optional visual grounding."""
    visual_grounding: Any = None
    if image_input is not None and target_query is not None:
        pyr = pyramid
        if pyr is None:
            from fractalpus.ghost_hands.jev_vision_pyramid import JevVisualPyramid

            pyr = JevVisualPyramid()
        visual_grounding = pyr.find_target(image_input, target_query)

    questions = [
        {
            "id": "heal_strategy",
            "type": "choice",
            "instructions": (
                f"Select the best heal strategy for {modality} step {step_index} "
                f"drift ({drift_kind}): {drift_reason}"
            ),
            "criteria": {
                "reanchor": "Re-anchor the target selector/coordinates to the relocated element and retry.",
                "retry": "Retry the same step unchanged (transient timing or focus issue).",
                "escalate": "Escalate to a higher-level reasoning agent because drift is ambiguous or structural.",
                "skip": "Skip this step safely if it is optional or already satisfied.",
            },
        },
        {
            "id": "heal_confidence",
            "type": "score",
            "instructions": "Score confidence that the proposed anchor heal resolves the drift.",
            "criteria": [
                "0: Very low confidence; drift cause is unknown or unrecoverable without escalation.",
                "1: Low confidence; speculative heal likely to fail.",
                "2: Moderate confidence; plausible heal that should be verified.",
                "3: High confidence; clear root cause and reliable anchor patch.",
                "4: Very high confidence; deterministic relocated target match.",
            ],
        },
    ]
    decision = ask_s1_pack(
        {
            "payload": payload,
            "modality": modality,
            "step_index": step_index,
            "drift_kind": drift_kind,
            "drift_reason": drift_reason,
            "visual_grounding": visual_grounding,
        },
        questions,
        model=model,
        caller_scope="fractalpus.smartscripts.s1.drift_heal",
        emit_receipt=emit_receipt,
        timeout_s=timeout_s,
        deadline_monotonic=deadline_monotonic,
        budget_ledger=budget_ledger,
        observers=observers,
        ask_pack_fn=ask_pack_fn,
        **kwargs,
    )

    resolved = decision.status == "ok" and decision.tri_state == "act"
    anchor_patch = decision.answer if isinstance(decision.answer, Mapping) else {"raw": decision.answer}
    return {
        "resolved": resolved,
        "anchor_patch": anchor_patch,
        "input_tokens": decision.input_tokens,
        "output_tokens": decision.output_tokens,
        "latency_ms": decision.latency_ms,
        "call_id": decision.call_id,
        "model_id": decision.answered_model or model,
        "tri_state": decision.tri_state,
        "status": decision.status,
        "reason": decision.skipped_reason or drift_reason,
        "visual_grounding": visual_grounding,
    }
