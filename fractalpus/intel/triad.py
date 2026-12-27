"""CognitiveTriad: S0 (Blood) -> S1 (Jev) -> S2 Embedded (OpenRouter) -> S1 Verify -> S2 Escalation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import time
from typing import Any

from fractalpus.intel.native_bridge import native_redact_egress
from fractalpus.intel.openrouter_client import (
    IntelResult,
    OpenRouterClient,
    redact_egress_text,
)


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
    ) -> None:
        self.openrouter_client = openrouter_client or OpenRouterClient()
        self.blood_fn = blood_fn
        self.jev_fn = jev_fn
        self.verify_fn = verify_fn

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
        layers: list[str] = []

        # S0: Deterministic Blood preprocessing & mandatory secret scrubbing
        layers.append("s0_blood")
        processed = self.blood_fn(raw_input) if self.blood_fn is not None else raw_input
        native_redacted = native_redact_egress(processed)
        processed = native_redacted if native_redacted is not None else redact_egress_text(processed)

        # S1: Optional conformal gate (act / escalate / hold)
        s1_gate_decision: str | None = None
        if self.jev_fn is not None:
            layers.append("s1_jev_gate")
            decision, detail = _normalize_gate_decision(self.jev_fn(processed))
            s1_gate_decision = decision
            if decision in {"escalate", "hold"}:
                layers.append("s2_agentic_escalation")
                return TriadReceipt(
                    ok=True,
                    final_output="",
                    layers_fired=tuple(layers),
                    s1_gate_decision=decision,
                    escalated=True,
                    escalation_payload={
                        "reason": f"s1_gate_{decision}",
                        "detail": detail,
                        "input_preview": processed[:240],
                    },
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

        # S2 Embedded: OpenRouter DeepSeek V4.1-1214
        layers.append("s2_embedded")
        if expect_json:
            s2_res = self.openrouter_client.ask_json(
                processed,
                system=system,
                model=model,
                fast=fast,
            )
        else:
            s2_res = self.openrouter_client.ask_text(
                processed,
                system=system,
                model=model,
                fast=fast,
            )

        if not s2_res.ok:
            layers.append("s2_agentic_escalation")
            return TriadReceipt(
                ok=False,
                final_output=s2_res.text,
                parsed_json=s2_res.parsed_json,
                layers_fired=tuple(layers),
                s1_gate_decision=s1_gate_decision,
                escalated=True,
                escalation_payload={
                    "reason": "s2_embedded_failed",
                    "error": s2_res.error,
                    "fallback_used": s2_res.fallback_used,
                },
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                input_tokens=s2_res.input_tokens,
                output_tokens=s2_res.output_tokens,
                estimated_cost_usd=s2_res.estimated_cost_usd,
                cache_hit=s2_res.cache_hit,
                error=s2_res.error,
            )

        # S1 Post-Verification sniff test
        s1_verify_decision: str | None = None
        if self.verify_fn is not None:
            layers.append("s1_jev_verify")
            v_decision, v_detail = _normalize_gate_decision(self.verify_fn(processed, s2_res))
            s1_verify_decision = v_decision
            if v_decision in {"escalate", "hold", "reject"}:
                layers.append("s2_agentic_escalation")
                return TriadReceipt(
                    ok=False,
                    final_output=s2_res.text,
                    parsed_json=s2_res.parsed_json,
                    layers_fired=tuple(layers),
                    s1_gate_decision=s1_gate_decision,
                    s1_verify_decision=v_decision,
                    escalated=True,
                    escalation_payload={
                        "reason": f"s1_verify_{v_decision}",
                        "detail": v_detail,
                    },
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    input_tokens=s2_res.input_tokens,
                    output_tokens=s2_res.output_tokens,
                    estimated_cost_usd=s2_res.estimated_cost_usd,
                    cache_hit=s2_res.cache_hit,
                    error=f"s1_verify_{v_decision}",
                )

        return TriadReceipt(
            ok=True,
            final_output=s2_res.text,
            parsed_json=s2_res.parsed_json,
            layers_fired=tuple(layers),
            s1_gate_decision=s1_gate_decision,
            s1_verify_decision=s1_verify_decision,
            escalated=False,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            input_tokens=s2_res.input_tokens,
            output_tokens=s2_res.output_tokens,
            estimated_cost_usd=s2_res.estimated_cost_usd,
            cache_hit=s2_res.cache_hit,
        )
