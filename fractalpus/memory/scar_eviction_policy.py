"""Deterministic staleness & ROI-weighted memory-cone scar eviction policy.

Pure Python 3.10+ stdlib policy that keeps memory cones sharp without ever
dropping active safety rails or P0 guardrails.

Key invariants:
1. Safety rails / critical / P0 / sev0 / blocker / fatal / guardrail entries
   are hard-retained regardless of age or hit count.
2. Staleness decays retention value monotonically with age relative to
   ``now_utc`` and ``half_life_hours``.
3. ROI signals (hit/recall/prevention counts, tokens/errors saved, severity
   rank) boost retention value; zero-hit stale entries receive a penalty.
4. Missing timestamps or malformed numeric fields fail safely (never drop
   unexpectedly).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

DEFAULT_HALF_LIFE_HOURS: float = 168.0  # 7 days
DEFAULT_STALE_AFTER_HOURS: float = 336.0  # 14 days
DEFAULT_MIN_RETENTION_SCORE: float = 0.0
DEFAULT_ZERO_HIT_STALE_PENALTY: float = 0.75

_CRITICAL_LABELS: frozenset[str] = frozenset(
    {
        "critical",
        "p0",
        "sev0",
        "blocker",
        "fatal",
        "guardrail",
        "p0-guardrail",
        "safety_rail",
        "safety-rail",
        "safety",
    }
)
_SEVERITY_WEIGHT: dict[str, float] = {
    "critical": 4.0,
    "p0": 4.0,
    "sev0": 4.0,
    "blocker": 4.0,
    "fatal": 4.0,
    "urgent": 2.5,
    "high": 2.5,
    "p1": 2.5,
    "sev1": 2.5,
    "medium": 1.25,
    "normal": 1.25,
    "moderate": 1.25,
    "p2": 1.25,
    "sev2": 1.25,
    "low": 0.4,
    "p3": 0.4,
    "sev3": 0.4,
    "info": 0.1,
}
_TIMESTAMP_KEYS: tuple[str, ...] = (
    "updated_at_utc",
    "updated_at",
    "last_recalled_at_utc",
    "last_recalled_at",
    "last_hit_at_utc",
    "last_hit_at",
    "created_at_utc",
    "created_at",
    "deposited_at_utc",
    "deposited_at",
    "timestamp_utc",
    "timestamp",
)
_HIT_KEYS: tuple[str, ...] = (
    "hit_count",
    "hits",
    "recall_count",
    "recalls",
    "prevention_count",
    "preventions",
    "reuse_count",
)
_SAVED_TOKEN_KEYS: tuple[str, ...] = (
    "tokens_saved",
    "saved_tokens",
    "estimated_tokens_saved",
)
_SAVED_ERROR_KEYS: tuple[str, ...] = (
    "errors_prevented",
    "saved_errors",
    "prevented_errors",
    "failures_prevented",
)
_SAFETY_TEXT_RE = re.compile(
    r"(?i)(?:\b(?:p0|sev0|critical\s+guardrail|safety[\s_-]*rail|hard[\s_-]*rail)\b|\[(?:p0|critical)\b)"
)


@dataclass(frozen=True)
class ScarEvictionDecision:
    """Per-entry eviction decision emitted by :func:`evaluate_scar_eviction`."""

    entry_id: str
    action: str  # "keep" | "evict"
    safety_rail: bool
    age_hours: float | None
    staleness_score: float
    roi_score: float
    retention_score: float
    reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entry_id": self.entry_id,
            "action": self.action,
            "safety_rail": self.safety_rail,
            "age_hours": self.age_hours,
            "staleness_score": self.staleness_score,
            "roi_score": self.roi_score,
            "retention_score": self.retention_score,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class ScarEvictionReport:
    """Aggregate report returned by :func:`apply_scar_eviction_policy`."""

    kept_entries: tuple[dict[str, Any], ...]
    evicted_entries: tuple[dict[str, Any], ...]
    decisions: tuple[ScarEvictionDecision, ...]
    input_count: int
    kept_count: int
    evicted_count: int
    safety_rails_retained: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_count": self.input_count,
            "kept_count": self.kept_count,
            "evicted_count": self.evicted_count,
            "safety_rails_retained": self.safety_rails_retained,
            "decisions": [decision.to_dict() for decision in self.decisions],
        }


def _parse_utc_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        try:
            num = float(raw)
            if math.isfinite(num):
                return num
        except ValueError:
            pass
        iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(iso)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    return None


def _resolve_now_ts(now_utc: datetime | float | str | None) -> float:
    parsed = _parse_utc_ts(now_utc)
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc).timestamp()


def _safe_nonneg_float(value: Any) -> tuple[float, bool]:
    """Return ``(nonneg_float, had_malformed_value)``."""
    if value is None:
        return 0.0, False
    if isinstance(value, bool):
        return 0.0, True
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0, True
    if not math.isfinite(num):
        return 0.0, True
    return max(0.0, num), False


def _entry_id(entry: Mapping[str, Any], index: int = 0) -> str:
    for key in ("record_id", "id", "key", "scope"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return f"entry-{index}"


def is_safety_rail_entry(entry: Mapping[str, Any]) -> bool:
    """Return True when an entry is a safety rail or P0/critical guardrail."""
    if entry.get("critical") is True or entry.get("safety_rail") is True:
        return True
    for key in ("severity", "priority", "level", "tier"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.strip().lower() in _CRITICAL_LABELS:
            return True
    kind = str(entry.get("kind") or "").strip().lower()
    if kind in {"guardrail", "p0_guardrail", "critical_guardrail", "safety_rail"}:
        return True
    for key in ("tags", "labels"):
        raw = entry.get(key)
        if isinstance(raw, (list, tuple, set, frozenset)):
            if any(
                isinstance(item, str) and item.strip().lower() in _CRITICAL_LABELS
                for item in raw
            ):
                return True
        elif isinstance(raw, str) and any(
            part.strip().lower() in _CRITICAL_LABELS for part in raw.split(",")
        ):
            return True
    rec_id = str(entry.get("record_id") or entry.get("id") or "").strip().lower()
    if rec_id.startswith(("p0-", "p0:", "critical-", "critical:", "safety-")):
        return True
    for key in ("summary", "reason", "title", "note", "text", "raw_line"):
        val = entry.get(key)
        if isinstance(val, str) and _SAFETY_TEXT_RE.search(val):
            return True
    return False


def _extract_severity_weight(entry: Mapping[str, Any]) -> float:
    best = _SEVERITY_WEIGHT["normal"]
    found = False
    for key in ("severity", "priority", "level", "tier"):
        raw = entry.get(key)
        if isinstance(raw, str):
            norm = raw.strip().lower()
            if norm in _SEVERITY_WEIGHT:
                val = _SEVERITY_WEIGHT[norm]
                best = val if not found else max(best, val)
                found = True
    return best


def _extract_latest_timestamp(entry: Mapping[str, Any]) -> float | None:
    timestamps: list[float] = []
    for key in _TIMESTAMP_KEYS:
        ts = _parse_utc_ts(entry.get(key))
        if ts is not None:
            timestamps.append(ts)
    return max(timestamps) if timestamps else None


def _extract_metric(entry: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[float, bool]:
    total = 0.0
    malformed = False
    for key in keys:
        if key in entry and entry[key] is not None:
            val, bad = _safe_nonneg_float(entry[key])
            if bad:
                malformed = True
            else:
                total = max(total, val)
    return total, malformed


def evaluate_scar_eviction(
    entry: Mapping[str, Any],
    *,
    now_utc: datetime | float | str | None = None,
    half_life_hours: float = DEFAULT_HALF_LIFE_HOURS,
    stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS,
    min_retention_score: float = DEFAULT_MIN_RETENTION_SCORE,
    zero_hit_stale_penalty: float = DEFAULT_ZERO_HIT_STALE_PENALTY,
    index: int = 0,
) -> ScarEvictionDecision:
    """Evaluate a single memory-cone entry under the staleness/ROI policy."""
    eid = _entry_id(entry, index=index)
    safety_rail = is_safety_rail_entry(entry)
    now_ts = _resolve_now_ts(now_utc)
    ts = _extract_latest_timestamp(entry)

    hits, bad_hits = _extract_metric(entry, _HIT_KEYS)
    tokens_saved, bad_tokens = _extract_metric(entry, _SAVED_TOKEN_KEYS)
    errors_prevented, bad_errors = _extract_metric(entry, _SAVED_ERROR_KEYS)
    sev_weight = _extract_severity_weight(entry)
    malformed = bad_hits or bad_tokens or bad_errors

    hl = half_life_hours if (math.isfinite(half_life_hours) and half_life_hours > 0.0) else DEFAULT_HALF_LIFE_HOURS
    stale_after = (
        stale_after_hours
        if (math.isfinite(stale_after_hours) and stale_after_hours >= 0.0)
        else DEFAULT_STALE_AFTER_HOURS
    )
    penalty_weight = (
        zero_hit_stale_penalty
        if (math.isfinite(zero_hit_stale_penalty) and zero_hit_stale_penalty >= 0.0)
        else DEFAULT_ZERO_HIT_STALE_PENALTY
    )

    roi_score = (
        sev_weight
        + math.log1p(hits) * 0.85
        + math.log1p(tokens_saved / 250.0) * 0.5
        + math.log1p(errors_prevented) * 1.1
    )

    reasons: list[str] = []
    if entry.get("ttl_expired") is True and not safety_rail:
        return ScarEvictionDecision(
            entry_id=eid,
            action="evict",
            safety_rail=False,
            age_hours=None if ts is None else round(max(0.0, (now_ts - ts) / 3600.0), 4),
            staleness_score=1.0,
            roi_score=round(roi_score, 6),
            retention_score=0.0,
            reason_codes=("ttl_expired",),
        )
    if ts is None:
        age_hours: float | None = None
        staleness_score = 0.0
        retention_score = round(roi_score, 6)
        reasons.append("missing_timestamp")
        if safety_rail:
            reasons.append("safety_rail_protected")
        if malformed:
            reasons.append("malformed_numeric_field")
        return ScarEvictionDecision(
            entry_id=eid,
            action="keep",
            safety_rail=safety_rail,
            age_hours=age_hours,
            staleness_score=0.0,
            roi_score=round(roi_score, 6),
            retention_score=retention_score,
            reason_codes=tuple(reasons),
        )

    age_hours = max(0.0, (now_ts - ts) / 3600.0)
    decay = math.pow(0.5, age_hours / hl)
    staleness_score = 1.0 - decay
    is_stale = age_hours >= stale_after

    penalty = penalty_weight if (is_stale and hits <= 0.0 and errors_prevented <= 0.0) else 0.0
    retention_score = (roi_score * decay) - penalty

    if safety_rail:
        reasons.append("safety_rail_protected")
        action = "keep"
    elif malformed:
        reasons.append("malformed_numeric_field")
        action = "keep"
    elif is_stale and hits <= 0.0 and errors_prevented <= 0.0:
        reasons.append("stale_zero_hit")
        if retention_score < min_retention_score:
            reasons.append("below_retention_threshold")
            action = "evict"
        else:
            reasons.append("retained_by_severity")
            action = "keep"
    elif retention_score < min_retention_score:
        reasons.append("below_retention_threshold")
        action = "evict"
    else:
        reasons.append("retained_by_roi" if (hits > 0.0 or errors_prevented > 0.0) else "within_freshness_window")
        action = "keep"

    return ScarEvictionDecision(
        entry_id=eid,
        action=action,
        safety_rail=safety_rail,
        age_hours=round(age_hours, 4),
        staleness_score=round(staleness_score, 6),
        roi_score=round(roi_score, 6),
        retention_score=round(retention_score, 6),
        reason_codes=tuple(reasons),
    )


def apply_scar_eviction_policy(
    entries: Sequence[Mapping[str, Any]],
    *,
    now_utc: datetime | float | str | None = None,
    half_life_hours: float = DEFAULT_HALF_LIFE_HOURS,
    stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS,
    min_retention_score: float = DEFAULT_MIN_RETENTION_SCORE,
    zero_hit_stale_penalty: float = DEFAULT_ZERO_HIT_STALE_PENALTY,
) -> ScarEvictionReport:
    """Apply staleness/ROI eviction policy to a sequence of memory-cone entries."""
    kept: list[dict[str, Any]] = []
    evicted: list[dict[str, Any]] = []
    decisions: list[ScarEvictionDecision] = []
    safety_rails_retained = 0

    for idx, entry in enumerate(entries):
        decision = evaluate_scar_eviction(
            entry,
            now_utc=now_utc,
            half_life_hours=half_life_hours,
            stale_after_hours=stale_after_hours,
            min_retention_score=min_retention_score,
            zero_hit_stale_penalty=zero_hit_stale_penalty,
            index=idx,
        )
        decisions.append(decision)
        if decision.action == "evict":
            evicted.append(dict(entry))
        else:
            kept.append(dict(entry))
            if decision.safety_rail:
                safety_rails_retained += 1

    return ScarEvictionReport(
        kept_entries=tuple(kept),
        evicted_entries=tuple(evicted),
        decisions=tuple(decisions),
        input_count=len(entries),
        kept_count=len(kept),
        evicted_count=len(evicted),
        safety_rails_retained=safety_rails_retained,
    )


def route_role_task_scars(
    living_issue_sections: Sequence[Mapping[str, Any] | str] = (),
    scars: Sequence[Mapping[str, Any]] = (),
    *,
    role_id: str = "",
    task_family: str = "",
    owned_globs: Sequence[str] = (),
    max_chars: int = 600,
    now_utc: datetime | float | str | None = None,
) -> Any:
    """Delegate selective role/task context routing to ``role_task_context_router``."""
    from fractalpus.memory.role_task_context_router import route_role_task_context

    return route_role_task_context(
        living_issue_sections,
        scars,
        role_id=role_id,
        task_family=task_family,
        owned_globs=owned_globs,
        max_chars=max_chars,
        now_utc=now_utc,
    )


__all__ = [
    "DEFAULT_HALF_LIFE_HOURS",
    "DEFAULT_MIN_RETENTION_SCORE",
    "DEFAULT_STALE_AFTER_HOURS",
    "DEFAULT_ZERO_HIT_STALE_PENALTY",
    "ScarEvictionDecision",
    "ScarEvictionReport",
    "apply_scar_eviction_policy",
    "evaluate_scar_eviction",
    "is_safety_rail_entry",
    "route_role_task_scars",
]
