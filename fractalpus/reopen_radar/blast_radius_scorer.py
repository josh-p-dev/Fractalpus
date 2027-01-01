"""Deterministic blast-radius scorer for Reopen Radar unlock receipts.

Scores reopen triggers and regression signals across severity, recurrence,
affected subsystem/module sensitivity, safety-rail / regression-test-gap
amplifiers, and recency decay. Pure stdlib, zero external dependencies,
fails safely on malformed or missing fields without fabricating timestamps.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

DEFAULT_HALF_LIFE_SECONDS = 7.0 * 86400.0
_MIN_RECENCY_DECAY = 0.35

_SEVERITY_WEIGHTS: dict[str, float] = {
    "p0": 35.0,
    "sev0": 35.0,
    "critical": 35.0,
    "blocker": 35.0,
    "p1": 24.0,
    "sev1": 24.0,
    "high": 24.0,
    "major": 24.0,
    "p2": 14.0,
    "sev2": 14.0,
    "medium": 14.0,
    "moderate": 14.0,
    "normal": 14.0,
    "p3": 6.0,
    "sev3": 6.0,
    "low": 6.0,
    "minor": 6.0,
    "trivial": 6.0,
}

_CRITICAL_SUBSYSTEM_TOKENS: frozenset[str] = frozenset(
    {
        "security",
        "safety",
        "auth",
        "secret",
        "secrets",
        "firewall",
        "bus",
        "autopilot",
        "merge_train",
        "merge",
        "hooks",
        "hook",
        "core",
        "release",
        "reopen_radar",
        "radar",
        "config",
    }
)


def _parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string; return ``None`` if invalid."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_int(value: Any, default: int = 1) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(0, parsed)


def _safe_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed < 0.0:
        return None
    return parsed


def _safe_str_tuple(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [part.strip() for part in value.replace(";", ",").split(",")]
        return tuple(item for item in items if item)
    if isinstance(value, (list, tuple, set, frozenset)):
        out: list[str] = []
        for entry in value:
            text = str(entry).strip() if entry is not None else ""
            if text:
                out.append(text)
        return tuple(out)
    return ()


def _safe_bool_opt(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"true", "1", "yes"}:
            return True
        if low in {"false", "0", "no"}:
            return False
    return None


@dataclass(frozen=True)
class BlastRadiusInput:
    """Normalized input describing a reopen trigger or regression signal."""

    identifier: str = ""
    hypothesis_id: str = ""
    recurrence_count: int = 1
    subsystems: tuple[str, ...] = ()
    modules: tuple[str, ...] = ()
    severity: str = ""
    age_seconds: float | None = None
    timestamp_utc: str | None = None
    has_regression_test: bool | None = None
    safety_rail_touched: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "identifier": self.identifier,
            "hypothesis_id": self.hypothesis_id,
            "recurrence_count": self.recurrence_count,
            "subsystems": list(self.subsystems),
            "modules": list(self.modules),
            "severity": self.severity,
            "age_seconds": self.age_seconds,
            "timestamp_utc": self.timestamp_utc,
            "has_regression_test": self.has_regression_test,
            "safety_rail_touched": self.safety_rail_touched,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_any(cls, raw: Any) -> BlastRadiusInput:
        """Coerce a ``BlastRadiusInput``, receipt object, or mapping safely."""
        if isinstance(raw, cls):
            return raw

        data: Mapping[str, Any]
        if isinstance(raw, Mapping):
            data = raw
        elif hasattr(raw, "to_dict") and callable(raw.to_dict):
            maybe = raw.to_dict()
            data = maybe if isinstance(maybe, Mapping) else {}
        else:
            return cls()

        identifier = str(
            data.get("identifier")
            or data.get("receipt_id")
            or data.get("fingerprint")
            or data.get("hypothesis_id")
            or ""
        ).strip()
        hypothesis_id = str(data.get("hypothesis_id") or "").strip()

        recurrence_raw = (
            data.get("recurrence_count")
            if "recurrence_count" in data
            else data.get("repeat_count", 1)
        )
        recurrence_count = _safe_int(recurrence_raw, default=1)

        subsystems = _safe_str_tuple(data.get("subsystems") or data.get("subsystem"))
        modules = _safe_str_tuple(data.get("modules") or data.get("module"))

        severity = str(data.get("severity") or data.get("priority") or "").strip()

        age_seconds = _safe_float(
            data.get("age_seconds")
            if "age_seconds" in data
            else data.get("signal_age_seconds")
        )
        raw_ts = (
            data.get("timestamp_utc")
            or data.get("evaluated_at_utc")
            or data.get("observed_at_utc")
        )
        timestamp_utc = str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else None

        has_regression_test = _safe_bool_opt(data.get("has_regression_test"))
        safety_rail_touched = bool(_safe_bool_opt(data.get("safety_rail_touched")) or False)

        raw_meta = data.get("metadata")
        metadata = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}

        return cls(
            identifier=identifier,
            hypothesis_id=hypothesis_id,
            recurrence_count=recurrence_count,
            subsystems=subsystems,
            modules=modules,
            severity=severity,
            age_seconds=age_seconds,
            timestamp_utc=timestamp_utc,
            has_regression_test=has_regression_test,
            safety_rail_touched=safety_rail_touched,
            metadata=metadata,
        )


@dataclass(frozen=True)
class BlastRadiusScore:
    """Deterministic blast-radius evaluation output."""

    score: float
    priority_band: str
    reason_codes: tuple[str, ...]
    should_block_merge: bool
    recommendation: str
    components: dict[str, float]
    identifier: str = ""
    hypothesis_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "priority_band": self.priority_band,
            "reason_codes": list(self.reason_codes),
            "should_block_merge": self.should_block_merge,
            "recommendation": self.recommendation,
            "components": dict(self.components),
            "identifier": self.identifier,
            "hypothesis_id": self.hypothesis_id,
        }


def _priority_band_for(score: float) -> str:
    if score >= 75.0:
        return "critical"
    if score >= 50.0:
        return "high"
    if score >= 25.0:
        return "medium"
    return "low"


def _recommendation_for(priority_band: str, should_block_merge: bool) -> str:
    if should_block_merge:
        return "Block merge and triage immediately with a targeted regression test."
    if priority_band == "high":
        return "Prioritize remediation in the current wave before promoting downstream changes."
    if priority_band == "medium":
        return "Schedule remediation with telemetry monitoring."
    return "Track as low-priority follow-up."


def _subsystem_score(subsystems: tuple[str, ...], modules: tuple[str, ...]) -> tuple[float, tuple[str, ...]]:
    unique_targets = {item.lower() for item in (*subsystems, *modules) if item.strip()}
    if not unique_targets:
        return 0.0, ()

    reasons: list[str] = []
    fan_in_score = min(10.0, 2.5 * len(unique_targets))
    critical_hits = 0
    for target in unique_targets:
        parts = target.replace("/", "_").replace(".", "_").replace("-", "_").split("_")
        if target in _CRITICAL_SUBSYSTEM_TOKENS or any(p in _CRITICAL_SUBSYSTEM_TOKENS for p in parts):
            critical_hits += 1

    critical_score = min(15.0, 7.5 * critical_hits)
    if critical_hits:
        reasons.append("critical_subsystem_impacted")
    if len(unique_targets) >= 3:
        reasons.append("wide_module_fan_in")

    return min(25.0, fan_in_score + critical_score), tuple(reasons)


def _recency_multiplier(
    item: BlastRadiusInput,
    *,
    now_utc: str | None,
    half_life_seconds: float,
) -> tuple[float, str | None]:
    if not math.isfinite(half_life_seconds) or half_life_seconds <= 0.0:
        half_life_seconds = DEFAULT_HALF_LIFE_SECONDS

    age: float | None = item.age_seconds
    if age is None and item.timestamp_utc is not None:
        ts_dt = _parse_iso_utc(item.timestamp_utc)
        now_dt = _parse_iso_utc(now_utc) if now_utc is not None else None
        if ts_dt is not None and now_dt is not None:
            age = max(0.0, (now_dt - ts_dt).total_seconds())
        else:
            return 1.0, "recency_unknown"

    if age is None or not math.isfinite(age) or age < 0.0:
        return 1.0, "recency_unknown"

    decay = 0.5 ** (age / half_life_seconds)
    clamped = max(_MIN_RECENCY_DECAY, min(1.0, decay))
    if clamped < 0.6:
        return clamped, "stale_signal_decayed"
    return clamped, None


def score_blast_radius(
    item: BlastRadiusInput | Mapping[str, Any] | Any,
    *,
    now_utc: str | None = None,
    half_life_seconds: float = DEFAULT_HALF_LIFE_SECONDS,
) -> BlastRadiusScore:
    """Compute a deterministic blast-radius score in ``[0.0, 100.0]``."""
    inp = BlastRadiusInput.from_any(item)
    reasons: list[str] = []

    sev_key = inp.severity.strip().lower()
    if sev_key in _SEVERITY_WEIGHTS:
        severity_score = _SEVERITY_WEIGHTS[sev_key]
        if severity_score >= 35.0:
            reasons.append("high_severity_p0")
        elif severity_score >= 24.0:
            reasons.append("elevated_severity_p1")
    else:
        severity_score = 10.0
        reasons.append("severity_defaulted")

    recurrence_score = min(25.0, 6.0 * math.log2(1 + max(0, inp.recurrence_count)))
    if inp.recurrence_count >= 3:
        reasons.append("recurring_regression")

    sub_score, sub_reasons = _subsystem_score(inp.subsystems, inp.modules)
    reasons.extend(sub_reasons)

    amplifier_score = 0.0
    if inp.safety_rail_touched:
        amplifier_score += 10.0
        reasons.append("safety_rail_touched")
    if inp.has_regression_test is False:
        amplifier_score += 5.0
        reasons.append("missing_regression_test")
    amplifier_score = min(15.0, amplifier_score)

    raw_total = severity_score + recurrence_score + sub_score + amplifier_score
    decay, decay_reason = _recency_multiplier(
        inp,
        now_utc=now_utc,
        half_life_seconds=half_life_seconds,
    )
    if decay_reason:
        reasons.append(decay_reason)

    final_score = round(max(0.0, min(100.0, raw_total * decay)), 2)
    priority_band = _priority_band_for(final_score)
    should_block_merge = priority_band == "critical" or (
        inp.safety_rail_touched and final_score >= 50.0
    )
    if should_block_merge:
        reasons.append("merge_block_recommended")

    components = {
        "severity": round(severity_score, 2),
        "recurrence": round(recurrence_score, 2),
        "subsystem": round(sub_score, 2),
        "amplifier": round(amplifier_score, 2),
        "recency_multiplier": round(decay, 4),
    }

    return BlastRadiusScore(
        score=final_score,
        priority_band=priority_band,
        reason_codes=tuple(dict.fromkeys(reasons)),
        should_block_merge=should_block_merge,
        recommendation=_recommendation_for(priority_band, should_block_merge),
        components=components,
        identifier=inp.identifier,
        hypothesis_id=inp.hypothesis_id,
    )


def rank_unlock_receipts(
    receipts: Iterable[BlastRadiusInput | Mapping[str, Any] | Any],
    *,
    now_utc: str | None = None,
    half_life_seconds: float = DEFAULT_HALF_LIFE_SECONDS,
) -> tuple[BlastRadiusScore, ...]:
    """Score and sort unlock receipts from highest blast radius to lowest."""
    scored = [
        score_blast_radius(
            entry,
            now_utc=now_utc,
            half_life_seconds=half_life_seconds,
        )
        for entry in (receipts or ())
    ]
    scored.sort(key=lambda s: (-s.score, s.identifier, s.hypothesis_id))
    return tuple(scored)


__all__ = [
    "DEFAULT_HALF_LIFE_SECONDS",
    "BlastRadiusInput",
    "BlastRadiusScore",
    "rank_unlock_receipts",
    "score_blast_radius",
]
