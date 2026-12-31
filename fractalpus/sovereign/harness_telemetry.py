"""Append-only, secret-redacted telemetry logger for Sovereign Executive substrates.

Pure Python 3.10+ stdlib. Writes strictly to local `.ops/runtime/harness_telemetry.jsonl`
by default and redacts secrets/tokens/local user paths before persistence.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fractalpus.sovereign.yin_yang_portal import (
    REDACTED_SECRET_TOKEN,
    redact_egress_payload,
)

NORMALIZED_TELEMETRY_SCHEMA_VERSION = "CrossHarnessTelemetryReceiptV1"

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
    "parity_gate",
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
        "parity_gate",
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
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else 0.0
    if isinstance(value, int) or value is None:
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
            latency_ms=max(0.0, _coerce_float(data.get("latency_ms", 0.0), 0.0)),
            ok=bool(data.get("ok", False)),
            reason=str(data.get("reason") or ""),
            metadata=meta,
        )


_HARNESS_ID_ALIASES: dict[str, str] = {
    "ag": "antigravity",
    "antigravity": "antigravity",
    "codex": "codex_cli",
    "codex_cli": "codex_cli",
    "claude": "claude_code",
    "claude_code": "claude_code",
    "standalone": "sovereign_standalone",
    "sovereign": "sovereign_standalone",
    "sovereign_standalone": "sovereign_standalone",
}


def canonicalize_harness_id(raw_harness: str) -> str:
    """Map common harness aliases to their canonical snake_case harness_id."""
    cleaned = str(raw_harness).strip().lower().replace("-", "_").replace(" ", "_")
    if not cleaned:
        return "sovereign_standalone"
    return _HARNESS_ID_ALIASES.get(cleaned, cleaned)


def _coerce_float(value: Any, default: float = 0.0) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _normalize_event_type(raw_event: Any, *, ok: bool) -> HarnessTelemetryEventType:
    if isinstance(raw_event, str):
        cleaned = raw_event.strip().lower().replace("-", "_").replace(" ", "_")
        if cleaned in VALID_TELEMETRY_EVENT_TYPES:
            return cleaned  # type: ignore[return-value]
        if "parity" in cleaned:
            return "parity_gate"
        if cleaned in {"health", "ping", "session_start", "sessionstart"}:
            return "probe"
        if cleaned in {"attempt", "start", "dispatch", "pre_tool_use", "pretooluse"}:
            return "dispatch_attempt"
        if cleaned in {"success", "complete", "completed", "post_tool_use", "posttooluse", "stop"}:
            return "dispatch_success" if ok else "dispatch_failure"
        if cleaned in {"error", "fail", "failed", "failure", "exception"}:
            return "dispatch_failure"
        if cleaned in {"fallback", "failover"}:
            return "failover"
        if cleaned in {"handoff", "handoff_verified"}:
            return "handoff_verified"
    return "dispatch_success" if ok else "dispatch_failure"


@dataclass(frozen=True, slots=True)
class NormalizedHarnessTelemetryRecord:
    """Cross-harness normalized, redacted, and SHA-256-sealed telemetry record."""

    harness_id: str
    event_type: HarnessTelemetryEventType
    timestamp_utc: str
    latency_ms: float
    ok: bool
    reason: str
    metadata: Mapping[str, Any]
    source_format: str
    receipt_sha256: str
    schema_version: str = NORMALIZED_TELEMETRY_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.event_type not in VALID_TELEMETRY_EVENT_TYPES:
            raise ValueError(
                f"Unsupported event_type {self.event_type!r}; "
                f"expected one of {sorted(VALID_TELEMETRY_EVENT_TYPES)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "harness_id": self.harness_id,
            "event_type": self.event_type,
            "timestamp_utc": self.timestamp_utc,
            "latency_ms": float(self.latency_ms),
            "ok": bool(self.ok),
            "reason": self.reason,
            "metadata": dict(self.metadata),
            "source_format": self.source_format,
            "receipt_sha256": self.receipt_sha256,
        }

    def to_telemetry_event(self) -> HarnessTelemetryEvent:
        meta = dict(self.metadata)
        meta.setdefault("schema_version", self.schema_version)
        meta.setdefault("source_format", self.source_format)
        meta.setdefault("receipt_sha256", self.receipt_sha256)
        return HarnessTelemetryEvent(
            event_type=self.event_type,
            substrate_id=self.harness_id,
            timestamp_utc=self.timestamp_utc,
            latency_ms=float(self.latency_ms),
            ok=bool(self.ok),
            reason=self.reason,
            metadata=meta,
        )


def normalize_harness_telemetry_payload(
    payload: Mapping[str, Any],
    *,
    default_harness_id: str | None = None,
) -> NormalizedHarnessTelemetryRecord:
    """Normalize telemetry payloads from Antigravity, Codex CLI, Claude Code, or Parity Gate."""
    schema_hint = str(payload.get("schema_version") or "")
    is_parity = "ParityReceipt" in schema_hint or (
        "verdict" in payload and ("passed" in payload or "total_blood_latency_ms" in payload)
    )
    is_codex = not is_parity and any(
        k in payload for k in ("provider", "harness", "duration_ms", "elapsed_ms", "exit_code", "details")
    )
    is_claude = not is_parity and not is_codex and any(
        k in payload for k in ("client", "source", "hook_event", "duration_s", "summary", "extra")
    )

    raw_harness: Any = None
    for key in ("harness_id", "substrate_id", "provider", "harness", "client", "source"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            raw_harness = val
            break
    if raw_harness is None:
        raw_harness = default_harness_id or "sovereign_standalone"
    harness_id = canonicalize_harness_id(str(raw_harness))

    raw_ts = (
        payload.get("timestamp_utc")
        or payload.get("timestamp")
        or payload.get("ts")
        or payload.get("created_at")
    )
    timestamp_utc = str(raw_ts).strip() if isinstance(raw_ts, str) and raw_ts.strip() else utc_now_iso()

    if is_parity:
        source_format = "parity_gate"
        if "passed" in payload:
            ok = bool(payload["passed"])
        else:
            ok = str(payload.get("verdict") or "").strip().upper() in {"PASS", "PASSED", "OK", "TRUE"}
        latency_raw = payload.get("total_blood_latency_ms")
        if latency_raw is None:
            latency_raw = payload.get("latency_ms", 0.0)
        latency_ms = max(0.0, _coerce_float(latency_raw, 0.0))
        raw_reason = str(payload.get("verdict") or payload.get("reason") or ("PASS" if ok else "FAIL"))
        event_type: HarnessTelemetryEventType = "parity_gate"
        raw_meta: dict[str, Any] = {}
        if isinstance(payload.get("metadata"), Mapping):
            raw_meta.update(payload["metadata"])
        for k in ("schema_version", "verdict", "passed", "total_blood_latency_ms"):
            if k in payload:
                raw_meta[k] = payload[k]
    elif is_codex:
        source_format = "codex_cli"
        if "success" in payload:
            ok = bool(payload["success"])
        elif "exit_code" in payload:
            ok = int(_coerce_float(payload["exit_code"], 1.0)) == 0
        else:
            ok = not bool(payload.get("error"))
        latency_raw = payload.get("duration_ms")
        if latency_raw is None:
            latency_raw = payload.get("elapsed_ms")
        if latency_raw is None:
            latency_raw = payload.get("latency_ms", 0.0)
        latency_ms = max(0.0, _coerce_float(latency_raw, 0.0))
        raw_reason = str(payload.get("error") or payload.get("message") or payload.get("reason") or "")
        event_type = _normalize_event_type(payload.get("event") or payload.get("kind"), ok=ok)
        details = payload.get("details")
        if isinstance(details, Mapping):
            raw_meta = dict(details)
        elif isinstance(payload.get("metadata"), Mapping):
            raw_meta = dict(payload["metadata"])
        else:
            raw_meta = {}
        if "exit_code" in payload:
            raw_meta.setdefault("exit_code", payload["exit_code"])
    elif is_claude:
        source_format = "claude_code"
        status_str = str(payload.get("status") or "").strip().lower()
        if status_str in {"ok", "pass", "passed", "success", "succeeded"}:
            ok = True
        elif status_str in {"error", "fail", "failed", "failure", "timeout"}:
            ok = False
        else:
            ok = bool(payload.get("ok", True))
        if payload.get("latency_ms") is not None:
            latency_ms = max(0.0, _coerce_float(payload.get("latency_ms"), 0.0))
        elif payload.get("duration_s") is not None:
            latency_ms = max(0.0, round(_coerce_float(payload.get("duration_s"), 0.0) * 1000.0, 3))
        else:
            latency_ms = 0.0
        raw_reason = str(payload.get("summary") or payload.get("reason") or status_str or "")
        event_type = _normalize_event_type(payload.get("hook_event") or payload.get("type"), ok=ok)
        extra = payload.get("extra")
        if isinstance(extra, Mapping):
            raw_meta = dict(extra)
        elif isinstance(payload.get("metadata"), Mapping):
            raw_meta = dict(payload["metadata"])
        else:
            raw_meta = {}
        if status_str:
            raw_meta.setdefault("status", status_str)
    else:
        source_format = "antigravity"
        ok = bool(payload.get("ok", True))
        latency_ms = max(0.0, _coerce_float(payload.get("latency_ms"), 0.0))
        raw_reason = str(payload.get("reason") or "")
        event_type = _normalize_event_type(payload.get("event_type"), ok=ok)
        raw_meta = dict(payload["metadata"]) if isinstance(payload.get("metadata"), Mapping) else {}

    redacted_reason = redact_egress_payload(raw_reason).redacted_text
    redacted_meta_raw = _redact_value(raw_meta)
    redacted_meta: dict[str, Any] = redacted_meta_raw if isinstance(redacted_meta_raw, dict) else {}

    canonical_body = {
        "schema_version": NORMALIZED_TELEMETRY_SCHEMA_VERSION,
        "harness_id": harness_id,
        "event_type": event_type,
        "latency_ms": float(latency_ms),
        "ok": bool(ok),
        "reason": redacted_reason,
        "metadata": redacted_meta,
        "source_format": source_format,
    }
    receipt_sha256 = hashlib.sha256(
        json.dumps(
            canonical_body,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        ).encode("utf-8")
    ).hexdigest()

    return NormalizedHarnessTelemetryRecord(
        harness_id=harness_id,
        event_type=event_type,
        timestamp_utc=timestamp_utc,
        latency_ms=float(latency_ms),
        ok=bool(ok),
        reason=redacted_reason,
        metadata=redacted_meta,
        source_format=source_format,
        receipt_sha256=receipt_sha256,
        schema_version=NORMALIZED_TELEMETRY_SCHEMA_VERSION,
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
            latency_ms=max(0.0, _coerce_float(event.latency_ms, 0.0)),
            ok=bool(event.ok),
            reason=redacted_reason,
            metadata=redacted_meta if isinstance(redacted_meta, dict) else {},
        )

    def record(self, event: HarnessTelemetryEvent) -> HarnessTelemetryEvent:
        """Redact and append a telemetry event to the JSONL log."""
        safe_event = self._sanitize_event(event)
        line = json.dumps(safe_event.to_dict(), sort_keys=True, ensure_ascii=True, allow_nan=False)
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        return safe_event

    def record_normalized_payload(
        self,
        payload: Mapping[str, Any],
        *,
        default_harness_id: str | None = None,
    ) -> NormalizedHarnessTelemetryRecord:
        """Normalize a cross-harness payload, persist it, and return the sealed record."""
        normalized = normalize_harness_telemetry_payload(
            payload,
            default_harness_id=default_harness_id,
        )
        self.record(normalized.to_telemetry_event())
        return normalized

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
    "NORMALIZED_TELEMETRY_SCHEMA_VERSION",
    "VALID_TELEMETRY_EVENT_TYPES",
    "HarnessTelemetryEvent",
    "HarnessTelemetryEventType",
    "HarnessTelemetryLogger",
    "NormalizedHarnessTelemetryRecord",
    "canonicalize_harness_id",
    "normalize_harness_telemetry_payload",
    "utc_now_iso",
]
