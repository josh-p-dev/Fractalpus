"""Append-only, secret-redacted telemetry logger for Sovereign Executive substrates.

Pure Python 3.10+ stdlib. Writes strictly to local `.ops/runtime/harness_telemetry.jsonl`
by default and redacts secrets/tokens/local user paths before persistence.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import threading
from typing import Any, Literal

from fractalpus.sovereign.yin_yang_portal import (
    REDACTED_SECRET_TOKEN,
    redact_egress_payload,
)

HarnessTelemetryEventType = Literal[
    "probe",
    "dispatch_attempt",
    "dispatch_success",
    "dispatch_failure",
    "failover",
    "circuit_open",
    "circuit_half_open",
    "circuit_closed",
    "handoff_verified",
]

VALID_TELEMETRY_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "probe",
        "dispatch_attempt",
        "dispatch_success",
        "dispatch_failure",
        "failover",
        "circuit_open",
        "circuit_half_open",
        "circuit_closed",
        "handoff_verified",
    }
)

DEFAULT_TELEMETRY_REL_PATH = Path(".ops") / "runtime" / "harness_telemetry.jsonl"

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
    "authorization",
    "credential",
    "private_key",
)


def utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).isoformat()


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower().replace("-", "_")
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_egress_payload(value).redacted_text
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = REDACTED_SECRET_TOKEN
            else:
                sanitized[key_str] = _redact_value(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact_egress_payload(str(value)).redacted_text


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 3)
    rank = (pct / 100.0) * (len(sorted_values) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return round(sorted_values[low], 3)
    weight = rank - low
    return round(sorted_values[low] * (1.0 - weight) + sorted_values[high] * weight, 3)


@dataclass(frozen=True, slots=True)
class HarnessTelemetryEvent:
    """Structured telemetry event emitted by the Sovereign Executive Runtime."""

    event_type: HarnessTelemetryEventType
    substrate_id: str
    timestamp_utc: str
    latency_ms: float
    ok: bool
    reason: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.event_type not in VALID_TELEMETRY_EVENT_TYPES:
            raise ValueError(
                f"Unsupported event_type {self.event_type!r}; "
                f"expected one of {sorted(VALID_TELEMETRY_EVENT_TYPES)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "substrate_id": self.substrate_id,
            "timestamp_utc": self.timestamp_utc,
            "latency_ms": float(self.latency_ms),
            "ok": bool(self.ok),
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HarnessTelemetryEvent:
        raw_meta = data.get("metadata")
        meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        return cls(
            event_type=str(data["event_type"]),  # type: ignore[arg-type]
            substrate_id=str(data["substrate_id"]),
            timestamp_utc=str(data.get("timestamp_utc") or ""),
            latency_ms=float(data.get("latency_ms", 0.0)),
            ok=bool(data.get("ok", False)),
            reason=str(data.get("reason") or ""),
            metadata=meta,
        )


class HarnessTelemetryLogger:
    """Thread-safe, append-only JSONL logger with automatic secret redaction."""

    def __init__(
        self,
        path: Path | None = None,
        *,
        repo_root: Path | None = None,
    ) -> None:
        if path is not None:
            self._path = Path(path)
        else:
            root = Path(repo_root) if repo_root is not None else Path.cwd()
            self._path = root / DEFAULT_TELEMETRY_REL_PATH
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path

    def _sanitize_event(self, event: HarnessTelemetryEvent) -> HarnessTelemetryEvent:
        redacted_reason = redact_egress_payload(event.reason).redacted_text
        redacted_meta = _redact_value(dict(event.metadata))
        return HarnessTelemetryEvent(
            event_type=event.event_type,
            substrate_id=event.substrate_id,
            timestamp_utc=event.timestamp_utc or utc_now_iso(),
            latency_ms=float(event.latency_ms),
            ok=bool(event.ok),
            reason=redacted_reason,
            metadata=redacted_meta if isinstance(redacted_meta, dict) else {},
        )

    def record(self, event: HarnessTelemetryEvent) -> HarnessTelemetryEvent:
        """Redact and append a telemetry event to the JSONL log."""
        safe_event = self._sanitize_event(event)
        line = json.dumps(safe_event.to_dict(), sort_keys=True, ensure_ascii=True)
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return safe_event

    def read_events(self, limit: int | None = None) -> list[HarnessTelemetryEvent]:
        """Read telemetry events from the JSONL log (optionally last `limit` events)."""
        with self._lock:
            if not self._path.is_file():
                return []
            raw_lines = self._path.read_text(encoding="utf-8").splitlines()
        events: list[HarnessTelemetryEvent] = []
        for raw in raw_lines:
            stripped = raw.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, Mapping):
                try:
                    events.append(HarnessTelemetryEvent.from_dict(parsed))
                except (KeyError, TypeError, ValueError):
                    continue
        if limit is not None and limit >= 0:
            return events[-limit:] if limit > 0 else []
        return events

    def summarize(self) -> dict[str, Any]:
        """Compute aggregate telemetry metrics across all recorded events."""
        events = self.read_events()
        total = len(events)
        by_substrate: dict[str, dict[str, int]] = {}
        failover_count = 0
        circuit_trips = 0
        ok_count = 0
        latencies: list[float] = []

        for ev in events:
            bucket = by_substrate.setdefault(
                ev.substrate_id,
                {
                    "events": 0,
                    "successes": 0,
                    "failures": 0,
                    "failovers": 0,
                    "circuit_trips": 0,
                },
            )
            bucket["events"] += 1
            if ev.ok:
                ok_count += 1
                bucket["successes"] += 1
            else:
                bucket["failures"] += 1
            if ev.event_type == "failover":
                failover_count += 1
                bucket["failovers"] += 1
            if ev.event_type == "circuit_open":
                circuit_trips += 1
                bucket["circuit_trips"] += 1
            if math.isfinite(ev.latency_ms) and ev.latency_ms >= 0.0:
                latencies.append(ev.latency_ms)

        latencies.sort()
        success_rate = round(ok_count / total, 4) if total > 0 else 0.0
        return {
            "total_events": total,
            "by_substrate": by_substrate,
            "failover_count": failover_count,
            "circuit_trips": circuit_trips,
            "success_rate": success_rate,
            "p50_latency_ms": _percentile(latencies, 50.0),
            "p95_latency_ms": _percentile(latencies, 95.0),
        }


__all__ = [
    "DEFAULT_TELEMETRY_REL_PATH",
    "HarnessTelemetryEvent",
    "HarnessTelemetryEventType",
    "HarnessTelemetryLogger",
    "VALID_TELEMETRY_EVENT_TYPES",
    "utc_now_iso",
]
