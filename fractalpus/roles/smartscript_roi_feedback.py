"""Real SmartScript ROI feedback cell for specialist role evolution.

Pure Python 3.10+ stdlib module that reads reconciled per-SmartScript outcomes
from ``fractalpus.smartscripts.ledger_bridge.summarize_capability_ledger`` and
produces deterministic, Honesty-Ladder-compliant ROI rankings and bounded
markdown recommendation snippets.
"""

from __future__ import annotations

import math
import pathlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.smartscripts.ledger_bridge import summarize_capability_ledger

__all__ = [
    "SmartScriptRoiMetric",
    "compute_smartscript_roi_metrics",
    "render_roi_smartscript_recommendations",
]


def _safe_nonneg_int(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, parsed)


def _safe_nonneg_float(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(parsed):
        return 0.0
    return max(0.0, parsed)


def _compute_roi_score(
    *,
    invoked: int,
    effective: int,
    verified: int,
    saved_tokens: int,
    saved_ms: float,
) -> float:
    """Compute a deterministic composite ROI score from real ledger evidence.

    Returns ``0.0`` whenever ``invoked == 0`` or ``effective == 0``.
    """
    if invoked <= 0 or effective <= 0:
        return 0.0

    effective_rate = min(1.0, effective / invoked)
    verified_rate = min(1.0, verified / invoked)
    reliability = 0.65 * effective_rate + 0.35 * verified_rate

    token_bonus = math.log1p(max(0, saved_tokens))
    latency_bonus = math.log1p(max(0.0, saved_ms) / 100.0)
    savings_multiplier = 1.0 + 0.10 * token_bonus + 0.08 * latency_bonus

    penalty = (effective_rate / 0.5) if effective_rate < 0.5 else 1.0
    return round(reliability * savings_multiplier * penalty, 6)


@dataclass(frozen=True)
class SmartScriptRoiMetric:
    """Frozen per-SmartScript ROI summary derived from real ledger evidence."""

    skill_id: str
    invoked: int
    effective: int
    verified: int
    effective_rate: float
    saved_tokens: int
    saved_ms: float
    saved_usd: float
    roi_score: float
    savings_basis: str = "unmeasured"

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "invoked": self.invoked,
            "effective": self.effective,
            "verified": self.verified,
            "effective_rate": self.effective_rate,
            "saved_tokens": self.saved_tokens,
            "saved_ms": self.saved_ms,
            "saved_usd": self.saved_usd,
            "roi_score": self.roi_score,
            "savings_basis": self.savings_basis,
        }


def compute_smartscript_roi_metrics(
    repo_root: pathlib.Path | str,
    *,
    ledger_path: pathlib.Path | str | None = None,
    receipts_path: pathlib.Path | str | None = None,
    min_invocations: int = 1,
    min_effective_rate: float = 0.5,
    top_n: int | None = 5,
) -> dict[str, Any]:
    """Compute ranked SmartScript ROI metrics from the capability ledger.

    Follows the Honesty Ladder strictly: when no skill has ``invoked > 0``,
    returns empty lists with ``has_evidence=False`` and zero fabricated values.
    """
    summary = summarize_capability_ledger(
        repo_root,
        ledger_path=ledger_path,
        receipts_path=receipts_path,
    )
    per_skill = summary.get("per_skill")
    if not isinstance(per_skill, Mapping) or not per_skill:
        return {
            "has_evidence": False,
            "total_skills_scored": 0,
            "metrics": [],
            "recommended_smartscripts": [],
        }

    metrics: list[SmartScriptRoiMetric] = []
    for raw_skill_id, raw_bucket in per_skill.items():
        skill_id = str(raw_skill_id or "").strip()
        if not skill_id or not isinstance(raw_bucket, Mapping):
            continue
        invoked = _safe_nonneg_int(raw_bucket.get("invoked"))
        if invoked <= 0:
            continue
        effective = _safe_nonneg_int(raw_bucket.get("effective"))
        verified = _safe_nonneg_int(raw_bucket.get("verified"))
        effective_rate = round(effective / invoked, 6)
        saved_tokens = _safe_nonneg_int(raw_bucket.get("tokens_saved"))
        saved_ms = round(_safe_nonneg_float(raw_bucket.get("ms_saved")), 2)
        saved_usd = round(_safe_nonneg_float(raw_bucket.get("usd_saved")), 6)
        raw_basis = str(raw_bucket.get("savings_basis") or "").strip().lower()
        if not raw_basis:
            raw_basis = "unmeasured" if (saved_tokens == 0 and saved_ms == 0.0) else "estimated"
        roi_score = _compute_roi_score(
            invoked=invoked,
            effective=effective,
            verified=verified,
            saved_tokens=saved_tokens,
            saved_ms=saved_ms,
        )
        metrics.append(
            SmartScriptRoiMetric(
                skill_id=skill_id,
                invoked=invoked,
                effective=effective,
                verified=verified,
                effective_rate=effective_rate,
                saved_tokens=saved_tokens,
                saved_ms=saved_ms,
                saved_usd=saved_usd,
                roi_score=roi_score,
                savings_basis=raw_basis,
            )
        )

    if not metrics:
        return {
            "has_evidence": False,
            "total_skills_scored": 0,
            "metrics": [],
            "recommended_smartscripts": [],
        }

    metrics.sort(
        key=lambda m: (
            -m.roi_score,
            -m.effective_rate,
            -m.saved_tokens,
            -m.saved_ms,
            m.skill_id,
        )
    )

    eff_min_invocations = max(1, int(min_invocations))
    eff_min_rate = float(min_effective_rate)
    recommended = [
        m
        for m in metrics
        if m.invoked >= eff_min_invocations
        and m.effective >= 1
        and m.verified >= 1
        and m.effective_rate >= eff_min_rate
        and m.roi_score > 0.0
    ]
    if top_n is not None and top_n > 0:
        recommended = recommended[: int(top_n)]

    return {
        "has_evidence": True,
        "total_skills_scored": len(metrics),
        "metrics": [m.to_dict() for m in metrics],
        "recommended_smartscripts": [m.to_dict() for m in recommended],
    }


def render_roi_smartscript_recommendations(
    recommendations: Sequence[Mapping[str, Any]],
    *,
    max_chars: int = 400,
) -> str:
    """Render a bounded markdown snippet of proven high-ROI SmartScripts.

    Returns ``""`` when ``recommendations`` is empty or ``max_chars <= 0``.
    """
    if not recommendations or max_chars <= 0:
        return ""

    header = "### Proven High-ROI SmartScripts"
    lines: list[str] = [header]
    used_chars = len(header)

    for item in recommendations:
        if not isinstance(item, Mapping):
            continue
        if item.get("quarantined") is True:
            continue
        if "verified" in item and _safe_nonneg_int(item.get("verified")) <= 0:
            continue
        skill_id = str(item.get("skill_id") or "").strip()
        if not skill_id:
            continue
        effective_rate = _safe_nonneg_float(item.get("effective_rate"))
        saved_tokens = _safe_nonneg_int(item.get("saved_tokens"))
        saved_ms = _safe_nonneg_float(item.get("saved_ms"))
        roi_score = _safe_nonneg_float(item.get("roi_score"))
        savings_basis = str(item.get("savings_basis") or "").strip().lower()
        if savings_basis == "unmeasured" or (saved_tokens == 0 and saved_ms == 0.0):
            savings_text = "savings=unmeasured"
        else:
            savings_text = f"saved={saved_tokens}tok/{saved_ms:.0f}ms"
        bullet = (
            f"- `{skill_id}`: eff={effective_rate:.0%}, "
            f"{savings_text}, roi={roi_score:.2f}"
        )
        candidate_len = used_chars + 1 + len(bullet)
        if candidate_len > max_chars:
            if len(lines) == 1:
                return f"{header}\n{bullet}"[:max_chars].rstrip()
            break
        lines.append(bullet)
        used_chars = candidate_len

    if len(lines) == 1:
        return ""
    return "\n".join(lines)
