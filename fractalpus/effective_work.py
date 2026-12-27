"""Evidence shared by the activation gate and the shelfware detector.

Rev 62 Pillar 4 Hard Law:
- Zero invocation (``invoked == 0``) provides ZERO evidence of negative utility.
- Unused capabilities are classified as ``UNREALIZED_POTENTIAL`` / ``INTEGRATION_GAP``
  (unresolved integration, discovery, applicability, or measurement questions) and
  must NEVER be recommended for deletion or Borax composting.
- Retirement requires demonstrated redundancy, harmful performance, or insufficient
  marginal utility AFTER fair, functioning integration and comparative evaluation.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from .smartscripts.recorder import PROVENANCE_LIVE

STATUS_UNREALIZED_POTENTIAL = "UNREALIZED_POTENTIAL"
STATUS_INTEGRATION_GAP = "INTEGRATION_GAP"
STATUS_ACTIVE_LOW_EFFECT = "ACTIVE_LOW_EFFECT"
STATUS_ACTIVE_EFFECTIVE = "ACTIVE_EFFECTIVE"

DEFAULT_MIN_FAIR_EVAL_INVOCATIONS = 3
DEFAULT_MIN_FAIR_EVAL_WAVES = 2

_COMPARATIVE_RETIRE_VERDICTS: frozenset[str] = frozenset(
    {
        "retire",
        "negative",
        "negative_marginal_utility",
        "insufficient_marginal_utility",
        "redundant",
        "superseded",
        "harmful",
        "regression",
    }
)


def classify_organ_utilization(
    *,
    invoked: int,
    effective: int,
) -> dict[str, Any]:
    """Classify an organ into UNREALIZED_POTENTIAL, ACTIVE_LOW_EFFECT, or ACTIVE_EFFECTIVE.

    Zero invocation (``invoked <= 0`` with ``effective <= 0``) is ALWAYS
    ``UNREALIZED_POTENTIAL`` (never evidence of negative utility, never compostable).
    """
    inv = max(0, int(invoked))
    eff = max(0, int(effective))
    if eff > 0:
        return {
            "status": STATUS_ACTIVE_EFFECTIVE,
            "recommended_action": "keep_compounding",
            "compost_eligible": False,
            "diagnostic_checks": [],
            "reason": (
                "Organ is actively invoked and producing verified effective outcomes."
            ),
        }
    if inv <= 0:
        return {
            "status": STATUS_UNREALIZED_POTENTIAL,
            "gap_type": STATUS_INTEGRATION_GAP,
            "recommended_action": "diagnose_and_integrate",
            "compost_eligible": False,
            "diagnostic_checks": [
                "check_trigger",
                "check_discovery",
                "check_consumer",
            ],
            "reason": (
                "Zero invocations (invoked=0) provide zero evidence of negative utility; "
                "unresolved integration, discovery, applicability, or measurement gap."
            ),
        }
    return {
        "status": STATUS_ACTIVE_LOW_EFFECT,
        "recommended_action": "investigate_and_comparatively_evaluate",
        "compost_eligible": False,
        "diagnostic_checks": [
            "check_applicability",
            "check_measurement",
            "run_comparative_eval",
        ],
        "reason": (
            "Organ was invoked but produced zero verified effective outcomes; "
            "investigate, tune, and run comparative evaluation before considering retirement."
        ),
    }


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def extract_comparative_evaluation_evidence(
    record: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Extract comparative evaluation evidence (redundancy, harm, negative marginal utility).

    Never treats missing fields or zero invocations as evidence of negative utility.
    """
    result: dict[str, Any] = {
        "evaluated": False,
        "redundant": False,
        "harmful": False,
        "negative_marginal_utility": False,
        "retirement_justified": False,
        "reasons": [],
    }
    if not isinstance(record, Mapping):
        return result

    containers: list[Mapping[str, Any]] = []
    comp_blocks: list[Mapping[str, Any]] = []
    enclosing_estimated = False
    for base in (record, record.get("detail"), record.get("provenance")):
        if not isinstance(base, Mapping):
            continue
        if is_estimated_benefit(base):
            enclosing_estimated = True
        if base.get("comparative_evaluated") is False:
            continue
        containers.append(base)
        for comp_key in ("comparative_evaluation", "comparative_eval"):
            nested = base.get(comp_key)
            if isinstance(nested, Mapping):
                # Rev 62 Pillar 4: explicitly unevaluated comparative blocks MUST NOT
                # authorize retirement even if they carry verdict/harmful/redundant fields.
                if nested.get("evaluated") is False:
                    continue
                comp_blocks.append(nested)
                containers.append(nested)

    reasons: list[str] = []

    def _add_reason(tag: str) -> None:
        if tag not in reasons:
            reasons.append(tag)

    for _block in comp_blocks:
        result["evaluated"] = True

    for src in containers:
        if src.get("comparative_evaluated") is True:
            result["evaluated"] = True
        if src.get("redundant") is True or src.get("demonstrated_redundancy") is True:
            result["evaluated"] = True
            result["redundant"] = True
            _add_reason("demonstrated_redundancy")
        if src.get("harmful") is True or src.get("harmful_performance") is True:
            result["evaluated"] = True
            result["harmful"] = True
            _add_reason("harmful_performance")
        if (
            src.get("negative_marginal_utility") is True
            or src.get("insufficient_marginal_utility") is True
        ):
            result["evaluated"] = True
            result["negative_marginal_utility"] = True
            _add_reason("insufficient_marginal_utility")
        if src.get("comparative_eval_passed") is False:
            result["evaluated"] = True
            result["negative_marginal_utility"] = True
            _add_reason("comparative_eval_failed")

        verdict_raw = src.get("comparative_verdict")
        if verdict_raw is None and src in comp_blocks:
            verdict_raw = src.get("verdict")
        if isinstance(verdict_raw, str):
            norm_v = verdict_raw.strip().lower()
            if norm_v in _COMPARATIVE_RETIRE_VERDICTS:
                result["evaluated"] = True
                if norm_v in {"redundant", "superseded"}:
                    result["redundant"] = True
                    _add_reason("demonstrated_redundancy")
                elif norm_v in {"harmful", "regression"}:
                    result["harmful"] = True
                    _add_reason("harmful_performance")
                else:
                    result["negative_marginal_utility"] = True
                    _add_reason("insufficient_marginal_utility")

        for util_key in ("marginal_utility", "comparative_utility", "utility_delta"):
            num = _finite_number(src.get(util_key))
            if num is not None:
                result["evaluated"] = True
                if num <= 0.0:
                    result["negative_marginal_utility"] = True
                    _add_reason("insufficient_marginal_utility")

        mdl_val = _finite_number(src.get("mdl_delta"))
        if mdl_val is not None:
            result["evaluated"] = True
            if mdl_val < 0.0:
                result["negative_marginal_utility"] = True
                _add_reason("negative_mdl_delta")

        if not enclosing_estimated and not is_estimated_benefit(src):
            mb = src.get("measured_benefit")
            savings_srcs = [mb] if isinstance(mb, Mapping) else [src]
            for ssrc in savings_srcs:
                if is_estimated_benefit(ssrc):
                    continue
                for neg_key in (
                    "saved_ms",
                    "tokens_saved",
                    "saved_tokens",
                    "usd_saved",
                    "cost_saved_usd",
                    "saved_usd",
                ):
                    val = _finite_number(ssrc.get(neg_key))
                    if val is not None and val < 0.0:
                        result["evaluated"] = True
                        result["negative_marginal_utility"] = True
                        _add_reason(f"negative_{neg_key}")

    result["retirement_justified"] = bool(
        result["redundant"]
        or result["harmful"]
        or result["negative_marginal_utility"]
    )
    result["reasons"] = reasons
    return result


def merge_comparative_evaluation_evidence(
    existing: Mapping[str, Any] | None,
    incoming: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Combine two comparative evaluation evidence dicts conservatively."""
    base = dict(existing) if isinstance(existing, Mapping) else {
        "evaluated": False,
        "redundant": False,
        "harmful": False,
        "negative_marginal_utility": False,
        "retirement_justified": False,
        "reasons": [],
    }
    inc = dict(incoming) if isinstance(incoming, Mapping) else {}
    reasons = list(base.get("reasons") or [])
    for r in inc.get("reasons") or []:
        if r not in reasons:
            reasons.append(r)
    merged = {
        "evaluated": bool(base.get("evaluated")) or bool(inc.get("evaluated")),
        "redundant": bool(base.get("redundant")) or bool(inc.get("redundant")),
        "harmful": bool(base.get("harmful")) or bool(inc.get("harmful")),
        "negative_marginal_utility": (
            bool(base.get("negative_marginal_utility"))
            or bool(inc.get("negative_marginal_utility"))
        ),
        "reasons": reasons,
    }
    merged["retirement_justified"] = bool(
        merged["redundant"]
        or merged["harmful"]
        or merged["negative_marginal_utility"]
    )
    return merged


def is_eligible_for_comparative_retirement(
    *,
    invoked: int,
    effective: int,
    observation_waves: int,
    min_fair_eval_invocations: int = DEFAULT_MIN_FAIR_EVAL_INVOCATIONS,
    min_waves: int = DEFAULT_MIN_FAIR_EVAL_WAVES,
    comparative_evidence: Mapping[str, Any] | None = None,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` for comparative retirement review under Rev 62 Pillar 4.

    Enforces ALL three gates:
    1. ``invoked > 0`` (zero invocation NEVER justifies retirement — it is UNREALIZED_POTENTIAL).
    2. Fair-integration floor: ``invoked >= min_fair_eval_invocations`` across ``>= min_waves``.
    3. Meaningful comparative evaluation demonstrating redundancy, harmful performance,
       or empirically measured negative/insufficient marginal utility.
    """
    inv = max(0, int(invoked))
    eff = max(0, int(effective))
    waves = max(0, int(observation_waves))
    inv_floor = max(1, int(min_fair_eval_invocations))
    wave_floor = max(1, int(min_waves))

    if inv <= 0:
        return (False, "zero_invocations_unrealized_potential")
    if waves < wave_floor:
        return (False, f"insufficient_observation_waves_{waves}_of_{wave_floor}")
    if inv < inv_floor:
        return (False, f"below_fair_integration_invocation_floor_{inv}_of_{inv_floor}")

    ev = comparative_evidence if isinstance(comparative_evidence, Mapping) else {}
    if not ev.get("retirement_justified"):
        return (False, "requires_comparative_evaluation_evidence")

    reasons = list(ev.get("reasons") or [])
    if eff > 0 and not (ev.get("harmful") or ev.get("redundant") or ev.get("negative_marginal_utility")):
        return (False, "active_effective_organ_retained")

    tag = "+".join(reasons) if reasons else "comparative_negative_utility"
    return (True, f"fair_eval_comparative_retirement:{tag}")


def is_live_event(event: Mapping[str, Any]) -> bool:
    """Both ledger writers must explicitly identify live execution."""
    provenance = event.get("provenance")
    source = provenance.get("source") if isinstance(provenance, Mapping) else provenance
    if source != PROVENANCE_LIVE:
        return False
    return not any(
        data.get(flag)
        for data in (event, provenance, event.get("detail"))
        if isinstance(data, Mapping)
        for flag in ("dry_run", "fixture", "synthetic_test")
    )


_SAVINGS = {
    "saved_ms": ("saved_ms",),
    "tokens_saved": ("tokens_saved", "saved_tokens"),
    "usd_saved": ("usd_saved", "cost_saved_usd", "saved_usd"),
}


def is_estimated_benefit(data: Mapping[str, Any]) -> bool:
    """An estimate or projection cannot serve as a measurement."""
    return any(
        data.get(flag)
        for flag in ("estimated", "is_estimate", "is_estimated", "projected", "is_projected", "is_projection")
    )


def observed_savings(event: Mapping[str, Any]) -> dict[str, float]:
    """Read measured savings, excluding execution costs and estimated benefits.

    Older live ledger writers put measurements directly on detail or provenance.
    Old dogfood rows used those fields for static estimates, so they require
    explicit measurements even when the enclosing event says live_execution.
    """
    sources = [
        data for data in (event.get("detail"), event.get("provenance"), event)
        if isinstance(data, Mapping)
    ]
    if any(
        is_estimated_benefit(data)
        or data.get("effective") == 0 or data.get("effective_count") == 0
        for data in sources
    ):
        return {}
    measured = [data["measured_benefit"] for data in sources if "measured_benefit" in data]
    if measured:
        sources = [data for data in measured if isinstance(data, Mapping)]
    elif any(data.get("dogfood") for data in sources):
        return {}

    savings: dict[str, float] = {}
    for data in sources:
        if is_estimated_benefit(data):
            continue
        for key, aliases in _SAVINGS.items():
            value = next((data[name] for name in aliases if name in data), None)
            if key == "saved_ms":
                # Legacy brain writers copied ms_saved into saved_ms even for
                # candidate projections and profiler formulas. The duplicate
                # is not independent evidence of elapsed time saved.
                if not measured and value == data.get("ms_saved"):
                    continue
                if measured and "saved_ms" not in data:
                    value = data.get("ms_saved")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            try:
                number = float(value)
            except OverflowError:
                continue
            if key == "tokens_saved" and not number.is_integer():
                continue
            if number > 0 and math.isfinite(number):
                savings.setdefault(key, number)
    return savings
