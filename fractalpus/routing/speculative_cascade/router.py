"""Declarative 4-System Speculative Execution Cascade router.

Routes tasks through progressively stronger and costlier substrates:
  1. ``blood_s0``     - $0 deterministic fast-path (<5ms target budget metadata)
  2. ``jev_s1``       - Hosted ``jev-1.16.0`` S1 (<180ms target budget metadata)
  3. ``deepseek_s2a`` - OpenRouter ``:floor`` (``provider_sort="price"``) with
                        SHA-256 disk caching
  4. ``gemini_s2b``   - Full Gemini agentic escalation (fail-closed downgrade
                        refusal for high-risk / architectural tasks)

Architectural invariants:
- Zero invented caps: ``daily_budget_usd`` is always ``None``; no artificial
  worker, token, RPM, or USD ceilings.
- Zero file-count cutoffs: escalation is driven by task semantics, risk tier,
  and cross-subsystem coupling.
- Hosted-Jev honesty: every ``jev_s1`` call records ``hosted_api=True``,
  ``HOSTED_JEV_ENDPOINT``, ``HOSTED_JEV_MODEL_ID``, and non-zero USD cost via
  ``estimate_hosted_jev_cost_usd``.
"""

# wiring-exempt: reason=Disjoint P43-3 cell invoked via speculative_cascade_cmd; live runtime seam wiring owned by post-merge integration expiry=2027-06-30

from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.routing._model_slugs import (
    MODEL_SLUG_GEMINI_4_NEON_HIGH,
    MODEL_SLUG_JEV_1_16_0,
)
from fractalpus.routing.s2_floor_arbitrage import (
    AdaptiveEscalationCalibrator,
    CalibrationOutcomeReceipt,
    EscalationCalibrationDecision,
)
from fractalpus.routing.subscription_arbitrage import (
    OPENROUTER_FLOOR_INPUT_USD_PER_1M,
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_FLOOR_OUTPUT_USD_PER_1M,
    OPENROUTER_PROVIDER_SORT,
)
from fractalpus.routing.thompson_bandit import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

from .pareto_meter import ParetoMeter
from .receipts import (
    ALL_SUBSTRATES,
    SUBSTRATE_BLOOD_S0,
    SUBSTRATE_DEEPSEEK_S2A,
    SUBSTRATE_GEMINI_S2B,
    SUBSTRATE_JEV_S1,
    SUBSTRATE_RANK,
    CascadeRequest,
    CascadeResult,
    DowngradeRefusalRecord,
    ParetoMeterEntry,
    SubstrateHopReceipt,
    utc_now_iso,
)

DEFAULT_S2A_CACHE_DIR: Path = Path(".ops") / "cache" / "speculative_cascade_s2a"
OPENROUTER_CHAT_ENDPOINT: str = "https://openrouter.ai/api/v1/chat/completions"
S0_TARGET_LATENCY_MS: float = 5.0
S1_TARGET_LATENCY_MS: float = 180.0

_HIGH_RISK_TIERS: frozenset[str] = frozenset({"high", "critical"})


def compute_s2a_cache_key(
    request: CascadeRequest,
    *,
    model_id: str = OPENROUTER_FLOOR_MODEL_ID,
    provider_sort: str = OPENROUTER_PROVIDER_SORT,
) -> str:
    """Compute a canonical SHA-256 hex digest for DeepSeek S2a disk caching.

    ``task_id`` is intentionally excluded so identical prompts and semantic
    signals hit the cache across distinct task IDs.
    """
    payload = {
        "prompt": request.prompt,
        "risk_tier": request.risk_tier,
        "model_id": model_id,
        "provider_sort": provider_sort,
        "semantic_ambiguity": round(float(request.semantic_ambiguity), 6),
        "cross_subsystem_coupling": round(float(request.cross_subsystem_coupling), 6),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def estimate_openrouter_floor_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """Estimate OpenRouter ``:floor`` USD cost from live pricing constants."""
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    cost = (
        (in_tok * OPENROUTER_FLOOR_INPUT_USD_PER_1M) / 1_000_000.0
        + (out_tok * OPENROUTER_FLOOR_OUTPUT_USD_PER_1M) / 1_000_000.0
    )
    return round(cost, 10)


def _estimate_jev_s1_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """Compute strictly positive hosted ``jev-1.16.0`` USD cost."""
    in_tok = max(1, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    est = estimate_hosted_jev_cost_usd(input_tokens=in_tok, output_tokens=out_tok)
    if est is None or est <= 0.0:
        est = round(
            (in_tok * TYPESAFE_STD_2027_INPUT_USD_PER_1M) / 1_000_000.0
            + (out_tok * TYPESAFE_STD_2027_OUTPUT_USD_PER_1M) / 1_000_000.0,
            10,
        )
    return float(est)


def _elapsed_ms(start_perf: float) -> float:
    return round((time.perf_counter() - start_perf) * 1000.0, 4)


def _substrate_endpoint_and_model(substrate_id: str) -> tuple[bool, str | None, str | None, str | None]:
    if substrate_id == SUBSTRATE_BLOOD_S0:
        return (False, None, SUBSTRATE_BLOOD_S0, None)
    if substrate_id == SUBSTRATE_JEV_S1:
        return (True, HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID, None)
    if substrate_id == SUBSTRATE_DEEPSEEK_S2A:
        return (True, OPENROUTER_CHAT_ENDPOINT, OPENROUTER_FLOOR_MODEL_ID, OPENROUTER_PROVIDER_SORT)
    if substrate_id == SUBSTRATE_GEMINI_S2B:
        return (True, None, MODEL_SLUG_GEMINI_4_NEON_HIGH, None)
    return (False, None, substrate_id, None)


class SpeculativeCascadeRouter:
    """4-System Speculative Execution Cascade router with Pareto metering."""

    def __init__(
        self,
        *,
        meter: ParetoMeter | None = None,
        meter_path: str | Path | None = None,
        cache_dir: str | Path | None = None,
        auto_record: bool = True,
        calibrator: AdaptiveEscalationCalibrator | None = None,
        s0_handler: Callable[[CascadeRequest], dict[str, Any]] | None = None,
        s1_handler: Callable[[CascadeRequest], dict[str, Any]] | None = None,
        s2a_handler: Callable[[CascadeRequest], dict[str, Any]] | None = None,
        s2b_handler: Callable[[CascadeRequest], dict[str, Any]] | None = None,
    ) -> None:
        self.meter = meter if meter is not None else ParetoMeter(meter_path=meter_path)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else DEFAULT_S2A_CACHE_DIR
        self.auto_record = bool(auto_record)
        self.calibrator = calibrator if calibrator is not None else AdaptiveEscalationCalibrator()
        self._s0_handler = s0_handler
        self._s1_handler = s1_handler
        self._s2a_handler = s2a_handler
        self._s2b_handler = s2b_handler

    def record_s1_outcome(
        self,
        *,
        predicted_confidence: float,
        actual_correct: bool,
        action_taken: str = "act",
        input_tokens: int = 512,
        output_tokens: int = 128,
        s1_cost_usd: float | None = None,
        s2_cost_usd: float = 0.0,
        workload: str = "speculative_cascade",
    ) -> dict[str, Any]:
        """Record a live S1 calibration outcome receipt and return updated snapshot."""
        resolved_s1_cost = (
            float(s1_cost_usd)
            if s1_cost_usd is not None
            else _estimate_jev_s1_cost_usd(input_tokens, output_tokens)
        )
        receipt = CalibrationOutcomeReceipt(
            predicted_confidence=float(predicted_confidence),
            actual_correct=bool(actual_correct),
            action_taken=str(action_taken),
            s1_cost_usd=resolved_s1_cost,
            s2_cost_usd=float(s2_cost_usd),
            hosted_api=True,
            endpoint=HOSTED_JEV_ENDPOINT,
            model_id=HOSTED_JEV_MODEL_ID,
            workload=str(workload),
        )
        return self.calibrator.record_outcome(receipt)

    def calibration_snapshot(self) -> dict[str, Any]:
        """Return the current online S1 <-> S2 calibration telemetry snapshot."""
        return self.calibrator.snapshot()

    def _read_s2a_cache(self, cache_key: str) -> dict[str, Any] | None:
        path = self.cache_dir / f"{cache_key}.json"
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return raw if isinstance(raw, dict) else None

    def _write_s2a_cache(self, cache_key: str, payload: Mapping[str, Any]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        target = self.cache_dir / f"{cache_key}.json"
        tmp = self.cache_dir / f".{cache_key}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        serialized = json.dumps(dict(payload), sort_keys=True, ensure_ascii=False)
        try:
            tmp.write_text(serialized, encoding="utf-8")
            os.replace(tmp, target)
        except OSError:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise

    def _finalize(
        self,
        *,
        request: CascadeRequest,
        selected_substrate: str,
        resolved: bool,
        final_outcome: str,
        escalation_chain: list[str],
        escalation_reasons: list[str],
        hops: list[SubstrateHopReceipt],
        downgrade_refusals: list[DowngradeRefusalRecord],
        quality_score: float,
        output: Mapping[str, Any],
        ok: bool,
        cache_key_sha256: str | None = None,
        provider_sort: str | None = None,
    ) -> CascadeResult:
        hops_tuple = tuple(hops)
        refusals_tuple = tuple(downgrade_refusals)
        entry = ParetoMeterEntry(
            entry_id=f"pme_{uuid.uuid4().hex[:16]}",
            timestamp_utc=utc_now_iso(),
            task_id=request.task_id,
            risk_tier=request.risk_tier,
            selected_substrate=selected_substrate,
            resolved=resolved,
            final_outcome=final_outcome,
            escalation_chain=tuple(escalation_chain),
            escalation_reasons=tuple(escalation_reasons),
            latency_ms=round(sum(h.latency_ms for h in hops_tuple), 4),
            cost_usd=round(sum(h.cost_usd for h in hops_tuple), 10),
            quality_score=round(float(quality_score), 6),
            hosted_api=any(h.hosted_api for h in hops_tuple),
            cache_hit=any(h.cache_hit for h in hops_tuple),
            cache_key_sha256=cache_key_sha256,
            provider_sort=provider_sort,
            daily_budget_usd=None,
            refused_downgrade=bool(refusals_tuple),
            downgrade_refusals=refusals_tuple,
            hops=hops_tuple,
        )
        if self.auto_record:
            self.meter.record(entry)
        return CascadeResult(
            request=request,
            entry=entry,
            hops=hops_tuple,
            downgrade_refusals=refusals_tuple,
            output=dict(output),
            ok=ok,
        )

    def _refuse_downgrade(
        self,
        *,
        request: CascadeRequest,
        required_substrate: str,
        blocked_candidate: str,
        reason: str,
        escalation_chain: list[str],
        escalation_reasons: list[str],
        hops: list[SubstrateHopReceipt],
        downgrade_refusals: list[DowngradeRefusalRecord],
    ) -> CascadeResult:
        record = DowngradeRefusalRecord(
            task_id=request.task_id,
            risk_tier=request.risk_tier,
            required_substrate=required_substrate,
            blocked_candidate=blocked_candidate,
            reason=reason,
        )
        downgrade_refusals.append(record)
        escalation_reasons.append(reason)
        if not escalation_chain or escalation_chain[-1] != required_substrate:
            escalation_chain.append(required_substrate)
        hosted_api, endpoint, model_id, provider_sort = _substrate_endpoint_and_model(
            required_substrate
        )
        hops.append(
            SubstrateHopReceipt(
                substrate_id=required_substrate,
                outcome="refused_downgrade",
                hosted_api=hosted_api,
                endpoint=endpoint,
                model_id=model_id,
                provider_sort=provider_sort,
                refused_downgrade=True,
                escalation_reason=reason,
                daily_budget_usd=None,
                detail={"blocked_candidate": blocked_candidate},
            )
        )
        return self._finalize(
            request=request,
            selected_substrate=required_substrate,
            resolved=False,
            final_outcome="refused_downgrade",
            escalation_chain=escalation_chain,
            escalation_reasons=escalation_reasons,
            hops=hops,
            downgrade_refusals=downgrade_refusals,
            quality_score=0.0,
            output={"error": "refused_downgrade", "reason": reason},
            ok=False,
            provider_sort=provider_sort,
        )

    def route(self, request: CascadeRequest) -> CascadeResult:
        """Execute the 4-System Speculative Execution Cascade for ``request``."""
        hops: list[SubstrateHopReceipt] = []
        downgrade_refusals: list[DowngradeRefusalRecord] = []
        escalation_chain: list[str] = []
        escalation_reasons: list[str] = []

        available = set(request.available_substrates) & set(ALL_SUBSTRATES)
        is_high_risk = request.risk_tier in _HIGH_RISK_TIERS
        requires_s2b = (
            is_high_risk
            or request.touches_architecture
            or request.shared_contracts
            or request.requires_novel_design
            or request.cross_subsystem_coupling >= 0.7
        )
        last_substrate = SUBSTRATE_BLOOD_S0

        # Stage 1 — blood_s0 ($0 deterministic, <5ms target latency metadata)
        if SUBSTRATE_BLOOD_S0 in available:
            t0 = time.perf_counter()
            escalation_chain.append(SUBSTRATE_BLOOD_S0)
            last_substrate = SUBSTRATE_BLOOD_S0
            if self._s0_handler is not None:
                res = dict(self._s0_handler(request))
                outcome = str(res.get("outcome", "escalate"))
                confidence = res.get("confidence")
                reason = res.get("reason")
                quality_score = float(res.get("quality_score", 0.95))
                output = dict(res.get("output", {}))
                safe_override = bool(res.get("safe_deterministic_override", False))
                if outcome == "act" and is_high_risk and not safe_override:
                    outcome = "escalate"
                    reason = reason or "high_risk_requires_stronger_substrate"
            else:
                output = {}
                quality_score = 0.95
                if not request.safety_check:
                    outcome = "escalate"
                    confidence = 0.0
                    reason = "safety_check_failed"
                elif (
                    request.deterministic_rule_match
                    and not requires_s2b
                    and request.semantic_ambiguity < 0.25
                ):
                    outcome = "act"
                    confidence = 1.0
                    reason = None
                    output = {
                        "substrate": SUBSTRATE_BLOOD_S0,
                        "summary": "Resolved deterministically at blood_s0",
                    }
                else:
                    outcome = "escalate"
                    confidence = 0.0
                    if is_high_risk:
                        reason = "high_risk_requires_stronger_substrate"
                    elif requires_s2b:
                        reason = "architectural_or_coupled_task"
                    elif request.semantic_ambiguity >= 0.25:
                        reason = "semantic_ambiguity"
                    else:
                        reason = "no_deterministic_rule_match"

            hops.append(
                SubstrateHopReceipt(
                    substrate_id=SUBSTRATE_BLOOD_S0,
                    outcome=outcome,
                    hosted_api=False,
                    endpoint=None,
                    model_id=SUBSTRATE_BLOOD_S0,
                    confidence=float(confidence) if confidence is not None else None,
                    latency_ms=_elapsed_ms(t0),
                    cost_usd=0.0,
                    escalation_reason=str(reason) if reason is not None else None,
                    daily_budget_usd=None,
                    detail={"target_latency_ms": S0_TARGET_LATENCY_MS},
                )
            )
            if outcome == "act":
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_BLOOD_S0,
                    resolved=True,
                    final_outcome="act",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=quality_score,
                    output=output,
                    ok=True,
                )
            if outcome == "hold":
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_BLOOD_S0,
                    resolved=False,
                    final_outcome="hold",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=float(confidence) if confidence is not None else 0.5,
                    output=output,
                    ok=True,
                )
            if reason:
                escalation_reasons.append(str(reason))
        else:
            escalation_reasons.append("blood_s0_unavailable")

        # Stage 2 — jev_s1 (Hosted jev-1.16.0 S1, <180ms target latency metadata)
        if SUBSTRATE_JEV_S1 not in available:
            stronger_available = (SUBSTRATE_GEMINI_S2B in available) or (
                not requires_s2b and SUBSTRATE_DEEPSEEK_S2A in available
            )
            if stronger_available:
                escalation_reasons.append("jev_s1_unavailable_escalated")
            elif is_high_risk or requires_s2b:
                return self._refuse_downgrade(
                    request=request,
                    required_substrate=SUBSTRATE_GEMINI_S2B if requires_s2b else SUBSTRATE_JEV_S1,
                    blocked_candidate=last_substrate,
                    reason="high_risk_no_stronger_substrate_available",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                )
            else:
                hops.append(
                    SubstrateHopReceipt(
                        substrate_id=SUBSTRATE_JEV_S1,
                        outcome="unavailable",
                        hosted_api=True,
                        endpoint=HOSTED_JEV_ENDPOINT,
                        model_id=HOSTED_JEV_MODEL_ID,
                        escalation_reason="jev_s1_unavailable",
                        daily_budget_usd=None,
                    )
                )
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_JEV_S1,
                    resolved=False,
                    final_outcome="unavailable",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=0.0,
                    output={"error": "unavailable"},
                    ok=False,
                )
        else:
            t1 = time.perf_counter()
            escalation_chain.append(SUBSTRATE_JEV_S1)
            last_substrate = SUBSTRATE_JEV_S1
            jev_cost_usd = _estimate_jev_s1_cost_usd(
                request.estimated_input_tokens,
                request.estimated_output_tokens,
            )
            cal_decision: EscalationCalibrationDecision | None = None
            if self._s1_handler is not None:
                res = dict(self._s1_handler(request))
                outcome = str(res.get("outcome", "escalate"))
                confidence = res.get("confidence")
                reason = res.get("reason")
                quality_score = float(res.get("quality_score", 0.90))
                output = dict(res.get("output", {}))
                if not requires_s2b and not is_high_risk:
                    cal_decision = self.calibrator.evaluate(
                        confidence=float(confidence) if confidence is not None else 0.5,
                        semantic_ambiguity=request.semantic_ambiguity,
                        required_confidence=request.required_confidence,
                    )
                    if "outcome" not in res or bool(res.get("use_calibrator", False)):
                        outcome = cal_decision.outcome
                        if outcome != "act":
                            reason = reason or cal_decision.reason
                    elif (
                        outcome == "act"
                        and cal_decision.shift_detected
                        and cal_decision.outcome != "act"
                    ):
                        outcome = cal_decision.outcome
                        reason = cal_decision.reason
            else:
                output = {}
                quality_score = 0.90
                if requires_s2b:
                    outcome = "escalate"
                    confidence = 0.45
                    reason = "requires_agentic_s2b"
                else:
                    if request.semantic_ambiguity <= 0.35:
                        raw_confidence = 0.92
                    elif request.semantic_ambiguity >= 0.7:
                        raw_confidence = 0.50
                    else:
                        raw_confidence = 0.62
                    cal_decision = self.calibrator.evaluate(
                        confidence=raw_confidence,
                        semantic_ambiguity=request.semantic_ambiguity,
                        required_confidence=request.required_confidence,
                    )
                    outcome = cal_decision.outcome
                    confidence = raw_confidence
                    reason = None if outcome == "act" else cal_decision.reason
                    if outcome == "act":
                        output = {
                            "substrate": SUBSTRATE_JEV_S1,
                            "model_id": HOSTED_JEV_MODEL_ID,
                            "summary": f"Resolved via hosted {HOSTED_JEV_MODEL_ID}",
                        }

            if outcome == "act" and is_high_risk:
                outcome = "escalate"
                reason = str(reason or "high_risk_requires_stronger_substrate")

            hops.append(
                SubstrateHopReceipt(
                    substrate_id=SUBSTRATE_JEV_S1,
                    outcome=outcome,
                    hosted_api=True,
                    endpoint=HOSTED_JEV_ENDPOINT,
                    model_id=HOSTED_JEV_MODEL_ID,
                    confidence=float(confidence) if confidence is not None else None,
                    latency_ms=_elapsed_ms(t1),
                    cost_usd=jev_cost_usd,
                    escalation_reason=str(reason) if reason is not None else None,
                    daily_budget_usd=None,
                    detail={
                        "target_latency_ms": S1_TARGET_LATENCY_MS,
                        "canonical_model_slug": MODEL_SLUG_JEV_1_16_0,
                        "pricing_input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
                        "pricing_output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
                        "calibration": (
                            cal_decision.to_dict()
                            if cal_decision is not None
                            else self.calibrator.snapshot()
                        ),
                    },
                )
            )
            if outcome == "act":
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_JEV_S1,
                    resolved=True,
                    final_outcome="act",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=quality_score,
                    output=output,
                    ok=True,
                )
            if outcome == "hold":
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_JEV_S1,
                    resolved=False,
                    final_outcome="hold",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=float(confidence) if confidence is not None else 0.5,
                    output=output,
                    ok=True,
                )
            if reason:
                escalation_reasons.append(str(reason))

        # Stage 3 — deepseek_s2a (OpenRouter :floor, provider_sort="price", SHA-256 disk cache)
        if not requires_s2b:
            t2 = time.perf_counter()
            cache_key = compute_s2a_cache_key(request)
            cached = self._read_s2a_cache(cache_key)
            if cached is not None:
                escalation_chain.append(SUBSTRATE_DEEPSEEK_S2A)
                last_substrate = SUBSTRATE_DEEPSEEK_S2A
                cached_outcome = str(cached.get("outcome", "act"))
                cached_confidence = cached.get("confidence", 0.88)
                cached_quality = float(cached.get("quality_score", 0.86))
                cached_reason = cached.get("reason")
                cached_output = dict(cached.get("output", {}))
                hops.append(
                    SubstrateHopReceipt(
                        substrate_id=SUBSTRATE_DEEPSEEK_S2A,
                        outcome=cached_outcome,
                        hosted_api=False,
                        endpoint=OPENROUTER_CHAT_ENDPOINT,
                        model_id=OPENROUTER_FLOOR_MODEL_ID,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                        cache_hit=True,
                        cache_key_sha256=cache_key,
                        confidence=float(cached_confidence) if cached_confidence is not None else None,
                        latency_ms=_elapsed_ms(t2),
                        cost_usd=0.0,
                        escalation_reason=str(cached_reason) if cached_reason is not None else None,
                        daily_budget_usd=None,
                        detail={"cache_source": "sha256_disk"},
                    )
                )
                if cached_outcome == "act":
                    return self._finalize(
                        request=request,
                        selected_substrate=SUBSTRATE_DEEPSEEK_S2A,
                        resolved=True,
                        final_outcome="act",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                        quality_score=cached_quality,
                        output=cached_output,
                        ok=True,
                        cache_key_sha256=cache_key,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                    )
                if cached_outcome == "hold":
                    return self._finalize(
                        request=request,
                        selected_substrate=SUBSTRATE_DEEPSEEK_S2A,
                        resolved=False,
                        final_outcome="hold",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                        quality_score=cached_quality,
                        output=cached_output,
                        ok=True,
                        cache_key_sha256=cache_key,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                    )
                if cached_reason:
                    escalation_reasons.append(str(cached_reason))
            elif SUBSTRATE_DEEPSEEK_S2A not in available:
                if SUBSTRATE_GEMINI_S2B in available:
                    escalation_reasons.append("deepseek_s2a_unavailable_escalated")
                elif is_high_risk:
                    return self._refuse_downgrade(
                        request=request,
                        required_substrate=SUBSTRATE_DEEPSEEK_S2A,
                        blocked_candidate=last_substrate,
                        reason="required_substrate_unavailable",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                    )
                else:
                    escalation_chain.append(SUBSTRATE_DEEPSEEK_S2A)
                    hops.append(
                        SubstrateHopReceipt(
                            substrate_id=SUBSTRATE_DEEPSEEK_S2A,
                            outcome="unavailable",
                            hosted_api=True,
                            endpoint=OPENROUTER_CHAT_ENDPOINT,
                            model_id=OPENROUTER_FLOOR_MODEL_ID,
                            provider_sort=OPENROUTER_PROVIDER_SORT,
                            cache_hit=False,
                            cache_key_sha256=cache_key,
                            escalation_reason="deepseek_s2a_unavailable",
                            daily_budget_usd=None,
                        )
                    )
                    return self._finalize(
                        request=request,
                        selected_substrate=SUBSTRATE_DEEPSEEK_S2A,
                        resolved=False,
                        final_outcome="unavailable",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                        quality_score=0.0,
                        output={"error": "unavailable"},
                        ok=False,
                        cache_key_sha256=cache_key,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                    )
            else:
                escalation_chain.append(SUBSTRATE_DEEPSEEK_S2A)
                last_substrate = SUBSTRATE_DEEPSEEK_S2A
                s2a_cost_usd = estimate_openrouter_floor_cost_usd(
                    max(1, request.estimated_input_tokens),
                    max(1, request.estimated_output_tokens),
                )
                if self._s2a_handler is not None:
                    res = dict(self._s2a_handler(request))
                    outcome = str(res.get("outcome", "act"))
                    confidence = res.get("confidence", 0.88)
                    reason = res.get("reason")
                    quality_score = float(res.get("quality_score", 0.86))
                    output = dict(res.get("output", {}))
                else:
                    outcome = "act"
                    confidence = 0.88
                    reason = None
                    quality_score = 0.86
                    output = {
                        "substrate": SUBSTRATE_DEEPSEEK_S2A,
                        "summary": f"Resolved via {OPENROUTER_FLOOR_MODEL_ID}",
                    }

                hops.append(
                    SubstrateHopReceipt(
                        substrate_id=SUBSTRATE_DEEPSEEK_S2A,
                        outcome=outcome,
                        hosted_api=True,
                        endpoint=OPENROUTER_CHAT_ENDPOINT,
                        model_id=OPENROUTER_FLOOR_MODEL_ID,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                        cache_hit=False,
                        cache_key_sha256=cache_key,
                        confidence=float(confidence) if confidence is not None else None,
                        latency_ms=_elapsed_ms(t2),
                        cost_usd=s2a_cost_usd,
                        escalation_reason=str(reason) if reason is not None else None,
                        daily_budget_usd=None,
                    )
                )
                if outcome == "act":
                    self._write_s2a_cache(
                        cache_key,
                        {
                            "outcome": outcome,
                            "confidence": float(confidence) if confidence is not None else None,
                            "quality_score": quality_score,
                            "reason": reason,
                            "output": output,
                            "model_id": OPENROUTER_FLOOR_MODEL_ID,
                            "provider_sort": OPENROUTER_PROVIDER_SORT,
                        },
                    )
                    return self._finalize(
                        request=request,
                        selected_substrate=SUBSTRATE_DEEPSEEK_S2A,
                        resolved=True,
                        final_outcome="act",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                        quality_score=quality_score,
                        output=output,
                        ok=True,
                        cache_key_sha256=cache_key,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                    )
                if outcome == "hold":
                    return self._finalize(
                        request=request,
                        selected_substrate=SUBSTRATE_DEEPSEEK_S2A,
                        resolved=False,
                        final_outcome="hold",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                        quality_score=quality_score,
                        output=output,
                        ok=True,
                        cache_key_sha256=cache_key,
                        provider_sort=OPENROUTER_PROVIDER_SORT,
                    )
                if reason:
                    escalation_reasons.append(str(reason))

        # Stage 4 — gemini_s2b (Full Gemini agentic escalation; fail-closed on high risk)
        if SUBSTRATE_GEMINI_S2B not in available:
            if is_high_risk or requires_s2b:
                return self._refuse_downgrade(
                    request=request,
                    required_substrate=SUBSTRATE_GEMINI_S2B,
                    blocked_candidate=last_substrate,
                    reason="high_risk_gemini_s2b_unavailable_refused_downgrade",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                )
            escalation_chain.append(SUBSTRATE_GEMINI_S2B)
            hops.append(
                SubstrateHopReceipt(
                    substrate_id=SUBSTRATE_GEMINI_S2B,
                    outcome="unavailable",
                    hosted_api=True,
                    endpoint=None,
                    model_id=MODEL_SLUG_GEMINI_4_NEON_HIGH,
                    escalation_reason="gemini_s2b_unavailable",
                    daily_budget_usd=None,
                )
            )
            return self._finalize(
                request=request,
                selected_substrate=SUBSTRATE_GEMINI_S2B,
                resolved=False,
                final_outcome="unavailable",
                escalation_chain=escalation_chain,
                escalation_reasons=escalation_reasons,
                hops=hops,
                downgrade_refusals=downgrade_refusals,
                quality_score=0.0,
                output={"error": "unavailable"},
                ok=False,
            )

        t3 = time.perf_counter()
        if self._s2b_handler is not None:
            try:
                res = dict(self._s2b_handler(request))
            except Exception as exc:  # noqa: BLE001 — fail closed on any injected s2b_handler error
                if is_high_risk or requires_s2b:
                    return self._refuse_downgrade(
                        request=request,
                        required_substrate=SUBSTRATE_GEMINI_S2B,
                        blocked_candidate=last_substrate,
                        reason=f"gemini_s2b_error_refused_downgrade: {exc}",
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                    )
                escalation_chain.append(SUBSTRATE_GEMINI_S2B)
                hops.append(
                    SubstrateHopReceipt(
                        substrate_id=SUBSTRATE_GEMINI_S2B,
                        outcome="unavailable",
                        hosted_api=True,
                        endpoint=None,
                        model_id=MODEL_SLUG_GEMINI_4_NEON_HIGH,
                        latency_ms=_elapsed_ms(t3),
                        escalation_reason=str(exc),
                        daily_budget_usd=None,
                    )
                )
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_GEMINI_S2B,
                    resolved=False,
                    final_outcome="unavailable",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=0.0,
                    output={"error": str(exc)},
                    ok=False,
                )

            outcome = str(res.get("outcome", "act"))
            if outcome == "unavailable":
                reason = str(res.get("reason") or "gemini_s2b_unavailable_refused_downgrade")
                if is_high_risk or requires_s2b:
                    return self._refuse_downgrade(
                        request=request,
                        required_substrate=SUBSTRATE_GEMINI_S2B,
                        blocked_candidate=last_substrate,
                        reason=reason,
                        escalation_chain=escalation_chain,
                        escalation_reasons=escalation_reasons,
                        hops=hops,
                        downgrade_refusals=downgrade_refusals,
                    )
                escalation_chain.append(SUBSTRATE_GEMINI_S2B)
                hops.append(
                    SubstrateHopReceipt(
                        substrate_id=SUBSTRATE_GEMINI_S2B,
                        outcome="unavailable",
                        hosted_api=True,
                        endpoint=None,
                        model_id=MODEL_SLUG_GEMINI_4_NEON_HIGH,
                        latency_ms=_elapsed_ms(t3),
                        escalation_reason=reason,
                        daily_budget_usd=None,
                    )
                )
                return self._finalize(
                    request=request,
                    selected_substrate=SUBSTRATE_GEMINI_S2B,
                    resolved=False,
                    final_outcome="unavailable",
                    escalation_chain=escalation_chain,
                    escalation_reasons=escalation_reasons,
                    hops=hops,
                    downgrade_refusals=downgrade_refusals,
                    quality_score=0.0,
                    output=dict(res.get("output", {"error": "unavailable"})),
                    ok=False,
                )
            confidence = res.get("confidence", 0.97)
            reason = res.get("reason")
            quality_score = float(res.get("quality_score", 0.97))
            cost_usd = float(res.get("cost_usd", 0.0))
            output = dict(res.get("output", {}))
        else:
            outcome = "act"
            confidence = 0.97
            reason = None
            quality_score = 0.97
            cost_usd = 0.0
            output = {
                "substrate": SUBSTRATE_GEMINI_S2B,
                "model_id": MODEL_SLUG_GEMINI_4_NEON_HIGH,
                "summary": f"Resolved via {MODEL_SLUG_GEMINI_4_NEON_HIGH}",
            }

        escalation_chain.append(SUBSTRATE_GEMINI_S2B)
        hops.append(
            SubstrateHopReceipt(
                substrate_id=SUBSTRATE_GEMINI_S2B,
                outcome=outcome,
                hosted_api=True,
                endpoint=None,
                model_id=MODEL_SLUG_GEMINI_4_NEON_HIGH,
                confidence=float(confidence) if confidence is not None else None,
                latency_ms=_elapsed_ms(t3),
                cost_usd=cost_usd,
                escalation_reason=str(reason) if reason is not None else None,
                daily_budget_usd=None,
                detail={"substrate_rank": SUBSTRATE_RANK[SUBSTRATE_GEMINI_S2B]},
            )
        )
        return self._finalize(
            request=request,
            selected_substrate=SUBSTRATE_GEMINI_S2B,
            resolved=(outcome == "act"),
            final_outcome=outcome,
            escalation_chain=escalation_chain,
            escalation_reasons=escalation_reasons,
            hops=hops,
            downgrade_refusals=downgrade_refusals,
            quality_score=quality_score,
            output=output,
            ok=(outcome in ("act", "hold")),
        )


def build_default_cascade_router(
    meter_path: str | Path | None = None,
    cache_dir: str | Path | None = None,
    **kwargs: Any,
) -> SpeculativeCascadeRouter:
    """Build a ``SpeculativeCascadeRouter`` with default Pareto meter and cache dir."""
    return SpeculativeCascadeRouter(
        meter_path=meter_path,
        cache_dir=cache_dir,
        **kwargs,
    )
