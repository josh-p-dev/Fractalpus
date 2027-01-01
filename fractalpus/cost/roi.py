"""Economics, counterfactual ROI accounting, and summary formatting for the 4-system cascade."""

from __future__ import annotations

import json
import math
import subprocess
from collections.abc import Mapping
from typing import Any

from fractalpus.budget.ledger import _find_budget_ledger_s0_binary

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

ROI_SCHEMA_VERSION = "cascade_roi.v1"

DEFAULT_COUNTERFACTUAL_ASSUMPTIONS: dict[str, dict[str, float]] = {
    "s0_blood": {
        "baseline_usd_per_call": 0.015,
        "baseline_tokens_per_call": 2000.0,
        "baseline_latency_ms_per_call": 1500.0,
    },
    "s1_jev": {
        "baseline_usd_per_call": 0.012,
        "baseline_tokens_per_call": 1500.0,
        "baseline_latency_ms_per_call": 1200.0,
    },
    "s2a_openrouter": {
        "baseline_usd_per_call": 0.008,
        "baseline_tokens_per_call": 1200.0,
        "baseline_latency_ms_per_call": 2000.0,
    },
    "s2b_swarm": {
        "baseline_usd_per_call": 0.0,
        "baseline_tokens_per_call": 0.0,
        "baseline_latency_ms_per_call": 0.0,
    },
}

_TIER_ORDER: tuple[str, ...] = ("s0_blood", "s1_jev", "s2a_openrouter", "s2b_swarm")


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _as_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _copy_assumptions(
    overrides: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, dict[str, float]]:
    merged: dict[str, dict[str, float]] = {}
    for tier_key, defaults in DEFAULT_COUNTERFACTUAL_ASSUMPTIONS.items():
        merged[tier_key] = {
            "baseline_usd_per_call": _as_float(defaults.get("baseline_usd_per_call")),
            "baseline_tokens_per_call": _as_float(defaults.get("baseline_tokens_per_call")),
            "baseline_latency_ms_per_call": _as_float(defaults.get("baseline_latency_ms_per_call")),
        }
    if overrides:
        for tier_key, custom in overrides.items():
            if not isinstance(custom, Mapping):
                continue
            target = merged.setdefault(
                str(tier_key),
                {
                    "baseline_usd_per_call": 0.0,
                    "baseline_tokens_per_call": 0.0,
                    "baseline_latency_ms_per_call": 0.0,
                },
            )
            for field_name in (
                "baseline_usd_per_call",
                "baseline_tokens_per_call",
                "baseline_latency_ms_per_call",
            ):
                if field_name in custom:
                    target[field_name] = _as_float(custom[field_name])
    return merged


def _compute_cascade_roi_s0(
    *,
    observed_flag: bool,
    tiers: Mapping[str, Any],
    tier_keys: list[str],
    resolved_assumptions: dict[str, dict[str, float]],
) -> dict[str, Any] | None:
    binary = _find_budget_ledger_s0_binary()
    if binary is None:
        return None

    flat_tiers: list[dict[str, Any]] = []
    for tier_key in tier_keys:
        tier = _as_mapping(tiers.get(tier_key))
        latency = _as_mapping(tier.get("latency_ms"))
        tier_assumption = resolved_assumptions.get(tier_key, {})
        flat_tiers.append(
            {
                "tier_key": tier_key,
                "calls": max(0, _as_int(tier.get("calls"))),
                "realized_spend_usd": max(0.0, _as_float(tier.get("realized_spend_usd"))),
                "cache_savings_usd": max(0.0, _as_float(tier.get("cache_savings_usd"))),
                "input_tokens": max(0, _as_int(tier.get("input_tokens"))),
                "output_tokens": max(0, _as_int(tier.get("output_tokens"))),
                "cached_tokens": max(0, _as_int(tier.get("cached_tokens"))),
                "latency_total_ms": max(0.0, _as_float(latency.get("total"))),
                "latency_count": max(0, _as_int(latency.get("count"))),
                "observed": bool(tier.get("observed", False)),
                "cost_metered": bool(tier.get("cost_metered", False)),
                "baseline_usd_per_call": _as_float(tier_assumption.get("baseline_usd_per_call")),
                "baseline_tokens_per_call": _as_float(
                    tier_assumption.get("baseline_tokens_per_call")
                ),
                "baseline_latency_ms_per_call": _as_float(
                    tier_assumption.get("baseline_latency_ms_per_call")
                ),
            }
        )

    payload = {"observed": observed_flag, "tiers": flat_tiers}
    try:
        from fractalpus.autopilot.cross_os_proc import (
            windows_silent_subprocess_kwargs,
        )

        proc = subprocess.run(
            [str(binary), "roi"],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=10.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        parsed = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        return None

    if not isinstance(parsed, Mapping) or parsed.get("ok") is not True:
        return None

    is_observed = bool(parsed.get("observed", False))
    measured_raw = _as_mapping(parsed.get("measured"))
    baseline_raw = _as_mapping(parsed.get("counterfactual_baseline"))
    delta_raw = _as_mapping(parsed.get("delta"))

    tier_calls_raw = _as_mapping(measured_raw.get("tier_calls") or parsed.get("tier_calls"))
    tier_spend_raw = _as_mapping(measured_raw.get("tier_spend_usd") or parsed.get("tier_spend_usd"))
    if tier_calls_raw:
        tier_calls = {k: _as_int(tier_calls_raw.get(k)) for k in tier_keys}
    elif is_observed:
        tier_calls = {str(t["tier_key"]): _as_int(t["calls"]) for t in flat_tiers}
    else:
        tier_calls = {k: 0 for k in tier_keys}
    if tier_spend_raw:
        tier_spend_usd = {k: round(_as_float(tier_spend_raw.get(k)), 6) for k in tier_keys}
    elif is_observed:
        tier_spend_usd = {
            str(t["tier_key"]): round(_as_float(t["realized_spend_usd"]), 6)
            for t in flat_tiers
        }
    else:
        tier_spend_usd = {k: 0.0 for k in tier_keys}
    unmetered = list(measured_raw.get("unmetered_tiers") or parsed.get("unmetered_tiers") or [])

    return {
        "schema_version": ROI_SCHEMA_VERSION,
        "engine": str(parsed.get("engine") or "blood_s0"),
        "observed": is_observed,
        "measured": {
            "total_calls": _as_int(
                measured_raw.get("total_calls", parsed.get("total_calls"))
            ),
            "realized_spend_usd": round(
                _as_float(
                    measured_raw.get("realized_spend_usd", parsed.get("realized_spend_usd"))
                ),
                6,
            ),
            "cache_savings_usd": round(
                _as_float(
                    measured_raw.get("cache_savings_usd", parsed.get("cache_savings_usd"))
                ),
                6,
            ),
            "input_tokens": _as_int(
                measured_raw.get("input_tokens", parsed.get("input_tokens"))
            ),
            "output_tokens": _as_int(
                measured_raw.get("output_tokens", parsed.get("output_tokens"))
            ),
            "cached_tokens": _as_int(
                measured_raw.get("cached_tokens", parsed.get("cached_tokens"))
            ),
            "total_latency_ms": round(
                _as_float(
                    measured_raw.get("total_latency_ms", parsed.get("total_latency_ms"))
                ),
                3,
            ),
            "avg_latency_ms": round(
                _as_float(
                    measured_raw.get("avg_latency_ms", parsed.get("avg_latency_ms"))
                ),
                3,
            ),
            "tier_calls": tier_calls,
            "tier_spend_usd": tier_spend_usd,
            "unmetered_tiers": unmetered,
        },
        "counterfactual_baseline": {
            "description": (
                "Derived counterfactual assuming each offloaded tier call ran on the "
                "S2b-only baseline using explicit per-call assumptions."
            ),
            "provenance": "derived_counterfactual",
            "assumptions": resolved_assumptions,
            "baseline_usd": round(
                _as_float(baseline_raw.get("baseline_usd", parsed.get("baseline_usd"))),
                6,
            ),
            "baseline_tokens_est": _as_int(
                baseline_raw.get("baseline_tokens_est", parsed.get("baseline_tokens_est"))
            ),
            "baseline_latency_ms_est": round(
                _as_float(
                    baseline_raw.get(
                        "baseline_latency_ms_est", parsed.get("baseline_latency_ms_est")
                    )
                ),
                3,
            ),
        },
        "delta": {
            "provenance": "derived_counterfactual",
            "usd_saved": round(
                _as_float(delta_raw.get("usd_saved", parsed.get("usd_saved"))),
                6,
            ),
            "savings_pct": round(
                _as_float(delta_raw.get("savings_pct", parsed.get("savings_pct"))),
                2,
            ),
            "tokens_saved_est": _as_int(
                delta_raw.get("tokens_saved_est", parsed.get("tokens_saved_est"))
            ),
            "latency_ms_saved_est": round(
                _as_float(
                    delta_raw.get(
                        "latency_ms_saved_est", parsed.get("latency_ms_saved_est")
                    )
                ),
                3,
            ),
            "cascade_cost_multiplier": round(
                _as_float(
                    delta_raw.get(
                        "cascade_cost_multiplier", parsed.get("cascade_cost_multiplier")
                    )
                ),
                2,
            ),
        },
    }


def compute_cascade_roi(
    cascade_telemetry: Mapping[str, Any],
    *,
    assumptions: Mapping[str, Mapping[str, float]] | None = None,
    force_python: bool = False,
) -> dict[str, Any]:
    """Compute measured cascade totals against a derived S2b-only counterfactual baseline."""
    tiers = _as_mapping(cascade_telemetry.get("tiers"))
    resolved_assumptions = _copy_assumptions(assumptions)

    tier_keys = list(_TIER_ORDER)
    for key in tiers:
        if key not in tier_keys:
            tier_keys.append(str(key))

    if not force_python:
        s0_result = _compute_cascade_roi_s0(
            observed_flag=bool(cascade_telemetry.get("observed", False)),
            tiers=tiers,
            tier_keys=tier_keys,
            resolved_assumptions=resolved_assumptions,
        )
        if s0_result is not None:
            return s0_result

    tier_calls: dict[str, int] = {}
    tier_spend_usd: dict[str, float] = {}
    unmetered_tiers: list[str] = []

    total_calls = 0
    unmetered_calls = 0
    realized_spend_usd = 0.0
    cache_savings_usd = 0.0
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    total_latency_ms = 0.0
    latency_count = 0

    for tier_key in tier_keys:
        tier = _as_mapping(tiers.get(tier_key))
        calls = max(0, _as_int(tier.get("calls")))
        spend = max(0.0, _as_float(tier.get("realized_spend_usd")))
        tier_calls[tier_key] = calls
        tier_spend_usd[tier_key] = round(spend, 6)

        total_calls += calls
        realized_spend_usd += spend
        cache_savings_usd += max(0.0, _as_float(tier.get("cache_savings_usd")))
        input_tokens += max(0, _as_int(tier.get("input_tokens")))
        output_tokens += max(0, _as_int(tier.get("output_tokens")))
        cached_tokens += max(0, _as_int(tier.get("cached_tokens")))

        latency = _as_mapping(tier.get("latency_ms"))
        tier_lat_total = max(0.0, _as_float(latency.get("total")))
        tier_lat_count = max(0, _as_int(latency.get("count")))
        total_latency_ms += tier_lat_total
        latency_count += tier_lat_count

        if bool(tier.get("observed", False)) and not bool(tier.get("cost_metered", False)):
            unmetered_tiers.append(tier_key)
            unmetered_calls += calls

    observed = bool(cascade_telemetry.get("observed", False)) and total_calls > 0

    if not observed:
        return {
            "schema_version": ROI_SCHEMA_VERSION,
            "engine": "python_fallback",
            "observed": False,
            "measured": {
                "total_calls": 0,
                "realized_spend_usd": 0.0,
                "cache_savings_usd": 0.0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "total_latency_ms": 0.0,
                "avg_latency_ms": 0.0,
                "tier_calls": {k: 0 for k in tier_keys},
                "tier_spend_usd": {k: 0.0 for k in tier_keys},
                "unmetered_tiers": [],
                "unmetered_calls": 0,
                "cost_coverage_ratio": None,
                "cost_per_call_usd": None,
            },
            "counterfactual_baseline": {
                "description": (
                    "Derived counterfactual assuming each offloaded tier call ran on the "
                    "S2b-only baseline using explicit per-call assumptions."
                ),
                "provenance": "derived_counterfactual",
                "assumptions": resolved_assumptions,
                "baseline_usd": 0.0,
                "baseline_tokens_est": 0,
                "baseline_latency_ms_est": 0.0,
            },
            "delta": {
                "provenance": "derived_counterfactual",
                "usd_saved": 0.0,
                "savings_pct": 0.0,
                "tokens_saved_est": 0,
                "latency_ms_saved_est": 0.0,
                "cascade_cost_multiplier": 0.0,
            },
        }

    baseline_usd = 0.0
    baseline_tokens_float = 0.0
    baseline_latency_ms_est = 0.0
    for tier_key, calls in tier_calls.items():
        if calls <= 0:
            continue
        tier_assumption = resolved_assumptions.get(tier_key, {})
        baseline_usd += calls * _as_float(tier_assumption.get("baseline_usd_per_call"))
        baseline_tokens_float += calls * _as_float(tier_assumption.get("baseline_tokens_per_call"))
        baseline_latency_ms_est += calls * _as_float(
            tier_assumption.get("baseline_latency_ms_per_call")
        )

    realized_spend_usd = round(realized_spend_usd, 6)
    cache_savings_usd = round(cache_savings_usd, 6)
    total_latency_ms = round(total_latency_ms, 3)
    avg_latency_ms = round(total_latency_ms / latency_count, 3) if latency_count > 0 else 0.0

    baseline_usd = round(baseline_usd, 6)
    baseline_tokens_est = round(baseline_tokens_float)
    baseline_latency_ms_est = round(baseline_latency_ms_est, 3)

    usd_saved = round(max(0.0, baseline_usd - realized_spend_usd), 6)
    savings_pct = round((usd_saved / baseline_usd) * 100.0, 2) if baseline_usd > 0 else 0.0
    total_tokens = input_tokens + output_tokens
    tokens_saved_est = max(0, baseline_tokens_est - total_tokens)
    latency_ms_saved_est = round(max(0.0, baseline_latency_ms_est - total_latency_ms), 3)
    cascade_cost_multiplier = (
        round(baseline_usd / realized_spend_usd, 2) if realized_spend_usd > 0 else 0.0
    )

    return {
        "schema_version": ROI_SCHEMA_VERSION,
        "engine": "python_fallback",
        "observed": True,
        "measured": {
            "total_calls": total_calls,
            "realized_spend_usd": realized_spend_usd,
            "cache_savings_usd": cache_savings_usd,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "total_latency_ms": total_latency_ms,
            "avg_latency_ms": avg_latency_ms,
            "tier_calls": tier_calls,
            "tier_spend_usd": tier_spend_usd,
            "unmetered_tiers": unmetered_tiers,
            "unmetered_calls": unmetered_calls,
            "cost_coverage_ratio": (
                round((total_calls - unmetered_calls) / total_calls, 4)
                if total_calls > 0
                else None
            ),
            "cost_per_call_usd": (
                round(realized_spend_usd / total_calls, 6) if total_calls > 0 else None
            ),
        },
        "counterfactual_baseline": {
            "description": (
                "Derived counterfactual assuming each offloaded tier call ran on the "
                "S2b-only baseline using explicit per-call assumptions."
            ),
            "provenance": "derived_counterfactual",
            "assumptions": resolved_assumptions,
            "baseline_usd": baseline_usd,
            "baseline_tokens_est": baseline_tokens_est,
            "baseline_latency_ms_est": baseline_latency_ms_est,
        },
        "delta": {
            "provenance": "derived_counterfactual",
            "usd_saved": usd_saved,
            "savings_pct": savings_pct,
            "tokens_saved_est": tokens_saved_est,
            "latency_ms_saved_est": latency_ms_saved_est,
            "cascade_cost_multiplier": cascade_cost_multiplier,
        },
    }


def _fmt_usd(value: Any) -> str:
    return f"${_as_float(value):.4f}"


def _fmt_ms(value: Any) -> str:
    return f"{_as_float(value):.1f}ms"


def format_cascade_cost_summary(report: Mapping[str, Any], *, base_summary: str = "") -> str:
    """Format an honest plain-English summary for the 4-system cascade and ROI report."""
    lines: list[str] = []
    if base_summary.strip():
        lines.append(base_summary.strip())

    cascade = _as_mapping(report.get("cascade_telemetry"))
    roi = _as_mapping(report.get("roi"))
    tiers = _as_mapping(cascade.get("tiers"))
    reconciliation = _as_mapping(cascade.get("reconciliation"))

    s0 = _as_mapping(tiers.get("s0_blood"))
    s0_lat = _as_mapping(s0.get("latency_ms"))
    s1 = _as_mapping(tiers.get("s1_jev"))
    s1_ledger = _as_mapping(s1.get("budget_ledger"))
    s2a = _as_mapping(tiers.get("s2a_openrouter"))
    s2b = _as_mapping(tiers.get("s2b_swarm"))

    s1_model = str(s1.get("model") or "").strip() or "hosted API"
    s2a_model = str(s2a.get("model") or "").strip() or "configured model"

    lines.append("4-System Adaptive Cascade:")
    lines.append(
        "  s0_blood (local native, $0): "
        f"calls={_as_int(s0.get('calls'))}, "
        f"degraded={_as_int(s0.get('degraded_calls'))}, "
        f"smartscripts={_as_int(s0.get('smartscript_calls'))}, "
        f"latency avg={_fmt_ms(s0_lat.get('avg'))} p95={_fmt_ms(s0_lat.get('p95'))}"
    )

    s1_tokens = _as_int(s1.get("input_tokens")) + _as_int(s1.get("output_tokens"))
    s1_hit_pct = _as_float(s1.get("cache_hit_rate")) * 100.0
    s1_delta_usd = reconciliation.get("jev_receipts_vs_daily_jev_usd_delta")
    s1_delta_text = f"{_fmt_usd(s1_delta_usd)}" if s1_delta_usd is not None else "n/a"
    lines.append(
        f"  s1_jev (Hosted {s1_model} API): "
        f"calls={_as_int(s1.get('calls'))}, "
        f"tokens={s1_tokens}, "
        f"cache_hit={s1_hit_pct:.1f}%, "
        f"spend={_fmt_usd(s1.get('realized_spend_usd'))}, "
        f"ledger_delta={s1_delta_text} "
        f"(daily_jev_calls={_as_int(s1_ledger.get('committed_count'))})"
    )

    s2a_source = str(s2a.get("spend_source") or "none")
    lines.append(
        f"  s2a_openrouter (OpenRouter :floor / {s2a_model}): "
        f"calls={_as_int(s2a.get('calls'))}, "
        f"spend={_fmt_usd(s2a.get('realized_spend_usd'))}, "
        f"spend_source={s2a_source}, "
        f"cache_savings={_fmt_usd(s2a.get('cache_savings_usd'))}"
    )

    s2b_metered = bool(s2b.get("cost_metered", False))
    s2b_note = "" if s2b_metered else " (unmetered)"
    lines.append(
        "  s2b_swarm (agentic swarm): "
        f"calls={_as_int(s2b.get('calls'))}, "
        f"bus committed={_as_int(s2b.get('bus_committed'))}/"
        f"expired={_as_int(s2b.get('bus_expired'))}/"
        f"rolled_back={_as_int(s2b.get('bus_rolled_back'))}, "
        f"spend={_fmt_usd(s2b.get('realized_spend_usd'))}{s2b_note}"
    )

    db_observed = bool(reconciliation.get("budget_ledger_observed", False))
    db_error = reconciliation.get("budget_ledger_error")
    if db_error:
        db_status = f"error ({db_error})"
    elif db_observed:
        db_status = "observed (read-only)"
    else:
        db_status = "unobserved"

    if bool(reconciliation.get("dogfood_run_mirrors_daily_jev", False)):
        dogfood_note = "dogfood_run mirrors daily_jev (deduped, not double-counted)"
    else:
        dogfood_calls = _as_int(reconciliation.get("dogfood_run_committed_count"))
        dogfood_note = f"dogfood_run committed={dogfood_calls} (deduped)"

    prevented = reconciliation.get("double_counting_prevented") or []
    prevented_text = f"; prevented={', '.join(str(x) for x in prevented)}" if prevented else ""
    lines.append(f"Reconciliation: budget_ledger.db {db_status}; {dogfood_note}{prevented_text}")

    lines.append("ROI Delta (Measured vs Derived Counterfactual):")
    if not bool(roi.get("observed", False)):
        lines.append("  unobserved — no fabricated figures.")
    else:
        measured = _as_mapping(roi.get("measured"))
        baseline = _as_mapping(roi.get("counterfactual_baseline"))
        delta = _as_mapping(roi.get("delta"))
        measured_tokens = _as_int(measured.get("input_tokens")) + _as_int(
            measured.get("output_tokens")
        )
        lines.append(
            "  measured: "
            f"calls={_as_int(measured.get('total_calls'))}, "
            f"spend={_fmt_usd(measured.get('realized_spend_usd'))}, "
            f"tokens={measured_tokens}, "
            f"latency={_fmt_ms(measured.get('total_latency_ms'))}"
        )
        lines.append(
            "  counterfactual_baseline (derived S2b-only): "
            f"{_fmt_usd(baseline.get('baseline_usd'))}, "
            f"tokens_est={_as_int(baseline.get('baseline_tokens_est'))}, "
            f"latency_est={_fmt_ms(baseline.get('baseline_latency_ms_est'))}"
        )
        lines.append(
            "  delta (derived_counterfactual): "
            f"usd_saved={_fmt_usd(delta.get('usd_saved'))} "
            f"({_as_float(delta.get('savings_pct')):.1f}%), "
            f"tokens_saved_est={_as_int(delta.get('tokens_saved_est'))}, "
            f"latency_ms_saved_est={_fmt_ms(delta.get('latency_ms_saved_est'))}, "
            f"cascade_cost_multiplier={_as_float(delta.get('cascade_cost_multiplier')):.2f}x"
        )
        unmetered = measured.get("unmetered_tiers") or []
        if unmetered:
            lines.append(f"  unmetered_tiers: {', '.join(str(t) for t in unmetered)}")

    return "\n".join(lines)


def compute_s0_s1_vs_s2_savings(
    cascade_telemetry: Mapping[str, Any],
    *,
    assumptions: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, Any]:
    """Compute a pure-stdlib, zero-subprocess S0+S1 vs S2 counterfactual savings breakdown."""
    roi = compute_cascade_roi(
        cascade_telemetry,
        assumptions=assumptions,
        force_python=True,
    )
    tiers = _as_mapping(cascade_telemetry.get("tiers"))
    observed = bool(roi.get("observed", False))

    s0_s1_calls = 0
    s0_s1_spend_usd = 0.0
    s0_s1_tokens = 0
    s2_calls = 0
    s2_spend_usd = 0.0
    s2_tokens = 0

    for tier_key in ("s0_blood", "s1_jev"):
        tier = _as_mapping(tiers.get(tier_key))
        s0_s1_calls += max(0, _as_int(tier.get("calls")))
        s0_s1_spend_usd += max(0.0, _as_float(tier.get("realized_spend_usd")))
        s0_s1_tokens += max(0, _as_int(tier.get("input_tokens"))) + max(
            0, _as_int(tier.get("output_tokens"))
        )

    for tier_key in ("s2a_openrouter", "s2b_swarm"):
        tier = _as_mapping(tiers.get(tier_key))
        s2_calls += max(0, _as_int(tier.get("calls")))
        s2_spend_usd += max(0.0, _as_float(tier.get("realized_spend_usd")))
        s2_tokens += max(0, _as_int(tier.get("input_tokens"))) + max(
            0, _as_int(tier.get("output_tokens"))
        )

    baseline = _as_mapping(roi.get("counterfactual_baseline"))
    delta = _as_mapping(roi.get("delta"))
    measured = _as_mapping(roi.get("measured"))

    return {
        "observed": observed,
        "provenance": "derived_counterfactual",
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s0_s1_calls": s0_s1_calls,
        "s0_s1_spend_usd": round(s0_s1_spend_usd, 6),
        "s0_s1_tokens": s0_s1_tokens,
        "s2_calls": s2_calls,
        "s2_spend_usd": round(s2_spend_usd, 6),
        "s2_tokens": s2_tokens,
        "unmetered_calls": _as_int(measured.get("unmetered_calls")),
        "cost_per_call_usd": measured.get("cost_per_call_usd"),
        "baseline_usd": round(_as_float(baseline.get("baseline_usd")), 6),
        "usd_saved": round(_as_float(delta.get("usd_saved")), 6),
        "savings_pct": round(_as_float(delta.get("savings_pct")), 2),
        "tokens_saved_est": _as_int(delta.get("tokens_saved_est")),
        "cascade_cost_multiplier": round(_as_float(delta.get("cascade_cost_multiplier")), 2),
    }
