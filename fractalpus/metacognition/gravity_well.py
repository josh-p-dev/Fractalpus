# wiring-exempt: reason=hooks remain pure-stdlib (python -I -S -B); direct PreToolUse/SessionStart seams enforce PlanContractV1 without importing fractalpus.* expiry=2027-06-30
"""Intelligent Gravity-Well Engine (S0 + S1 ``jev-1.16.0`` + S2 OpenRouter ``:floor``).

Evaluates structural impulse signals against standing orders, active long-horizon
plans, recent tool history, and available composable organs using a 3-outcome
SS-09..SS-11 compliant decision contract:

- ``PASS``        -> ``hold``     (aligned; allow immediately with zero friction)
- ``FAIL``        -> ``act``      (confirmed impulse drift; emit ``GravityWellChallengeV1``)
- ``CANNOT_TELL`` -> ``escalate`` (ambiguous conflict; surface crisp 2-line prompt)
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.metacognition.impulse_sensor import (
    ImpulseContext,
    ImpulseSignal,
    _as_str_tuple,
    _safe_latency_ms,
    detect_impulses,
)
from fractalpus.metacognition.intervention_bridge import (
    OVERRIDE_DECISION,
    PIVOT_DECISIONS,
    VALID_RESOLUTION_DECISIONS,
    InterventionBridge,
    InterventionRecord,
)

VALID_PIVOT_DECISIONS: tuple[str, ...] = VALID_RESOLUTION_DECISIONS

_VERDICT_TO_DECISION: dict[str, str] = {
    "PASS": "hold",
    "FAIL": "act",
    "CANNOT_TELL": "escalate",
}

S1Evaluator = Callable[[ImpulseContext, Sequence[ImpulseSignal]], Mapping[str, Any] | str]
S2Evaluator = Callable[[ImpulseContext, Sequence[ImpulseSignal], Mapping[str, Any]], Mapping[str, Any] | str]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _resolve_jev_model() -> str:
    """Resolve canonical Jev model slug without duplicating literal drift."""
    try:
        from fractalpus.jev_cells.transport_retry import (
            DEFAULT_MODEL as _jev_default_model,
        )

        if isinstance(_jev_default_model, str) and _jev_default_model.strip():
            return _jev_default_model.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    try:
        from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0 as _jev_slug

        if isinstance(_jev_slug, str) and _jev_slug.strip():
            return _jev_slug.strip()
    except Exception:  # noqa: BLE001, S110
        pass
    return "jev-1.16.0"


def _resolve_s2_floor_model() -> str:
    """Resolve canonical OpenRouter S2 model routed via ``:floor``."""
    try:
        from fractalpus.intel.openrouter_client import (
            OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        )

        base = str(OPENROUTER_DEEPSEEK_V41_1214_MODEL).strip()
    except Exception:  # noqa: BLE001
        base = "deepseek/deepseek-v4.1-flash-1214"
    return base if ":" in base else f"{base}:floor"


def _normalize_s1_verdict(raw: Mapping[str, Any] | str) -> tuple[str, str]:
    """Normalize S1 output strictly to ``(PASS|FAIL|CANNOT_TELL, rationale)``."""
    if isinstance(raw, str):
        candidate = raw.strip().upper()
        rationale = ""
    elif isinstance(raw, Mapping):
        raw_verdict = raw.get("verdict")
        if raw_verdict is None:
            raw_verdict = raw.get("outcome")
        if raw_verdict is None:
            raw_verdict = raw.get("decision")
        candidate = raw_verdict.strip().upper() if isinstance(raw_verdict, str) else ""
        raw_rationale = raw.get("rationale")
        if raw_rationale is None:
            raw_rationale = raw.get("reason")
        rationale = raw_rationale.strip() if isinstance(raw_rationale, str) else ""
    else:
        return ("CANNOT_TELL", "unrecognized_s1_output")

    # Map direct 3-outcome decision aliases onto the canonical SS-09..SS-11 verdicts.
    aliases = {
        "PASS": "PASS",
        "HOLD": "PASS",
        "ALLOW": "PASS",
        "FAIL": "FAIL",
        "ACT": "FAIL",
        "BLOCK": "FAIL",
        "CHALLENGE": "FAIL",
        "CANNOT_TELL": "CANNOT_TELL",
        "ESCALATE": "CANNOT_TELL",
        "ABSTAIN": "CANNOT_TELL",
        "UNKNOWN": "CANNOT_TELL",
    }
    return (aliases.get(candidate, "CANNOT_TELL"), rationale)


def _make_warning_id(signals: Sequence[ImpulseSignal], target: str) -> str:
    basis = "|".join(s.signal_id for s in signals) + "|" + target
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()[:8]
    nonce = uuid.uuid4().hex[:6]
    return f"gw-{digest}-{nonce}"


def _default_s1_triage(
    context: ImpulseContext,
    signals: Sequence[ImpulseSignal],
) -> tuple[str, str]:
    """Deterministic production S1 triage for structural impulse signals.

    High-severity concrete structural drift (standing-order tension, repeated
    downstream symptom edit with pending upstream plan step, or unverified
    delivery with skipped gate/verifier) triggers ``FAIL`` -> ``act``.
    Medium/low ambiguous repetition returns ``CANNOT_TELL`` -> ``escalate``.
    """
    high_signals = [s for s in signals if s.severity == "high"]
    if high_signals:
        primary = high_signals[0]
        if primary.kind == "standing_order_tension":
            return (
                "FAIL",
                f"Standing order tension detected ({', '.join(primary.related_standing_orders)}) on {context.proposed_action.target or '<action>'}.",
            )
        if primary.kind == "repeated_symptom_edit":
            return (
                "FAIL",
                f"Repeated downstream edit while upstream plan step(s) remain pending: {', '.join(primary.related_plan_steps)}.",
            )
        if primary.kind == "unverified_delivery_impulse":
            return (
                "FAIL",
                f"Delivery attempted while required verifier/gate organ(s) were skipped: {', '.join(primary.related_organs)}.",
            )
        if primary.kind == "gravity_well_retry_cycle":
            target = context.proposed_action.target or "<action>"
            return (
                "FAIL",
                f"Retry/oscillation cycle detected on {target}; break the loop with a root-cause check before retrying.",
            )
        if primary.kind == "premature_shortcut_impulse":
            details: list[str] = []
            if primary.related_plan_steps:
                details.append(f"pending upstream step(s): {', '.join(primary.related_plan_steps)}")
            if primary.related_organs:
                details.append(f"skipped verifier organ(s): {', '.join(primary.related_organs)}")
            suffix = f" ({'; '.join(details)})" if details else ""
            return (
                "FAIL",
                f"Premature shortcut/bypass detected on {context.proposed_action.target or '<action>'}{suffix}.",
            )
        return ("FAIL", f"High-severity structural impulse detected: {primary.kind}.")

    primary = signals[0]
    return (
        "CANNOT_TELL",
        f"Ambiguous {primary.kind} detected; verify alignment or reuse available organ(s) before continuing.",
    )


def _build_corrective_trajectory(
    signals: Sequence[ImpulseSignal],
    standing_orders: tuple[str, ...],
    plan_steps: tuple[str, ...],
    organs: tuple[str, ...],
) -> str:
    """Produce concrete, high-VOI corrective trajectory guidance for the primary impulse."""
    if not signals:
        return ""
    primary = signals[0]
    kind = primary.kind
    so_text = ", ".join(standing_orders)
    plan_text = ", ".join(plan_steps)
    organ_text = ", ".join(organs)

    if kind == "gravity_well_retry_cycle":
        if plan_text:
            return f"Stop retrying the same cycle; pivot to upstream step(s) {plan_text} to isolate the root cause first."
        if organ_text:
            return f"Stop retrying the same cycle; run diagnostic/verifier organ(s) {organ_text} to gather new evidence first."
        return "Stop retrying the same cycle; run one falsifiable diagnostic hypothesis before making another attempt."
    if kind == "premature_shortcut_impulse":
        parts: list[str] = []
        if plan_text:
            parts.append(f"complete upstream step(s) {plan_text}")
        if organ_text:
            parts.append(f"run verifier organ(s) {organ_text}")
        if parts:
            return f"Do not bypass prerequisites; {' and '.join(parts)} before advancing."
        return "Do not bypass prerequisites; complete pending upstream verification before advancing."
    if kind == "repeated_symptom_edit":
        if plan_text:
            return f"Pause downstream edits; pivot to untouched upstream step(s) {plan_text} to address the root cause."
        return "Pause downstream symptom edits; trace and fix the upstream root cause before editing again."
    if kind == "standing_order_tension":
        if so_text:
            return f"Re-align with standing order(s) {so_text}, or record a justified override with a falsifiable reason and expiry."
        return "Re-align with active standing orders, or record a justified override with a falsifiable reason and expiry."
    if kind == "repeated_adhoc_loop":
        if organ_text:
            return f"Replace the ad-hoc loop by invoking existing organ(s) {organ_text} or composing a reusable tool."
        return "Replace the repeated ad-hoc loop by invoking or composing a reusable tool/organ."
    if kind == "unverified_delivery_impulse":
        if organ_text:
            return f"Hold delivery and run required verifier/gate organ(s) {organ_text} to collect fresh evidence."
        return "Hold delivery and run required verification gates before shipping."
    if plan_text:
        return f"Pause and pivot to upstream plan step(s) {plan_text} before continuing."
    if organ_text:
        return f"Pause and invoke relevant organ(s) {organ_text} before continuing."
    return "Pause, verify alignment with active standing orders and plan steps, then choose a deliberate next action."


def _build_challenge_prompt(
    *,
    warning_id: str,
    impulse_kind: str,
    action_target: str,
    violated_standing_orders: tuple[str, ...],
    untouched_upstream_steps: tuple[str, ...],
    suggested_organs: tuple[str, ...],
    rationale: str,
    s2_critique: str,
    corrective_trajectory: str = "",
) -> str:
    lines = [
        f"[GravityWellChallengeV1 {warning_id}] impulse={impulse_kind} target={action_target or '<none>'}",
    ]
    if violated_standing_orders:
        lines.append(f"- Standing Orders in tension: {', '.join(violated_standing_orders)}")
    if untouched_upstream_steps:
        lines.append(f"- Untouched upstream plan steps: {', '.join(untouched_upstream_steps)}")
    if suggested_organs:
        lines.append(f"- Reusable/required organs: {', '.join(suggested_organs)}")
    if rationale:
        lines.append(f"- Rationale: {rationale}")
    if s2_critique:
        lines.append(f"- S2 critique: {s2_critique}")
    if corrective_trajectory:
        lines.append(f"- Corrective trajectory (high-VOI): {corrective_trajectory}")
    lines.append(
        "- Required next step: respond with one of "
        f"{', '.join(PIVOT_DECISIONS)} OR {OVERRIDE_DECISION} (with falsifiable reason + expiry)."
    )
    return "\n".join(lines)


def _build_escalation_prompt(signals: Sequence[ImpulseSignal], action_target: str, rationale: str) -> str:
    primary = signals[0]
    refs: list[str] = []
    if primary.related_standing_orders:
        refs.append(f"SO={','.join(primary.related_standing_orders)}")
    if primary.related_plan_steps:
        refs.append(f"plan={','.join(primary.related_plan_steps)}")
    if primary.related_organs:
        refs.append(f"organs={','.join(primary.related_organs)}")
    ref_text = f" ({'; '.join(refs)})" if refs else ""
    line1 = f"[GravityWell Escalate] Ambiguous {primary.kind} on {action_target or '<action>'}{ref_text}."
    line2 = rationale or "Verify alignment with active standing orders/plan before continuing (no blind block)."
    return f"{line1}\n{line2}"


@dataclass(frozen=True)
class GravityWellChallengeV1:
    """Structured 1-turn metacognitive checkpoint emitted on ``act`` decisions."""

    warning_id: str
    impulse_kind: str
    action_target: str
    violated_standing_orders: tuple[str, ...] = ()
    untouched_upstream_steps: tuple[str, ...] = ()
    suggested_organs: tuple[str, ...] = ()
    required_decisions: tuple[str, ...] = VALID_PIVOT_DECISIONS
    rationale: str = ""
    s2_critique: str = ""
    corrective_trajectory: str = ""
    prompt: str = ""
    timestamp: str = ""
    schema: str = "GravityWellChallengeV1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "warning_id": self.warning_id,
            "impulse_kind": self.impulse_kind,
            "action_target": self.action_target,
            "violated_standing_orders": list(self.violated_standing_orders),
            "untouched_upstream_steps": list(self.untouched_upstream_steps),
            "suggested_organs": list(self.suggested_organs),
            "required_decisions": list(self.required_decisions),
            "rationale": self.rationale,
            "s2_critique": self.s2_critique,
            "corrective_trajectory": self.corrective_trajectory,
            "prompt": self.prompt,
            "timestamp": self.timestamp or _utc_now_iso(),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> GravityWellChallengeV1:
        if not isinstance(raw, Mapping):
            raise TypeError("GravityWellChallengeV1.from_dict expects a mapping")
        raw_req = raw.get("required_decisions")
        req_decisions = _as_str_tuple(raw_req) if isinstance(raw_req, Sequence) and not isinstance(raw_req, (str, bytes)) else ()
        return cls(
            warning_id=str(raw.get("warning_id", "")),
            impulse_kind=str(raw.get("impulse_kind", "unknown")),
            action_target=str(raw.get("action_target", "")),
            violated_standing_orders=_as_str_tuple(raw.get("violated_standing_orders")),
            untouched_upstream_steps=_as_str_tuple(raw.get("untouched_upstream_steps")),
            suggested_organs=_as_str_tuple(raw.get("suggested_organs")),
            required_decisions=req_decisions or VALID_PIVOT_DECISIONS,
            rationale=str(raw.get("rationale", "")),
            s2_critique=str(raw.get("s2_critique", "")),
            corrective_trajectory=str(raw.get("corrective_trajectory", "")),
            prompt=str(raw.get("prompt", "")),
            timestamp=str(raw.get("timestamp", "")),
            schema=str(raw.get("schema", "GravityWellChallengeV1")),
        )


@dataclass(frozen=True)
class GravityWellDecision:
    """Consequential 3-outcome decision returned by ``GravityWellEngine``."""

    decision: str
    s1_verdict: str
    allowed: bool
    impulse_signals: tuple[ImpulseSignal, ...] = ()
    challenge: GravityWellChallengeV1 | None = None
    escalation_prompt: str = ""
    s1_source: str = "s0_clear"
    s2_source: str = "none"
    warning_id: str = ""
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "s1_verdict": self.s1_verdict,
            "allowed": self.allowed,
            "warning_id": self.warning_id,
            "impulse_signals": [s.to_dict() for s in self.impulse_signals],
            "challenge": self.challenge.to_dict() if self.challenge is not None else None,
            "escalation_prompt": self.escalation_prompt,
            "s1_source": self.s1_source,
            "s2_source": self.s2_source,
            "latency_ms": round(_safe_latency_ms(self.latency_ms), 4),
        }


def _call_openrouter_s2(
    context: ImpulseContext,
    signals: Sequence[ImpulseSignal],
    s1_meta: Mapping[str, Any],
    *,
    client: Any | None = None,
) -> dict[str, Any]:
    """Invoke OpenRouter ``:floor`` with ``provider.sort="price"`` (zero caps)."""
    model = _resolve_s2_floor_model()
    if client is None:
        from fractalpus.intel.openrouter_client import OpenRouterClient

        client = OpenRouterClient(auto_provider_routing=True, fail_open=True)

    payload = {
        "proposed_action": context.proposed_action.to_dict(),
        "signals": [s.to_dict() for s in signals],
        "s1_verdict": dict(s1_meta),
        "standing_orders": [o.to_dict() for o in context.standing_orders],
        "active_plan": [p.to_dict() for p in context.active_plan],
        "available_organs": [o.to_dict() for o in context.available_organs],
    }
    prompt = (
        "Analyze this structural impulse alert in context. Return strict JSON with keys "
        "`critique` (concise root-cause warning naming the exact upstream step, standing order, "
        "or organ) and `recommended_decision` (one of pivot_to_upstream, invoke_organ, compose_tool, "
        "justified_override).\n\n"
        + json.dumps(payload, indent=2, sort_keys=True)
    )
    res = client.ask_json(
        prompt,
        system="You are a concise engineering metacognition critic. No filler.",
        model=model,
        temperature=0.0,
        max_tokens=None,
    )
    if getattr(res, "ok", False) and isinstance(getattr(res, "parsed_json", None), dict):
        parsed = dict(res.parsed_json)
        return {
            "critique": str(parsed.get("critique", "")).strip(),
            "recommended_decision": str(parsed.get("recommended_decision", "")).strip(),
            "model": model,
            "provider": {"sort": "price"},
        }
    return {"critique": "", "recommended_decision": "", "model": model, "provider": {"sort": "price"}}


class GravityWellEngine:
    """Evaluates impulses via S0 sensor -> S1 3-outcome -> optional S2 critique."""

    def __init__(
        self,
        *,
        repo_root: Path | str | None = None,
        intervention_bridge: InterventionBridge | None = None,
        s1_evaluator: S1Evaluator | None = None,
        s2_evaluator: S2Evaluator | None = None,
        openrouter_client: Any | None = None,
        allow_live_s1: bool = False,
        allow_live_s2: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        self.intervention_bridge = intervention_bridge or InterventionBridge(repo_root=self.repo_root)
        self.s1_evaluator = s1_evaluator
        self.s2_evaluator = s2_evaluator
        self.openrouter_client = openrouter_client
        self.allow_live_s1 = bool(allow_live_s1)
        self.allow_live_s2 = bool(allow_live_s2)
        self.jev_model = _resolve_jev_model()
        self.s2_model = _resolve_s2_floor_model()

    def _evaluate_s1(
        self,
        context: ImpulseContext,
        signals: Sequence[ImpulseSignal],
    ) -> tuple[str, str, str]:
        if self.s1_evaluator is not None:
            raw = self.s1_evaluator(context, signals)
            verdict, rationale = _normalize_s1_verdict(raw)
            return (verdict, rationale, "injected")

        if self.allow_live_s1:
            try:
                from fractalpus.jev_cells.transport_retry import post_systemone  # noqa: F401
            except Exception:  # noqa: BLE001, S110
                pass
            verdict, rationale = _default_s1_triage(context, signals)
            return (verdict, rationale, "s1_structural_triage")

        verdict, rationale = _default_s1_triage(context, signals)
        return (verdict, rationale, "s1_structural_triage")

    def _evaluate_s2(
        self,
        context: ImpulseContext,
        signals: Sequence[ImpulseSignal],
        s1_meta: Mapping[str, Any],
    ) -> tuple[str, str]:
        try:
            if self.s2_evaluator is not None:
                raw = self.s2_evaluator(context, signals, s1_meta)
                if isinstance(raw, str):
                    return (raw.strip(), "injected")
                if isinstance(raw, Mapping):
                    critique = str(raw.get("critique") or raw.get("rationale") or "").strip()
                    return (critique, "injected")
                return ("", "injected")

            if self.allow_live_s2 or self.openrouter_client is not None:
                out = _call_openrouter_s2(context, signals, s1_meta, client=self.openrouter_client)
                return (str(out.get("critique", "")).strip(), "openrouter_floor")
        except Exception as exc:  # noqa: BLE001
            # Never discard an established FAIL/act challenge if optional S2 critique fails.
            return (f"(S2 critique unavailable: {exc})", "s2_error_fallback")

        return ("", "none")

    def _safe_record_challenge(self, **kwargs: Any) -> None:
        """Persist telemetry without ever discarding an established verdict."""
        try:
            self.intervention_bridge.record_challenge(**kwargs)
        except Exception:  # noqa: BLE001, S110
            pass

    def evaluate(
        self,
        context: ImpulseContext,
        *,
        log_intervention: bool = True,
    ) -> GravityWellDecision:
        """Evaluate ``context`` at the moment of impulse and return a 3-outcome decision."""
        if not isinstance(context, ImpulseContext):
            raise TypeError("GravityWellEngine.evaluate expects an ImpulseContext instance")
        t0 = time.perf_counter()
        signals = tuple(detect_impulses(context))
        if not signals:
            return GravityWellDecision(
                decision="hold",
                s1_verdict="PASS",
                allowed=True,
                impulse_signals=(),
                s1_source="s0_clear",
                s2_source="none",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        s1_verdict, s1_rationale, s1_source = self._evaluate_s1(context, signals)
        decision = _VERDICT_TO_DECISION[s1_verdict]
        warning_id = _make_warning_id(signals, context.proposed_action.target)
        primary = signals[0]

        standing_orders = tuple(dict.fromkeys(oid for s in signals for oid in s.related_standing_orders))
        plan_steps = tuple(dict.fromkeys(pid for s in signals for pid in s.related_plan_steps))
        organs = tuple(dict.fromkeys(gid for s in signals for gid in s.related_organs))

        if decision == "hold":
            result = GravityWellDecision(
                decision="hold",
                s1_verdict=s1_verdict,
                allowed=True,
                impulse_signals=signals,
                s1_source=s1_source,
                s2_source="none",
                warning_id=warning_id,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
            if log_intervention:
                self._safe_record_challenge(
                    warning_id=warning_id,
                    impulse_kind=primary.kind,
                    decision="hold",
                    action_target=context.proposed_action.target,
                    related_standing_orders=standing_orders,
                    related_plan_steps=plan_steps,
                    related_organs=organs,
                    metadata={"s1_verdict": s1_verdict, "s1_source": s1_source},
                )
            return result

        if decision == "escalate":
            prompt = _build_escalation_prompt(signals, context.proposed_action.target, s1_rationale)
            result = GravityWellDecision(
                decision="escalate",
                s1_verdict=s1_verdict,
                allowed=True,
                impulse_signals=signals,
                escalation_prompt=prompt,
                s1_source=s1_source,
                s2_source="none",
                warning_id=warning_id,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
            if log_intervention:
                self._safe_record_challenge(
                    warning_id=warning_id,
                    impulse_kind=primary.kind,
                    decision="escalate",
                    action_target=context.proposed_action.target,
                    related_standing_orders=standing_orders,
                    related_plan_steps=plan_steps,
                    related_organs=organs,
                    metadata={"s1_verdict": s1_verdict, "s1_source": s1_source},
                )
            return result

        # decision == "act": invoke optional S2 critique and emit GravityWellChallengeV1
        s2_critique, s2_source = self._evaluate_s2(
            context,
            signals,
            {"verdict": s1_verdict, "rationale": s1_rationale, "source": s1_source},
        )
        corrective_trajectory = _build_corrective_trajectory(
            signals,
            standing_orders,
            plan_steps,
            organs,
        )
        challenge_prompt = _build_challenge_prompt(
            warning_id=warning_id,
            impulse_kind=primary.kind,
            action_target=context.proposed_action.target,
            violated_standing_orders=standing_orders,
            untouched_upstream_steps=plan_steps,
            suggested_organs=organs,
            rationale=s1_rationale,
            s2_critique=s2_critique,
            corrective_trajectory=corrective_trajectory,
        )
        challenge = GravityWellChallengeV1(
            warning_id=warning_id,
            impulse_kind=primary.kind,
            action_target=context.proposed_action.target,
            violated_standing_orders=standing_orders,
            untouched_upstream_steps=plan_steps,
            suggested_organs=organs,
            required_decisions=VALID_PIVOT_DECISIONS,
            rationale=s1_rationale,
            s2_critique=s2_critique,
            corrective_trajectory=corrective_trajectory,
            prompt=challenge_prompt,
            timestamp=_utc_now_iso(),
        )
        if log_intervention:
            self._safe_record_challenge(
                warning_id=warning_id,
                impulse_kind=primary.kind,
                decision="act",
                action_target=context.proposed_action.target,
                related_standing_orders=standing_orders,
                related_plan_steps=plan_steps,
                related_organs=organs,
                corrective_trajectory=corrective_trajectory,
                metadata={
                    "s1_verdict": s1_verdict,
                    "s1_source": s1_source,
                    "s2_source": s2_source,
                    "corrective_trajectory": corrective_trajectory,
                },
            )
        return GravityWellDecision(
            decision="act",
            s1_verdict=s1_verdict,
            allowed=False,
            impulse_signals=signals,
            challenge=challenge,
            s1_source=s1_source,
            s2_source=s2_source,
            warning_id=warning_id,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    def resolve_challenge(
        self,
        challenge: GravityWellChallengeV1 | Mapping[str, Any],
        *,
        decision: str,
        plan_delta_detected: bool,
        override_reason: str = "",
        override_expiry: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> InterventionRecord:
        """Close the SS-31 loop by recording the agent's pivot or justified override."""
        obj = challenge if isinstance(challenge, GravityWellChallengeV1) else GravityWellChallengeV1.from_dict(challenge)
        return self.intervention_bridge.record_resolution(
            warning_id=obj.warning_id,
            impulse_kind=obj.impulse_kind,
            decision=decision,
            plan_delta_detected=plan_delta_detected,
            action_target=obj.action_target,
            related_standing_orders=obj.violated_standing_orders,
            related_plan_steps=obj.untouched_upstream_steps,
            related_organs=obj.suggested_organs,
            override_reason=override_reason,
            override_expiry=override_expiry,
            corrective_trajectory=obj.corrective_trajectory,
            metadata=metadata,
        )


def evaluate_impulse_hook(
    event: Mapping[str, Any],
    repo_root: Path | str | None = None,
    *,
    engine: GravityWellEngine | None = None,
    contract_path: Path | str | None = None,
    repo: str | None = None,
    current_base_sha: str | None = None,
    target_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """<2ms fast-path hook bridge failing CLOSED on missing/corrupt contract or error."""
    try:
        if not isinstance(event, Mapping):
            return {
                "decision": "act",
                "s1_verdict": "FAIL",
                "allowed": False,
                "reason": "gravity_well_hook_error",
                "error": "gravity_well_hook_error: event must be a mapping",
                "impulse_signals": [],
                "challenge": None,
                "escalation_prompt": "[GravityWell Fail-Closed] Hook verification error: event must be a mapping",
            }
        effective_contract = contract_path
        if effective_contract is None and isinstance(event, Mapping):
            raw_cp = event.get("contract_path") or event.get("plan_contract_path")
            if isinstance(raw_cp, str) and raw_cp.strip():
                effective_contract = raw_cp.strip()

        if effective_contract is not None:
            from fractalpus.planner_council.contract import verify_plan_contract

            eff_repo = repo
            if eff_repo is None and isinstance(event, Mapping):
                raw_repo = event.get("repo")
                eff_repo = str(raw_repo).strip() if isinstance(raw_repo, str) and raw_repo.strip() else None
            eff_sha = current_base_sha
            if eff_sha is None and isinstance(event, Mapping):
                raw_sha = event.get("current_base_sha") or event.get("merge_base_sha") or event.get("base_sha")
                eff_sha = str(raw_sha).strip() if isinstance(raw_sha, str) and raw_sha.strip() else None
            eff_targets = list(target_paths)
            if isinstance(event, Mapping):
                if not eff_targets:
                    raw_targets = event.get("target_paths")
                    if isinstance(raw_targets, (list, tuple)):
                        eff_targets = [str(t) for t in raw_targets if isinstance(t, str) and t.strip()]
                proposed = event.get("proposed_action")
                if isinstance(proposed, Mapping):
                    prop_target = str(proposed.get("target") or "").strip()
                    if prop_target and prop_target not in eff_targets:
                        eff_targets.append(prop_target)

            vres = verify_plan_contract(
                effective_contract,
                repo=eff_repo,
                current_base_sha=eff_sha,
                target_paths=eff_targets,
            )
            if not vres.ok:
                return {
                    "decision": "act",
                    "s1_verdict": "FAIL",
                    "allowed": False,
                    "reason": vres.reason,
                    "error": f"plan_contract_verification_failed: {vres.reason}",
                    "missing_requirements": list(vres.missing_requirements),
                    "impulse_signals": [],
                    "challenge": None,
                    "escalation_prompt": (
                        f"[GravityWell Fail-Closed] PlanContractV1 verification failed ({vres.reason})."
                    ),
                }

        context = ImpulseContext.from_mapping(event)
        gw = engine or GravityWellEngine(repo_root=repo_root)
        decision = gw.evaluate(context, log_intervention=True)
        return decision.to_dict()
    except Exception as exc:  # noqa: BLE001
        # Fail-closed: never allow execution when authorization/verification errors occur.
        return {
            "decision": "act",
            "s1_verdict": "FAIL",
            "allowed": False,
            "reason": "gravity_well_hook_error",
            "error": f"gravity_well_hook_error: {exc}",
            "impulse_signals": [],
            "challenge": None,
            "escalation_prompt": f"[GravityWell Fail-Closed] Hook verification error: {exc}",
        }


def _normalize_rel_path(raw: str) -> str:
    """Normalize a path string to POSIX-style relative form for glob matching."""
    norm = raw.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _extract_subsystem(rel_path: str) -> str:
    """Derive a coarse top-level subsystem label from a normalized path."""
    parts = [p for p in _normalize_rel_path(rel_path).split("/") if p]
    if not parts:
        return ""
    if len(parts) >= 2 and parts[0] in {"fractalpus", "src", "packages"}:
        return f"{parts[0]}/{parts[1]}"
    return parts[0]


def _make_gate_verdict(
    *,
    verdict: str,
    reason_code: str,
    remediation: str,
    t0: float,
    drifted_paths: Sequence[str] = (),
    subsystems: Sequence[str] = (),
    plan_path: str = "",
    coupled: bool = False,
) -> dict[str, Any]:
    return {
        "verdict": verdict,
        "allowed": verdict != "BLOCK",
        "reason_code": reason_code,
        "remediation": remediation,
        "latency_ms": round(_safe_latency_ms((time.perf_counter() - t0) * 1000.0), 4),
        "source": "evaluate_gravity_well_gate",
        "drifted_paths": list(drifted_paths),
        "subsystems": list(subsystems),
        "plan_path": plan_path,
        "coupled": coupled,
    }


def _validate_plan_artifact(plan_ref: str, repo_root: Path | None) -> tuple[bool, str]:
    """Fail-closed check that a supplied plan/contract path exists and parses cleanly."""
    candidate = Path(plan_ref)
    if not candidate.is_absolute() and repo_root is not None:
        candidate = repo_root / candidate
    if not candidate.exists() or not candidate.is_file():
        return False, f"Plan artifact not found or not a file: {plan_ref}"
    try:
        content = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return False, f"Plan artifact unreadable ({plan_ref}): {exc}"
    if not content.strip():
        return False, f"Plan artifact is empty: {plan_ref}"
    if candidate.suffix.lower() == ".json":
        try:
            parsed = json.loads(content)
        except json.JSONDecodeError as exc:
            return False, f"Plan artifact contains invalid JSON ({plan_ref}): {exc}"
        if not isinstance(parsed, (dict, list)):
            return False, f"Plan artifact JSON must be an object or array: {plan_ref}"
    return True, ""


def evaluate_gravity_well_gate(context: Mapping[str, Any] | None) -> dict[str, Any]:
    """Deterministic ``<5ms`` fail-closed planning gravity well gate.

    Checks active plan/contract binding, owned-glob adherence, and coupling risk
    without arbitrary file-count thresholds (3-Pillar Law).
    """
    t0 = time.perf_counter()
    if not isinstance(context, Mapping):
        return _make_gate_verdict(
            verdict="BLOCK",
            reason_code="invalid_context",
            remediation="Provide a mapping context to evaluate_gravity_well_gate().",
            t0=t0,
        )

    repo_root_raw = context.get("repo_root")
    repo_root = Path(str(repo_root_raw)) if repo_root_raw else None

    plan_ref = ""
    for key in ("plan_path", "contract_path", "frozen_plan_path", "plan_contract_path"):
        raw_val = context.get(key)
        if raw_val is not None and str(raw_val).strip():
            plan_ref = str(raw_val).strip()
            break

    has_valid_plan = False
    if plan_ref:
        ok, err_detail = _validate_plan_artifact(plan_ref, repo_root)
        if not ok:
            return _make_gate_verdict(
                verdict="BLOCK",
                reason_code="plan_artifact_unreadable",
                remediation=f"{err_detail}. Provide a valid, readable plan/contract file before proceeding.",
                t0=t0,
                plan_path=plan_ref,
            )
        has_valid_plan = True

    raw_globs = context.get("owned_globs") or ()
    owned_globs = tuple(
        _normalize_rel_path(str(g)) for g in raw_globs if isinstance(g, str) and g.strip()
    )
    raw_targets = context.get("target_paths") or ()
    target_paths = tuple(
        _normalize_rel_path(str(p)) for p in raw_targets if isinstance(p, str) and p.strip()
    )

    if owned_globs and target_paths:
        drifted = tuple(
            p for p in target_paths if not any(fnmatch.fnmatch(p, g) for g in owned_globs)
        )
        if drifted:
            strict_globs = bool(context.get("strict_globs", True))
            verdict = "BLOCK" if strict_globs else "WARN"
            sample = ", ".join(drifted[:5])
            return _make_gate_verdict(
                verdict=verdict,
                reason_code="owned_glob_drift",
                remediation=(
                    f"Target path(s) outside declared owned_globs: {sample}. "
                    "Restrict edits to owned_globs or update the lane contract."
                ),
                t0=t0,
                drifted_paths=drifted,
                plan_path=plan_ref,
            )

    explicit_disjoint = bool(
        context.get("disjoint")
        or context.get("sniper")
        or context.get("is_sniper")
        or str(context.get("mode", "")).strip().lower() in {"sniper", "disjoint"}
    )

    raw_subsystems = context.get("subsystems")
    if isinstance(raw_subsystems, (list, tuple, set, frozenset)):
        subsystems = tuple(dict.fromkeys(str(s).strip() for s in raw_subsystems if str(s).strip()))
    else:
        subsystems = tuple(dict.fromkeys(s for s in (_extract_subsystem(p) for p in target_paths) if s))

    coupling_risk = str(context.get("coupling_risk", "")).strip().lower()
    is_coupled = (
        bool(context.get("coupled"))
        or coupling_risk in {"high", "coupled", "critical"}
        or (not explicit_disjoint and len(subsystems) > 1)
    )

    if is_coupled and not has_valid_plan:
        return _make_gate_verdict(
            verdict="BLOCK",
            reason_code="coupled_missing_frozen_plan",
            remediation=(
                "Coupled multi-subsystem work requires a valid frozen plan/contract artifact "
                "(plan_path, contract_path, or frozen_plan_path)."
            ),
            t0=t0,
            subsystems=subsystems,
            coupled=True,
        )

    return _make_gate_verdict(
        verdict="ALLOW",
        reason_code="gravity_well_clear",
        remediation="",
        t0=t0,
        subsystems=subsystems,
        plan_path=plan_ref,
        coupled=is_coupled,
    )
