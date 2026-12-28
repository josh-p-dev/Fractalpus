"""Append-only effectiveness telemetry ledger for the Skills Reflex Mesh.

Persists structured ``SkillsMeshTelemetryV1`` JSONL events to
``.ops/skills_mesh_telemetry.jsonl`` (configurable via ``path`` or ``repo_root``)
with thread-safe locking, ``flush()``, and ``os.fsync()`` durability.

Contains zero hardcoded skill name lists and zero invented concurrency caps.
Safe to import inside an implicit namespace package (without
``fractalpus/skills_mesh/__init__.py``).
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.skills_mesh.autonomic_dispatcher import JEV_OUTCOMES

DEFAULT_TELEMETRY_RELPATH: str = ".ops/skills_mesh_telemetry.jsonl"
SCHEMA_VERSION: str = "SkillsMeshTelemetryV1"

EFFECTIVENESS_STAGES: tuple[str, ...] = (
    "attempted",
    "executed",
    "delivered",
    "consumed",
    "outcome_improved",
)
STAGE_ALIASES: dict[str, str] = {"outcome_verified": "outcome_improved"}
TRIGGER_MODES: tuple[str, ...] = ("autonomic", "manual_override")
EVENT_KINDS: tuple[str, ...] = ("dispatch", "handoff", "stage_transition")

_STAGE_INDEX: dict[str, int] = {stage: idx for idx, stage in enumerate(EFFECTIVENESS_STAGES)}

_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[str, threading.Lock] = {}


def _lock_for_path(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        lock = _PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PATH_LOCKS[key] = lock
        return lock


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def normalize_stage(stage: str) -> str:
    """Normalize an effectiveness stage name and resolve documented aliases."""
    if not isinstance(stage, str):
        raise ValueError(f"stage must be a string, got {type(stage).__name__}")
    cleaned = stage.strip().lower()
    canonical = STAGE_ALIASES.get(cleaned, cleaned)
    if canonical not in _STAGE_INDEX:
        allowed = ", ".join((*EFFECTIVENESS_STAGES, *sorted(STAGE_ALIASES)))
        raise ValueError(f"Unknown effectiveness stage {stage!r}; expected one of: {allowed}")
    return canonical


def _normalize_trigger_mode(trigger_mode: str) -> str:
    if not isinstance(trigger_mode, str):
        raise ValueError(f"trigger_mode must be a string, got {type(trigger_mode).__name__}")
    cleaned = trigger_mode.strip().lower()
    if cleaned not in TRIGGER_MODES:
        allowed = ", ".join(TRIGGER_MODES)
        raise ValueError(f"Unknown trigger_mode {trigger_mode!r}; expected one of: {allowed}")
    return cleaned


def _normalize_event_kind(event_kind: str) -> str:
    if not isinstance(event_kind, str):
        raise ValueError(f"event_kind must be a string, got {type(event_kind).__name__}")
    cleaned = event_kind.strip().lower()
    if cleaned not in EVENT_KINDS:
        allowed = ", ".join(EVENT_KINDS)
        raise ValueError(f"Unknown event_kind {event_kind!r}; expected one of: {allowed}")
    return cleaned


def _normalize_jev_outcome(jev_outcome: str | None) -> str | None:
    if jev_outcome is None:
        return None
    if not isinstance(jev_outcome, str):
        raise ValueError(f"jev_outcome must be a string or None, got {type(jev_outcome).__name__}")
    cleaned = jev_outcome.strip().lower()
    if cleaned not in JEV_OUTCOMES:
        allowed = ", ".join(JEV_OUTCOMES)
        raise ValueError(f"Unknown jev_outcome {jev_outcome!r}; expected one of: {allowed}")
    return cleaned


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value.strip()


def _optional_str(value: Any, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string or None, got {type(value).__name__}")
    cleaned = value.strip()
    return cleaned if cleaned else None


def _ratio(numerator: int, denominator: int) -> float:
    return 0.0 if denominator <= 0 else numerator / denominator


def _empty_stage_counts() -> dict[str, int]:
    return {stage: 0 for stage in EFFECTIVENESS_STAGES}


@dataclass(frozen=True)
class TelemetryEvent:
    """Single immutable Skills Reflex Mesh telemetry event."""

    event_id: str
    timestamp_utc: str
    event_kind: str
    capability: str
    stage: str
    trigger_mode: str = "autonomic"
    jev_outcome: str | None = None
    jev_model: str | None = None
    source_capability: str | None = None
    target_capability: str | None = None
    trace_id: str | None = None
    boundary: str | None = None
    reason: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        object.__setattr__(self, "event_id", _require_non_empty_str(self.event_id, "event_id"))
        object.__setattr__(
            self, "timestamp_utc", _require_non_empty_str(self.timestamp_utc, "timestamp_utc")
        )
        object.__setattr__(self, "event_kind", _normalize_event_kind(self.event_kind))
        object.__setattr__(
            self, "capability", _require_non_empty_str(self.capability, "capability")
        )
        object.__setattr__(self, "stage", normalize_stage(self.stage))
        object.__setattr__(self, "trigger_mode", _normalize_trigger_mode(self.trigger_mode))
        object.__setattr__(self, "jev_outcome", _normalize_jev_outcome(self.jev_outcome))
        object.__setattr__(self, "jev_model", _optional_str(self.jev_model, "jev_model"))
        object.__setattr__(
            self,
            "source_capability",
            _optional_str(self.source_capability, "source_capability"),
        )
        object.__setattr__(
            self,
            "target_capability",
            _optional_str(self.target_capability, "target_capability"),
        )
        object.__setattr__(self, "trace_id", _optional_str(self.trace_id, "trace_id"))
        object.__setattr__(self, "boundary", _optional_str(self.boundary, "boundary"))
        object.__setattr__(self, "reason", _optional_str(self.reason, "reason"))
        if not isinstance(self.metadata, Mapping):
            raise ValueError(f"metadata must be a mapping, got {type(self.metadata).__name__}")
        object.__setattr__(self, "metadata", dict(self.metadata))
        object.__setattr__(
            self,
            "schema_version",
            _require_non_empty_str(self.schema_version, "schema_version"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this event to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "timestamp_utc": self.timestamp_utc,
            "event_kind": self.event_kind,
            "capability": self.capability,
            "stage": self.stage,
            "trigger_mode": self.trigger_mode,
            "jev_outcome": self.jev_outcome,
            "jev_model": self.jev_model,
            "source_capability": self.source_capability,
            "target_capability": self.target_capability,
            "trace_id": self.trace_id,
            "boundary": self.boundary,
            "reason": self.reason,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TelemetryEvent:
        """Deserialize and validate a telemetry event from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError(f"Expected mapping for TelemetryEvent, got {type(data).__name__}")
        raw_metadata = data.get("metadata", {})
        if raw_metadata is None:
            raw_metadata = {}
        if not isinstance(raw_metadata, Mapping):
            raise ValueError(f"metadata must be a mapping, got {type(raw_metadata).__name__}")
        return cls(
            event_id=data.get("event_id"),  # type: ignore[arg-type]
            timestamp_utc=data.get("timestamp_utc"),  # type: ignore[arg-type]
            event_kind=data.get("event_kind"),  # type: ignore[arg-type]
            capability=data.get("capability"),  # type: ignore[arg-type]
            stage=data.get("stage"),  # type: ignore[arg-type]
            trigger_mode=data.get("trigger_mode", "autonomic"),
            jev_outcome=data.get("jev_outcome"),
            jev_model=data.get("jev_model"),
            source_capability=data.get("source_capability"),
            target_capability=data.get("target_capability"),
            trace_id=data.get("trace_id"),
            boundary=data.get("boundary"),
            reason=data.get("reason"),
            metadata=dict(raw_metadata),
            schema_version=data.get("schema_version", SCHEMA_VERSION),
        )


@dataclass(frozen=True)
class EffectivenessSummary:
    """Aggregated effectiveness metrics across the Skills Reflex Mesh ledger."""

    schema_version: str
    total_events: int
    malformed_line_count: int
    warnings: list[str]
    stage_counts: dict[str, int]
    by_capability: dict[str, dict[str, Any]]
    trigger_precision: dict[str, Any]
    jev_distribution: dict[str, Any]
    handoff_conversions: dict[str, dict[str, Any]]
    stuck_capabilities: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this summary to a JSON-compatible dictionary."""
        return {
            "schema_version": self.schema_version,
            "total_events": self.total_events,
            "malformed_line_count": self.malformed_line_count,
            "warnings": list(self.warnings),
            "stage_counts": dict(self.stage_counts),
            "by_capability": {k: dict(v) for k, v in self.by_capability.items()},
            "trigger_precision": dict(self.trigger_precision),
            "jev_distribution": dict(self.jev_distribution),
            "handoff_conversions": {k: dict(v) for k, v in self.handoff_conversions.items()},
            "stuck_capabilities": [dict(item) for item in self.stuck_capabilities],
        }


def _build_stuck_list(
    by_capability: Mapping[str, Mapping[str, Any]],
    *,
    min_attempts: int = 1,
) -> list[dict[str, Any]]:
    if min_attempts < 0:
        raise ValueError(f"min_attempts must be >= 0, got {min_attempts}")
    stuck: list[dict[str, Any]] = []
    for capability in sorted(by_capability):
        entry = by_capability[capability]
        stage_counts = entry["stage_counts"]
        attempted = int(stage_counts["attempted"])
        outcome_improved = int(stage_counts["outcome_improved"])
        if attempted >= min_attempts and outcome_improved == 0:
            stuck.append(
                {
                    "capability": capability,
                    "attempted": attempted,
                    "executed": int(stage_counts["executed"]),
                    "delivered": int(stage_counts["delivered"]),
                    "consumed": int(stage_counts["consumed"]),
                    "outcome_improved": outcome_improved,
                    "highest_stage": entry["highest_stage"],
                    "event_count": int(entry["event_count"]),
                }
            )
    return stuck


class SkillsMeshTelemetryLedger:
    """Thread-safe, append-only JSONL ledger for Skills Reflex Mesh telemetry."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        repo_root: str | Path | None = None,
    ) -> None:
        if path is not None:
            candidate = Path(path)
            if not candidate.is_absolute() and repo_root is not None:
                candidate = Path(repo_root) / candidate
            self._path = candidate
        elif repo_root is not None:
            self._path = Path(repo_root) / DEFAULT_TELEMETRY_RELPATH
        else:
            self._path = Path(DEFAULT_TELEMETRY_RELPATH)
        self._lock = _lock_for_path(self._path)

    @property
    def path(self) -> Path:
        """Path to the underlying append-only JSONL ledger file."""
        return self._path

    def append(self, event: TelemetryEvent) -> TelemetryEvent:
        """Append a validated ``TelemetryEvent`` with flush + fsync durability.

        If an existing ledger file ends mid-line (e.g., from a prior truncated
        write), prepend a newline delimiter so the new event is never lost by
        concatenation onto the damaged tail.
        """
        payload = (json.dumps(event.to_dict(), ensure_ascii=False, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._path, "a+b") as fh:
                fh.seek(0, os.SEEK_END)
                if fh.tell() > 0:
                    fh.seek(-1, os.SEEK_END)
                    if fh.read(1) != b"\n":
                        fh.write(b"\n")
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
        return event

    def read_events(self) -> tuple[list[TelemetryEvent], list[str]]:
        """Read all valid events fail-open, returning ``(events, warnings)``."""
        events: list[TelemetryEvent] = []
        warnings: list[str] = []
        with self._lock:
            if not self._path.exists():
                return events, warnings
            raw_bytes = self._path.read_bytes()
            for line_no, raw_line in enumerate(raw_bytes.splitlines(), start=1):
                if not raw_line.strip():
                    continue
                try:
                    line = raw_line.decode("utf-8").strip()
                except UnicodeDecodeError as exc:
                    warnings.append(f"line {line_no}: invalid UTF-8 ({exc.reason})")
                    continue
                try:
                    parsed = json.loads(line)
                except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                    detail = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
                    warnings.append(f"line {line_no}: malformed JSON ({detail})")
                    continue
                if not isinstance(parsed, dict):
                    warnings.append(
                        f"line {line_no}: expected JSON object, got {type(parsed).__name__}"
                    )
                    continue
                try:
                    event = TelemetryEvent.from_dict(parsed)
                except (ValueError, TypeError) as exc:
                    warnings.append(f"line {line_no}: invalid TelemetryEvent ({exc})")
                    continue
                events.append(event)
        return events, warnings

    def record_dispatch(
        self,
        capability: str,
        *,
        stage: str = "attempted",
        trigger_mode: str = "autonomic",
        jev_outcome: str | None = None,
        jev_model: str | None = None,
        trace_id: str | None = None,
        boundary: str | None = None,
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        event_id: str | None = None,
        timestamp_utc: str | None = None,
    ) -> TelemetryEvent:
        """Record a capability dispatch event."""
        resolved_model = jev_model
        if resolved_model is None and jev_outcome is not None:
            resolved_model = HOSTED_JEV_MODEL_ID
        event = TelemetryEvent(
            event_id=event_id or uuid.uuid4().hex,
            timestamp_utc=timestamp_utc or _utc_now_iso(),
            event_kind="dispatch",
            capability=capability,
            stage=stage,
            trigger_mode=trigger_mode,
            jev_outcome=jev_outcome,
            jev_model=resolved_model,
            trace_id=trace_id,
            boundary=boundary,
            reason=reason,
            metadata=dict(metadata) if metadata is not None else {},
        )
        return self.append(event)

    def record_handoff(
        self,
        source_capability: str,
        target_capability: str,
        *,
        stage: str = "delivered",
        trigger_mode: str = "autonomic",
        jev_outcome: str | None = None,
        jev_model: str | None = None,
        trace_id: str | None = None,
        boundary: str | None = None,
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        event_id: str | None = None,
        timestamp_utc: str | None = None,
    ) -> TelemetryEvent:
        """Record a cross-capability handoff event."""
        resolved_model = jev_model
        if resolved_model is None and jev_outcome is not None:
            resolved_model = HOSTED_JEV_MODEL_ID
        event = TelemetryEvent(
            event_id=event_id or uuid.uuid4().hex,
            timestamp_utc=timestamp_utc or _utc_now_iso(),
            event_kind="handoff",
            capability=source_capability,
            stage=stage,
            trigger_mode=trigger_mode,
            jev_outcome=jev_outcome,
            jev_model=resolved_model,
            source_capability=source_capability,
            target_capability=target_capability,
            trace_id=trace_id,
            boundary=boundary,
            reason=reason,
            metadata=dict(metadata) if metadata is not None else {},
        )
        return self.append(event)

    def record_stage_transition(
        self,
        capability: str,
        stage: str,
        *,
        trigger_mode: str = "autonomic",
        jev_outcome: str | None = None,
        jev_model: str | None = None,
        trace_id: str | None = None,
        source_capability: str | None = None,
        target_capability: str | None = None,
        boundary: str | None = None,
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        event_id: str | None = None,
        timestamp_utc: str | None = None,
    ) -> TelemetryEvent:
        """Record a stage transition event for a capability."""
        resolved_model = jev_model
        if resolved_model is None and jev_outcome is not None:
            resolved_model = HOSTED_JEV_MODEL_ID
        event = TelemetryEvent(
            event_id=event_id or uuid.uuid4().hex,
            timestamp_utc=timestamp_utc or _utc_now_iso(),
            event_kind="stage_transition",
            capability=capability,
            stage=stage,
            trigger_mode=trigger_mode,
            jev_outcome=jev_outcome,
            jev_model=resolved_model,
            source_capability=source_capability,
            target_capability=target_capability,
            trace_id=trace_id,
            boundary=boundary,
            reason=reason,
            metadata=dict(metadata) if metadata is not None else {},
        )
        return self.append(event)

    def summarize(self) -> EffectivenessSummary:
        """Compute an ``EffectivenessSummary`` over all readable ledger events."""
        events, warnings = self.read_events()

        stage_counts = _empty_stage_counts()
        global_triggers: dict[str, int] = {mode: 0 for mode in TRIGGER_MODES}
        global_jev_counts: dict[str, int] = {outcome: 0 for outcome in JEV_OUTCOMES}
        global_jev_models: dict[str, int] = {}

        cap_accum: dict[str, dict[str, Any]] = {}
        handoff_edges: dict[str, dict[str, Any]] = {}
        # Each record: {"edge": str, "trace_id": str | None, "state": "delivered"|"consumed"|"outcome_improved"}
        handoff_records: list[dict[str, Any]] = []

        def _resolve_model_label(model_counts: Mapping[str, int]) -> str:
            if not model_counts:
                return HOSTED_JEV_MODEL_ID
            if len(model_counts) == 1:
                return next(iter(model_counts))
            return "mixed"

        def _ensure_edge(source: str, target: str) -> str:
            edge_key = f"{source}->{target}"
            if edge_key not in handoff_edges:
                handoff_edges[edge_key] = {
                    "source": source,
                    "target": target,
                    "handed_off": 0,
                    "consumed": 0,
                    "outcome_improved": 0,
                }
            return edge_key

        def _advance_record(
            *,
            target_cap: str,
            stage: str,
            trace_id: str | None,
            only_edge: str | None,
        ) -> bool:
            if stage == "delivered":
                eligible_states: tuple[str, ...] = ("attempted",)
            elif stage == "consumed":
                eligible_states = ("delivered",)
            elif stage == "outcome_improved":
                # Prefer advancing an already-consumed record for outcome_improved
                # so outcome credit stays correlated with the consumed source edge.
                eligible_states = ("consumed", "delivered")
            else:
                return False
            for want_state in eligible_states:
                for rec in handoff_records:
                    if rec["state"] != want_state:
                        continue
                    if rec["target"] != target_cap:
                        continue
                    if rec["trace_id"] != trace_id:
                        continue
                    if only_edge is not None and rec["edge"] != only_edge:
                        continue
                    rec["state"] = stage
                    if stage in ("consumed", "outcome_improved"):
                        handoff_edges[rec["edge"]][stage] += 1
                    return True
            return False

        for event in events:
            stage_counts[event.stage] += 1
            if event.event_kind == "dispatch":
                global_triggers[event.trigger_mode] += 1
            if event.jev_outcome is not None:
                global_jev_counts[event.jev_outcome] += 1
                model_key = event.jev_model or "unspecified"
                global_jev_models[model_key] = global_jev_models.get(model_key, 0) + 1

            cap = cap_accum.get(event.capability)
            if cap is None:
                cap = {
                    "capability": event.capability,
                    "event_count": 0,
                    "stage_counts": _empty_stage_counts(),
                    "trigger_counts": {mode: 0 for mode in TRIGGER_MODES},
                    "jev_outcomes": {outcome: 0 for outcome in JEV_OUTCOMES},
                    "jev_models": {},
                }
                cap_accum[event.capability] = cap
            cap["event_count"] += 1
            cap["stage_counts"][event.stage] += 1
            if event.event_kind == "dispatch":
                cap["trigger_counts"][event.trigger_mode] += 1
            if event.jev_outcome is not None:
                cap["jev_outcomes"][event.jev_outcome] += 1
                model_key = event.jev_model or "unspecified"
                cap["jev_models"][model_key] = cap["jev_models"].get(model_key, 0) + 1

            if (
                event.event_kind == "handoff"
                and event.source_capability is not None
                and event.target_capability is not None
            ):
                edge_key = _ensure_edge(event.source_capability, event.target_capability)
                handoff_edges[edge_key]["handed_off"] += 1
                if event.stage in ("attempted", "delivered", "consumed", "outcome_improved"):
                    initial_state = "attempted" if event.stage == "attempted" else "delivered"
                    handoff_records.append(
                        {
                            "edge": edge_key,
                            "target": event.target_capability,
                            "trace_id": event.trace_id,
                            "state": initial_state,
                        }
                    )
                    if event.stage in ("consumed", "outcome_improved"):
                        _advance_record(
                            target_cap=event.target_capability,
                            stage=event.stage,
                            trace_id=event.trace_id,
                            only_edge=edge_key,
                        )
            elif (
                event.event_kind in ("stage_transition", "dispatch")
                and event.stage in ("delivered", "consumed", "outcome_improved")
            ):
                target_cap = (
                    event.target_capability or event.capability
                    if event.source_capability is not None
                    else event.capability
                )
                only_edge = (
                    f"{event.source_capability}->{target_cap}"
                    if event.source_capability is not None
                    else None
                )
                _advance_record(
                    target_cap=target_cap,
                    stage=event.stage,
                    trace_id=event.trace_id,
                    only_edge=only_edge,
                )

        by_capability: dict[str, dict[str, Any]] = {}
        for capability in sorted(cap_accum):
            raw = cap_accum[capability]
            c_stages = raw["stage_counts"]
            c_triggers = raw["trigger_counts"]
            c_jev = raw["jev_outcomes"]
            c_jev_models = raw["jev_models"]
            highest_idx = max(
                (_STAGE_INDEX[stage] for stage, count in c_stages.items() if count > 0),
                default=-1,
            )
            highest_stage = EFFECTIVENESS_STAGES[highest_idx] if highest_idx >= 0 else None
            t_total = sum(c_triggers.values())
            j_total = sum(c_jev.values())
            j_ratios = {
                outcome: _ratio(c_jev[outcome], j_total) for outcome in JEV_OUTCOMES
            }
            by_capability[capability] = {
                "capability": capability,
                "event_count": raw["event_count"],
                "stage_counts": c_stages,
                "highest_stage": highest_stage,
                "trigger_counts": c_triggers,
                "autonomic_precision": _ratio(c_triggers["autonomic"], t_total),
                "override_rate": _ratio(c_triggers["manual_override"], t_total),
                "jev_outcomes": c_jev,
                "jev_outcome_ratios": j_ratios,
                "jev_distribution": {
                    "model": _resolve_model_label(c_jev_models),
                    "models": dict(sorted(c_jev_models.items())),
                    "counts": dict(c_jev),
                    "ratios": dict(j_ratios),
                    "total": j_total,
                },
                "stuck": c_stages["attempted"] >= 1 and c_stages["outcome_improved"] == 0,
            }

        trigger_total = sum(global_triggers.values())
        trigger_precision = {
            "autonomic": global_triggers["autonomic"],
            "manual_override": global_triggers["manual_override"],
            "total": trigger_total,
            "autonomic_precision": _ratio(global_triggers["autonomic"], trigger_total),
            "override_rate": _ratio(global_triggers["manual_override"], trigger_total),
        }

        jev_total = sum(global_jev_counts.values())
        jev_distribution = {
            "model": _resolve_model_label(global_jev_models),
            "models": dict(sorted(global_jev_models.items())),
            "counts": global_jev_counts,
            "total": jev_total,
            "ratios": {
                outcome: _ratio(global_jev_counts[outcome], jev_total)
                for outcome in JEV_OUTCOMES
            },
        }

        handoff_conversions: dict[str, dict[str, Any]] = {}
        for edge_key in sorted(handoff_edges):
            edge = handoff_edges[edge_key]
            handed_off = int(edge["handed_off"])
            consumed = int(edge["consumed"])
            outcome_improved = int(edge["outcome_improved"])
            handoff_conversions[edge_key] = {
                "source": edge["source"],
                "target": edge["target"],
                "handed_off": handed_off,
                "consumed": consumed,
                "outcome_improved": outcome_improved,
                "consume_rate": _ratio(consumed, handed_off),
                "outcome_rate": _ratio(outcome_improved, handed_off),
            }

        stuck_capabilities = _build_stuck_list(by_capability, min_attempts=1)

        return EffectivenessSummary(
            schema_version=SCHEMA_VERSION,
            total_events=len(events),
            malformed_line_count=len(warnings),
            warnings=warnings,
            stage_counts=stage_counts,
            by_capability=by_capability,
            trigger_precision=trigger_precision,
            jev_distribution=jev_distribution,
            handoff_conversions=handoff_conversions,
            stuck_capabilities=stuck_capabilities,
        )

    def detect_stuck_capabilities(self, *, min_attempts: int = 1) -> list[dict[str, Any]]:
        """Return capabilities with ``>= min_attempts`` attempts and zero improved outcomes."""
        summary = self.summarize()
        return _build_stuck_list(summary.by_capability, min_attempts=min_attempts)

    def export_tune_jev_feedback(self) -> dict[str, Any]:
        """Export structured calibration feedback for ``tune-jev``."""
        summary = self.summarize()
        capability_feedback: dict[str, dict[str, Any]] = {}
        recommended_adjustments: list[dict[str, Any]] = []

        for capability, entry in summary.by_capability.items():
            jev_counts = entry["jev_outcomes"]
            jev_total = sum(jev_counts.values())
            capability_feedback[capability] = {
                "event_count": entry["event_count"],
                "trigger_counts": dict(entry["trigger_counts"]),
                "autonomic_precision": entry["autonomic_precision"],
                "override_rate": entry["override_rate"],
                "jev_outcomes": dict(jev_counts),
                "jev_outcome_ratios": dict(entry["jev_outcome_ratios"]),
                "jev_total": jev_total,
                "highest_stage": entry["highest_stage"],
                "stuck": entry["stuck"],
            }
            if entry["override_rate"] > 0.0:
                recommended_adjustments.append(
                    {
                        "capability": capability,
                        "signal": "manual_override_detected",
                        "override_rate": entry["override_rate"],
                        "action": "review_trigger_threshold",
                    }
                )
            elif jev_total > 0 and entry["jev_outcome_ratios"].get("hold", 0.0) >= 0.5:
                recommended_adjustments.append(
                    {
                        "capability": capability,
                        "signal": "high_hold_ratio",
                        "hold_ratio": entry["jev_outcome_ratios"]["hold"],
                        "action": "inspect_hold_calibration",
                    }
                )
            elif entry["stage_counts"]["attempted"] >= 1 and entry["stage_counts"]["outcome_improved"] == 0:
                recommended_adjustments.append(
                    {
                        "capability": capability,
                        "signal": "no_outcome_improvement",
                        "attempted": entry["stage_counts"]["attempted"],
                        "action": "tighten_or_audit_gate",
                    }
                )

        return {
            "schema_version": SCHEMA_VERSION,
            "target_skill": "tune-jev",
            "jev_model": summary.jev_distribution["model"],
            "jev_models": dict(summary.jev_distribution["models"]),
            "total_events": summary.total_events,
            "malformed_line_count": summary.malformed_line_count,
            "global_jev_distribution": dict(summary.jev_distribution),
            "trigger_precision": dict(summary.trigger_precision),
            "capability_feedback": capability_feedback,
            "recommended_adjustments": recommended_adjustments,
        }

    def export_autopilot_feedback(self) -> dict[str, Any]:
        """Export structured orchestration health feedback for ``autopilot-org``."""
        summary = self.summarize()
        capability_health: dict[str, dict[str, Any]] = {}
        for capability, entry in summary.by_capability.items():
            capability_health[capability] = {
                "event_count": entry["event_count"],
                "highest_stage": entry["highest_stage"],
                "stage_counts": dict(entry["stage_counts"]),
                "autonomic_precision": entry["autonomic_precision"],
                "override_rate": entry["override_rate"],
                "stuck": entry["stuck"],
            }

        return {
            "schema_version": SCHEMA_VERSION,
            "target_skill": "autopilot-org",
            "total_events": summary.total_events,
            "malformed_line_count": summary.malformed_line_count,
            "stage_counts": dict(summary.stage_counts),
            "trigger_precision": dict(summary.trigger_precision),
            "handoff_conversions": {k: dict(v) for k, v in summary.handoff_conversions.items()},
            "stuck_capabilities": [dict(item) for item in summary.stuck_capabilities],
            "capability_health": capability_health,
        }


def _resolve_ledger(
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> SkillsMeshTelemetryLedger:
    if ledger is not None:
        return ledger
    return SkillsMeshTelemetryLedger(path=path, repo_root=repo_root)


def record_dispatch_event(
    capability: str,
    *,
    stage: str = "attempted",
    trigger_mode: str = "autonomic",
    jev_outcome: str | None = None,
    jev_model: str | None = None,
    trace_id: str | None = None,
    boundary: str | None = None,
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    event_id: str | None = None,
    timestamp_utc: str | None = None,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> TelemetryEvent:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.record_dispatch``."""
    return _resolve_ledger(ledger=ledger, path=path, repo_root=repo_root).record_dispatch(
        capability,
        stage=stage,
        trigger_mode=trigger_mode,
        jev_outcome=jev_outcome,
        jev_model=jev_model,
        trace_id=trace_id,
        boundary=boundary,
        reason=reason,
        metadata=metadata,
        event_id=event_id,
        timestamp_utc=timestamp_utc,
    )


def record_handoff_event(
    source_capability: str,
    target_capability: str,
    *,
    stage: str = "delivered",
    trigger_mode: str = "autonomic",
    jev_outcome: str | None = None,
    jev_model: str | None = None,
    trace_id: str | None = None,
    boundary: str | None = None,
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    event_id: str | None = None,
    timestamp_utc: str | None = None,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> TelemetryEvent:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.record_handoff``."""
    return _resolve_ledger(ledger=ledger, path=path, repo_root=repo_root).record_handoff(
        source_capability,
        target_capability,
        stage=stage,
        trigger_mode=trigger_mode,
        jev_outcome=jev_outcome,
        jev_model=jev_model,
        trace_id=trace_id,
        boundary=boundary,
        reason=reason,
        metadata=metadata,
        event_id=event_id,
        timestamp_utc=timestamp_utc,
    )


def record_stage_transition(
    capability: str,
    stage: str,
    *,
    trigger_mode: str = "autonomic",
    jev_outcome: str | None = None,
    jev_model: str | None = None,
    trace_id: str | None = None,
    source_capability: str | None = None,
    target_capability: str | None = None,
    boundary: str | None = None,
    reason: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    event_id: str | None = None,
    timestamp_utc: str | None = None,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> TelemetryEvent:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.record_stage_transition``."""
    return _resolve_ledger(
        ledger=ledger, path=path, repo_root=repo_root
    ).record_stage_transition(
        capability,
        stage,
        trigger_mode=trigger_mode,
        jev_outcome=jev_outcome,
        jev_model=jev_model,
        trace_id=trace_id,
        source_capability=source_capability,
        target_capability=target_capability,
        boundary=boundary,
        reason=reason,
        metadata=metadata,
        event_id=event_id,
        timestamp_utc=timestamp_utc,
    )


def summarize_mesh_telemetry(
    *,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> EffectivenessSummary:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.summarize``."""
    return _resolve_ledger(ledger=ledger, path=path, repo_root=repo_root).summarize()


def detect_stuck_capabilities(
    *,
    min_attempts: int = 1,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.detect_stuck_capabilities``."""
    return _resolve_ledger(
        ledger=ledger, path=path, repo_root=repo_root
    ).detect_stuck_capabilities(min_attempts=min_attempts)


def export_tune_jev_feedback(
    *,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.export_tune_jev_feedback``."""
    return _resolve_ledger(
        ledger=ledger, path=path, repo_root=repo_root
    ).export_tune_jev_feedback()


def export_autopilot_feedback(
    *,
    ledger: SkillsMeshTelemetryLedger | None = None,
    path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Convenience wrapper around ``SkillsMeshTelemetryLedger.export_autopilot_feedback``."""
    return _resolve_ledger(
        ledger=ledger, path=path, repo_root=repo_root
    ).export_autopilot_feedback()


__all__ = [
    "DEFAULT_TELEMETRY_RELPATH",
    "EFFECTIVENESS_STAGES",
    "EVENT_KINDS",
    "SCHEMA_VERSION",
    "STAGE_ALIASES",
    "TRIGGER_MODES",
    "EffectivenessSummary",
    "SkillsMeshTelemetryLedger",
    "TelemetryEvent",
    "detect_stuck_capabilities",
    "export_autopilot_feedback",
    "export_tune_jev_feedback",
    "normalize_stage",
    "record_dispatch_event",
    "record_handoff_event",
    "record_stage_transition",
    "summarize_mesh_telemetry",
]
