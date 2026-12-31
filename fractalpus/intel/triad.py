"""CognitiveTriad: S0 (Blood) -> S1 (Jev) -> S2 Embedded (OpenRouter) -> S1 Verify -> S2 Escalation."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.native_bridge import native_redact_egress
from fractalpus.intel.openrouter_client import (
    IntelResult,
    OpenRouterClient,
    redact_egress_text,
)

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0 as _SSOT_JEV_MODEL_SLUG
except ImportError:
    _SSOT_JEV_MODEL_SLUG = HOSTED_JEV_MODEL_ID

DEFAULT_TRIAD_S1_MODEL: str = _SSOT_JEV_MODEL_SLUG
DEFAULT_TRIAD_S2_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

_VALID_EFFECT_OUTCOMES = frozenset({"act", "escalate", "hold"})


def _redact_text(text: str) -> str:
    """Apply mandatory Blood native egress redaction with pure-Python fallback."""
    if not text:
        return text
    native_redacted = native_redact_egress(text)
    return native_redacted if native_redacted is not None else redact_egress_text(text)


def _redact_value(value: Any) -> Any:
    """Recursively redact strings inside escalation payloads before dispatch/receipt."""
    if isinstance(value, str):
        return _redact_text(value)
    if isinstance(value, dict):
        return {k: _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v) for v in value)
    return value


def _normalize_effect_outcome(decision: str | None) -> str:
    """Normalize gate/verify decision strings into the 3-outcome contract."""
    if decision == "hold":
        return "hold"
    if decision in {"escalate", "reject"}:
        return "escalate"
    if decision in _VALID_EFFECT_OUTCOMES:
        return decision
    return "act"


def _default_jev_gate(processed_text: str) -> dict[str, Any] | None:
    """Opt-in hosted Jev S1 gate hook; gracefully degrades when unconfigured or unavailable."""
    api_key = os.environ.get("TYPESAFE_API_KEY", "").strip() or os.environ.get("JEV_API_KEY", "").strip()
    if not api_key:
        return None
    try:
        from fractalpus.smartscripts.jev_s1_adapter import (
            ask_s1_pack,
            decide_tri_state,
        )

        s1_decision = ask_s1_pack(
            state={"text": processed_text},
            questions=[
                {
                    "id": "direct_s2",
                    "type": "noul",
                    "instructions": (
                        "Should this input be handled directly by embedded S2 "
                        "without escalating to a deeper agent?"
                    ),
                }
            ],
            model=DEFAULT_TRIAD_S1_MODEL,
            caller_scope="fractalpus.intel.triad.s1_gate",
        )
        if s1_decision.status != "ok":
            return None
        tri_state = decide_tri_state(s1_decision)
        return {
            "decision": tri_state,
            "model": s1_decision.answered_model or DEFAULT_TRIAD_S1_MODEL,
            "status": s1_decision.status,
            "answer": s1_decision.answer,
            "latency_ms": s1_decision.latency_ms,
            "call_id": s1_decision.call_id,
        }
    except Exception:  # noqa: BLE001
        return None


def _default_escalation_handler(payload: dict[str, Any]) -> dict[str, Any]:
    """Default structured escalation handler returning a live envelope receipt."""
    return {
        "handled": True,
        "handler": "default_escalation_handler",
        "status": "queued_for_escalation",
        "reason": str(payload.get("reason") or "escalation"),
        "outcome": str(payload.get("outcome") or "escalate"),
        "redacted": True,
    }


def _emit_decision_effect_fail_open(
    effect: dict[str, Any],
    *,
    ops_dir: Path | str | None = None,
    phase: str = "triad:run",
    latency_ms: float = 0.0,
) -> None:
    """Optional fail-open ledger emission when ops_dir or FRACTALPUS_OPS_DIR is configured."""
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if ops_dir is not None and str(ops_dir).strip():
        eff_ops: Path | str = ops_dir
    elif env_ops:
        eff_ops = env_ops
    else:
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            "fractalpus.intel.triad",
            phase=phase,
            invoked=True,
            effective=effect.get("claimed_state") == "EFFECTIVE",
            latency_ms=latency_ms,
            provenance="live_execution",
            decision_effect=effect,
            detail={
                "outcome": effect.get("outcome"),
                "s1_model": effect.get("s1_model"),
                "s2_model": effect.get("s2_model"),
            },
            ops_dir=eff_ops,
        )
    except Exception:  # noqa: BLE001
        return


def _build_decision_effect(
    *,
    ok: bool,
    outcome: str,
    layers: list[str],
    s1_model: str,
    s2_model: str | None,
    escalated: bool,
    s1_gate_decision: str | None,
    s2_skipped: bool,
    escalation_handled: bool,
    escalation_handler_name: str | None,
    receipt_id: str,
) -> dict[str, Any]:
    claimed_state = "EFFECTIVE" if (ok or escalation_handled) else "INVOKED"
    return {
        "schema_version": "DecisionEffectV1",
        "producer_id": "fractalpus.intel.triad",
        "claimed_state": claimed_state,
        "provenance": "live_execution",
        "outcome": outcome,
        "layers_fired": list(layers),
        "crash_count": 0 if ok else 1,
        "s1_model": s1_model,
        "s2_model": s2_model,
        "behavioral_delta": {
            "changed": escalated,
            "before": "act" if not escalated else (s1_gate_decision or "s2_embedded"),
            "after": outcome,
            "s2_skipped": s2_skipped,
            "escalation_handled": escalation_handled,
            "escalation_handler_name": escalation_handler_name,
            "receipt_id": receipt_id,
        },
    }


@dataclass(frozen=True, slots=True)
class TriadReceipt:
    """Complete execution receipt showing which CognitiveTriad layers fired."""

    ok: bool
    final_output: str = ""
    parsed_json: Any = None
    layers_fired: tuple[str, ...] = field(default_factory=tuple)
    s1_gate_decision: str | None = None
    s1_verify_decision: str | None = None
    escalated: bool = False
    escalation_payload: dict[str, Any] | None = None
    escalation_handled: bool = False
    escalation_result: Any = None
    escalation_handler_name: str | None = None
    decision_effect: dict[str, Any] | None = None
    latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    cache_hit: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "final_output": self.final_output,
            "parsed_json": self.parsed_json,
            "layers_fired": list(self.layers_fired),
            "s1_gate_decision": self.s1_gate_decision,
            "s1_verify_decision": self.s1_verify_decision,
            "escalated": self.escalated,
            "escalation_payload": self.escalation_payload,
            "escalation_handled": self.escalation_handled,
            "escalation_result": self.escalation_result,
            "escalation_handler_name": self.escalation_handler_name,
            "decision_effect": self.decision_effect,
            "latency_ms": round(self.latency_ms, 3),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "estimated_cost_usd": self.estimated_cost_usd,
            "cache_hit": self.cache_hit,
            "error": self.error,
        }


def _normalize_gate_decision(raw: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(raw, str):
        decision = raw.strip().lower()
        return decision, {"decision": decision}
    if isinstance(raw, dict):
        decision = str(raw.get("decision") or raw.get("action") or "act").strip().lower()
        return decision, dict(raw)
    return "act", {"raw": raw}


class CognitiveTriad:
    """Composes S0 deterministic preprocessing, S1 conformal gating, and S2 embedded OpenRouter."""

    def __init__(
        self,
        *,
        openrouter_client: OpenRouterClient | None = None,
        blood_fn: Callable[[str], str] | None = None,
        jev_fn: Callable[[str], Any] | None = None,
        verify_fn: Callable[[str, IntelResult], Any] | None = None,
        escalation_handler: Callable[[dict[str, Any]], Any] | None = None,
        use_default_jev: bool = False,
        decision_effect_ops_dir: Path | str | None = None,
    ) -> None:
        self.openrouter_client = openrouter_client or OpenRouterClient()
        self.blood_fn = blood_fn
        self.jev_fn = jev_fn
        self.verify_fn = verify_fn
        self.escalation_handler = escalation_handler
        self.use_default_jev = use_default_jev
        self.decision_effect_ops_dir = decision_effect_ops_dir

    def _dispatch_escalation(self, payload: dict[str, Any]) -> tuple[bool, Any, str]:
        if self.escalation_handler is not None:
            handler = self.escalation_handler
            handler_name = getattr(handler, "__name__", None) or type(handler).__name__
        else:
            handler = _default_escalation_handler
            handler_name = "default_escalation_handler"
        try:
            result = handler(payload)
            return True, result, handler_name
        except Exception as exc:  # noqa: BLE001
            return False, {"error": _redact_text(str(exc))}, handler_name

    def run(
        self,
        raw_input: str,
        *,
        system: str | None = None,
        expect_json: bool = False,
        model: str | None = None,
        fast: bool = False,
    ) -> TriadReceipt:
        t0 = time.perf_counter()
        receipt_id = uuid.uuid4().hex
        layers: list[str] = []

        # S0: Deterministic Blood preprocessing & mandatory secret scrubbing
        layers.append("s0_blood")
        processed = self.blood_fn(raw_input) if self.blood_fn is not None else raw_input
        processed = _redact_text(processed)

        # S1: Optional conformal gate (act / escalate / hold)
        s1_gate_decision: str | None = None
        active_jev_fn = self.jev_fn if self.jev_fn is not None else (_default_jev_gate if self.use_default_jev else None)
        if active_jev_fn is not None:
            try:
                raw_gate = active_jev_fn(processed)
            except Exception:  # noqa: BLE001
                raw_gate = None
                s1_gate_decision = "fallback_error"
            if raw_gate is not None:
                layers.append("s1_jev_gate")
                decision, detail = _normalize_gate_decision(raw_gate)
                s1_gate_decision = decision
                if decision in {"escalate", "hold"}:
                    layers.append("s2_agentic_escalation")
                    outcome = _normalize_effect_outcome(decision)
                    esc_payload = _redact_value(
                        {
                            "reason": f"s1_gate_{decision}",
                            "outcome": outcome,
                            "detail": detail,
                            "input_preview": processed[:240],
                        }
                    )
                    esc_handled, esc_result, esc_handler_name = self._dispatch_escalation(esc_payload)
                    latency_ms = (time.perf_counter() - t0) * 1000.0
                    effect = _build_decision_effect(
                        ok=True,
                        outcome=outcome,
                        layers=layers,
                        s1_model=DEFAULT_TRIAD_S1_MODEL,
                        s2_model=None,
                        escalated=True,
                        s1_gate_decision=s1_gate_decision,
                        s2_skipped=True,
                        escalation_handled=esc_handled,
                        escalation_handler_name=esc_handler_name,
                        receipt_id=receipt_id,
                    )
                    _emit_decision_effect_fail_open(
                        effect,
                        ops_dir=self.decision_effect_ops_dir,
                        phase=f"triad:{outcome}",
                        latency_ms=latency_ms,
                    )
                    return TriadReceipt(
                        ok=True,
                        final_output="",
                        layers_fired=tuple(layers),
                        s1_gate_decision=decision,
                        escalated=True,
                        escalation_payload=esc_payload,
                        escalation_handled=esc_handled,
                        escalation_result=esc_result,
                        escalation_handler_name=esc_handler_name,
                        decision_effect=effect,
                        latency_ms=latency_ms,
                    )

        # S2 Embedded: OpenRouter DeepSeek V4.1-1214 (:floor by default, zero caps)
        layers.append("s2_embedded")
        effective_model = model if model is not None else (None if fast else DEFAULT_TRIAD_S2_MODEL)
        if expect_json:
            s2_res = self.openrouter_client.ask_json(
                processed,
                system=system,
                model=effective_model,
                fast=fast,
            )
        else:
            s2_res = self.openrouter_client.ask_text(
                processed,
                system=system,
                model=effective_model,
                fast=fast,
            )

        resolved_s2_model = s2_res.model or effective_model

        if not s2_res.ok:
            layers.append("s2_agentic_escalation")
            outcome = "escalate"
            safe_error = _redact_text(s2_res.error) if s2_res.error else s2_res.error
            esc_payload = _redact_value(
                {
                    "reason": "s2_embedded_failed",
                    "outcome": outcome,
                    "error": safe_error,
                    "error_category": s2_res.error_category,
                    "status_code": s2_res.status_code,
                    "retry_after_s": s2_res.retry_after_s,
                    "fallback_used": s2_res.fallback_used,
                    "input_preview": processed[:240],
                }
            )
            esc_handled, esc_result, esc_handler_name = self._dispatch_escalation(esc_payload)
            latency_ms = (time.perf_counter() - t0) * 1000.0
            effect = _build_decision_effect(
                ok=False,
                outcome=outcome,
                layers=layers,
                s1_model=DEFAULT_TRIAD_S1_MODEL,
                s2_model=resolved_s2_model,
                escalated=True,
                s1_gate_decision=s1_gate_decision,
                s2_skipped=False,
                escalation_handled=esc_handled,
                escalation_handler_name=esc_handler_name,
                receipt_id=receipt_id,
            )
            _emit_decision_effect_fail_open(
                effect,
                ops_dir=self.decision_effect_ops_dir,
                phase="triad:s2_failed",
                latency_ms=latency_ms,
            )
            return TriadReceipt(
                ok=False,
                final_output=s2_res.text,
                parsed_json=s2_res.parsed_json,
                layers_fired=tuple(layers),
                s1_gate_decision=s1_gate_decision,
                escalated=True,
                escalation_payload=esc_payload,
                escalation_handled=esc_handled,
                escalation_result=esc_result,
                escalation_handler_name=esc_handler_name,
                decision_effect=effect,
                latency_ms=latency_ms,
                input_tokens=s2_res.input_tokens,
                output_tokens=s2_res.output_tokens,
                estimated_cost_usd=s2_res.estimated_cost_usd,
                cache_hit=s2_res.cache_hit,
                error=safe_error,
            )

        # S1 Post-Verification sniff test
        s1_verify_decision: str | None = None
        if self.verify_fn is not None:
            layers.append("s1_jev_verify")
            try:
                raw_verify = self.verify_fn(processed, s2_res)
                v_decision, v_detail = _normalize_gate_decision(raw_verify)
                verify_reason = f"s1_verify_{v_decision}"
                verify_error = False
            except Exception as exc:  # noqa: BLE001
                v_decision = "escalate"
                v_detail = {"error": _redact_text(str(exc))}
                verify_reason = "s1_verify_error"
                verify_error = True
            s1_verify_decision = v_decision
            if v_decision in {"escalate", "hold", "reject"}:
                layers.append("s2_agentic_escalation")
                outcome = _normalize_effect_outcome(v_decision)
                esc_payload = _redact_value(
                    {
                        "reason": verify_reason,
                        "outcome": outcome,
                        "detail": v_detail,
                        "input_preview": processed[:240],
                        "s2_output_preview": s2_res.text[:240],
                    }
                )
                esc_handled, esc_result, esc_handler_name = self._dispatch_escalation(esc_payload)
                latency_ms = (time.perf_counter() - t0) * 1000.0
                effect = _build_decision_effect(
                    ok=False,
                    outcome=outcome,
                    layers=layers,
                    s1_model=DEFAULT_TRIAD_S1_MODEL,
                    s2_model=resolved_s2_model,
                    escalated=True,
                    s1_gate_decision=s1_gate_decision,
                    s2_skipped=False,
                    escalation_handled=esc_handled,
                    escalation_handler_name=esc_handler_name,
                    receipt_id=receipt_id,
                )
                _emit_decision_effect_fail_open(
                    effect,
                    ops_dir=self.decision_effect_ops_dir,
                    phase="triad:verify_error" if verify_error else f"triad:verify_{v_decision}",
                    latency_ms=latency_ms,
                )
                return TriadReceipt(
                    ok=False,
                    final_output=s2_res.text,
                    parsed_json=s2_res.parsed_json,
                    layers_fired=tuple(layers),
                    s1_gate_decision=s1_gate_decision,
                    s1_verify_decision=v_decision,
                    escalated=True,
                    escalation_payload=esc_payload,
                    escalation_handled=esc_handled,
                    escalation_result=esc_result,
                    escalation_handler_name=esc_handler_name,
                    decision_effect=effect,
                    latency_ms=latency_ms,
                    input_tokens=s2_res.input_tokens,
                    output_tokens=s2_res.output_tokens,
                    estimated_cost_usd=s2_res.estimated_cost_usd,
                    cache_hit=s2_res.cache_hit,
                    error=verify_reason,
                )

        latency_ms = (time.perf_counter() - t0) * 1000.0
        effect = _build_decision_effect(
            ok=True,
            outcome="act",
            layers=layers,
            s1_model=DEFAULT_TRIAD_S1_MODEL,
            s2_model=resolved_s2_model,
            escalated=False,
            s1_gate_decision=s1_gate_decision,
            s2_skipped=False,
            escalation_handled=False,
            escalation_handler_name=None,
            receipt_id=receipt_id,
        )
        _emit_decision_effect_fail_open(
            effect,
            ops_dir=self.decision_effect_ops_dir,
            phase="triad:act",
            latency_ms=latency_ms,
        )
        return TriadReceipt(
            ok=True,
            final_output=s2_res.text,
            parsed_json=s2_res.parsed_json,
            layers_fired=tuple(layers),
            s1_gate_decision=s1_gate_decision,
            s1_verify_decision=s1_verify_decision,
            escalated=False,
            decision_effect=effect,
            latency_ms=latency_ms,
            input_tokens=s2_res.input_tokens,
            output_tokens=s2_res.output_tokens,
            estimated_cost_usd=s2_res.estimated_cost_usd,
            cache_hit=s2_res.cache_hit,
        )
