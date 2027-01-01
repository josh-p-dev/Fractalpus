"""Pure Python 3.10+ Roadmap Track-Layer Transition & Invariant Verifier.

Provides stateless validation helpers for track-layer status transitions,
epic references, item state invariants, and replenishment plan invariants.
Uses only the Python standard library (``datetime.timezone.utc``, zero
third-party dependencies, zero invented caps).
"""

from __future__ import annotations

import datetime as _dt
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

SUPPORTED_SCHEMA_VERSIONS: frozenset[str] = frozenset({"1.0"})

VALID_SIGNAL_SOURCES: frozenset[str] = frozenset(
    {
        "organ_wiring",
        "reopen_radar",
        "graveyard",
        "architect",
        "mission",
    }
)

VALID_SIGNAL_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "skipped",
        "degraded",
    }
)

VALID_PRIORITIES: frozenset[str] = frozenset(
    {
        "priority:P0",
        "priority:P1",
        "priority:P2",
    }
)

VALID_TRACK_STATUSES: frozenset[str] = frozenset(
    {
        "candidate",
        "deduped",
        "dropped_duplicate",
        "rejected_hygiene",
        "planned",
        "ready",
        "in_progress",
        "in_review",
        "blocked",
        "closed",
        "reopened",
        "retired",
    }
)

TERMINAL_TRACK_STATUSES: frozenset[str] = frozenset(
    {
        "dropped_duplicate",
        "rejected_hygiene",
        "retired",
    }
)

ALLOWED_TRACK_TRANSITIONS: dict[str, frozenset[str]] = {
    "candidate": frozenset(
        {"deduped", "dropped_duplicate", "rejected_hygiene", "retired"}
    ),
    "deduped": frozenset(
        {"planned", "rejected_hygiene", "dropped_duplicate", "retired"}
    ),
    "planned": frozenset({"ready", "retired"}),
    "ready": frozenset({"in_progress", "blocked", "closed", "retired"}),
    "in_progress": frozenset(
        {"in_review", "blocked", "ready", "closed", "retired"}
    ),
    "in_review": frozenset({"in_progress", "blocked", "closed", "retired"}),
    "blocked": frozenset({"ready", "in_progress", "closed", "retired"}),
    "closed": frozenset({"reopened"}),
    "reopened": frozenset(
        {"ready", "in_progress", "blocked", "closed", "retired"}
    ),
    "dropped_duplicate": frozenset(),
    "rejected_hygiene": frozenset(),
    "retired": frozenset(),
}

_INACTIVE_EPIC_STATES: frozenset[str] = frozenset(
    {"closed", "retired", "archived", "inactive"}
)

_REQUIRED_ITEM_FIELDS: tuple[str, ...] = (
    "fingerprint",
    "signal_source",
    "track_key",
    "title",
    "body",
    "labels",
    "priority",
)

_REQUIRED_RUNWAY_INT_FIELDS: tuple[str, ...] = (
    "open_total",
    "ready_count",
    "in_progress_count",
    "epics_open",
    "decisions_open",
    "blocked_count",
    "low_water_mark",
    "deficit",
)

_FINGERPRINT_RE = re.compile(r"^[0-9a-fA-F]{12,64}$")
_WHITESPACE_RE = re.compile(r"\s+")
_EPIC_NUM_RE = re.compile(r"^#?([1-9][0-9]*)$")

_SEVERITY_ERROR = "error"


@dataclass(frozen=True)
class TrackLayerFinding:
    """Single verification finding emitted by a track-layer verifier check."""

    code: str
    severity: str
    subject: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this finding to a plain dictionary."""
        return {
            "code": self.code,
            "severity": self.severity,
            "subject": self.subject,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class TrackLayerVerificationReport:
    """Aggregated verification report for a track-layer verification run."""

    ok: bool
    findings: tuple[TrackLayerFinding, ...]
    error_count: int
    warning_count: int
    checked_count: int
    summary: dict[str, int]
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a plain dictionary."""
        return {
            "ok": self.ok,
            "findings": [finding.to_dict() for finding in self.findings],
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "checked_count": self.checked_count,
            "summary": dict(self.summary),
            "timestamp_utc": self.timestamp_utc,
        }


def _utc_timestamp() -> str:
    return (
        _dt.datetime.now(_dt.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _build_report(
    findings: Sequence[TrackLayerFinding],
    checked_count: int,
) -> TrackLayerVerificationReport:
    finding_tuple = tuple(findings)
    error_count = 0
    warning_count = 0
    summary: dict[str, int] = {}
    for finding in finding_tuple:
        if finding.severity == "error":
            error_count += 1
        elif finding.severity == "warning":
            warning_count += 1
        summary[finding.code] = summary.get(finding.code, 0) + 1
    return TrackLayerVerificationReport(
        ok=(error_count == 0),
        findings=finding_tuple,
        error_count=error_count,
        warning_count=warning_count,
        checked_count=checked_count,
        summary=summary,
        timestamp_utc=_utc_timestamp(),
    )


def _normalize_status(raw: Any) -> str:
    """Normalize a raw status label or string to its canonical track status."""
    if not isinstance(raw, str):
        return ""
    value = raw.strip().lower()
    if value == "status:ready":
        return "ready"
    if value in {"status:in-progress", "in-progress"}:
        return "in_progress"
    if value in {"status:in-review", "in-review"}:
        return "in_review"
    if value.startswith(("status:blocked", "blocked-")):
        return "blocked"
    if value == "reopened_for_trial":
        return "reopened"
    if value.startswith("status:"):
        candidate = value[len("status:") :]
        if candidate in VALID_TRACK_STATUSES:
            return candidate
    return value


def _normalize_title(title: str) -> str:
    return _WHITESPACE_RE.sub(" ", title.strip().lower())


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _item_subject(item: Mapping[str, Any], index: int) -> str:
    for key in ("track_key", "id", "item_id", "fingerprint", "title"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return f"item[{index}]"


def _parse_epic_number(raw: Any) -> tuple[bool, int | None]:
    """Parse an epic reference value.

    Returns ``(is_valid, epic_number)``. When ``raw`` is ``None`` the caller
    is expected to handle absence separately.
    """
    if isinstance(raw, bool):
        return False, None
    if isinstance(raw, int):
        if raw > 0:
            return True, raw
        return False, None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return False, None
        match = _EPIC_NUM_RE.match(stripped)
        if match:
            return True, int(match.group(1))
        return False, None
    if isinstance(raw, Mapping):
        if "number" in raw and raw["number"] is not None:
            return _parse_epic_number(raw["number"])
        if "id" in raw and raw["id"] is not None:
            return _parse_epic_number(raw["id"])
        return False, None
    return False, None


def _extract_raw_epic_ref(item: Mapping[str, Any]) -> tuple[bool, Any]:
    """Return ``(present, value)`` for the first epic reference field on item."""
    for key in ("parent_epic", "epic_number", "epic_id", "epic"):
        if key in item:
            return True, item[key]
    return False, None


def _normalize_known_epics(
    known_epics: Sequence[Any] | set[Any] | frozenset[Any] | None,
) -> set[int] | None:
    if known_epics is None:
        return None
    normalized: set[int] = set()
    for entry in known_epics:
        ok, num = _parse_epic_number(entry)
        if ok and num is not None:
            normalized.add(num)
    return normalized


def _normalize_epic_states(
    epic_states: Mapping[Any, Any] | None,
) -> dict[int, str] | None:
    if epic_states is None:
        return None
    normalized: dict[int, str] = {}
    for key, state in epic_states.items():
        ok, num = _parse_epic_number(key)
        if ok and num is not None and isinstance(state, str):
            normalized[num] = state.strip().lower()
    return normalized


def verify_track_transition(
    from_status: Any,
    to_status: Any,
    *,
    item_id: str = "",
    allow_self_transition: bool = False,
) -> TrackLayerFinding | None:
    """Verify a single track-layer status transition.

    Returns a :class:`TrackLayerFinding` on violation, or ``None`` if valid.
    """
    subject = item_id.strip() if isinstance(item_id, str) and item_id.strip() else "transition"
    src = _normalize_status(from_status)
    dst = _normalize_status(to_status)

    if src not in VALID_TRACK_STATUSES:
        return TrackLayerFinding(
            code="invalid_from_status",
            severity=_SEVERITY_ERROR,
            subject=subject,
            message=f"Invalid from_status: {from_status!r}",
            details={"from_status": from_status, "normalized": src},
        )

    if dst not in VALID_TRACK_STATUSES:
        return TrackLayerFinding(
            code="invalid_to_status",
            severity=_SEVERITY_ERROR,
            subject=subject,
            message=f"Invalid to_status: {to_status!r}",
            details={"to_status": to_status, "normalized": dst},
        )

    if src == dst:
        if allow_self_transition:
            return None
        return TrackLayerFinding(
            code="self_transition",
            severity=_SEVERITY_ERROR,
            subject=subject,
            message=f"Self-transition not allowed: {src} -> {dst}",
            details={"from_status": src, "to_status": dst},
        )

    if src in TERMINAL_TRACK_STATUSES:
        return TrackLayerFinding(
            code="terminal_status_exit",
            severity=_SEVERITY_ERROR,
            subject=subject,
            message=f"Cannot transition out of terminal status {src!r} to {dst!r}",
            details={"from_status": src, "to_status": dst},
        )

    allowed = ALLOWED_TRACK_TRANSITIONS.get(src, frozenset())
    if dst not in allowed:
        return TrackLayerFinding(
            code="disallowed_transition",
            severity=_SEVERITY_ERROR,
            subject=subject,
            message=f"Disallowed transition: {src} -> {dst}",
            details={
                "from_status": src,
                "to_status": dst,
                "allowed": sorted(allowed),
            },
        )

    return None


def verify_track_transitions(
    transitions: Sequence[Any],
    *,
    allow_self_transition: bool = False,
) -> TrackLayerVerificationReport:
    """Verify a sequence of track-layer status transition mappings."""
    findings: list[TrackLayerFinding] = []
    if not isinstance(transitions, Sequence) or isinstance(
        transitions, (str, bytes)
    ):
        findings.append(
            TrackLayerFinding(
                code="malformed_transition",
                severity=_SEVERITY_ERROR,
                subject="transitions",
                message="Transitions must be a sequence of mappings.",
            )
        )
        return _build_report(findings, checked_count=0)

    checked = 0
    for idx, entry in enumerate(transitions):
        checked += 1
        default_subject = f"transition[{idx}]"
        if not isinstance(entry, Mapping):
            findings.append(
                TrackLayerFinding(
                    code="malformed_transition",
                    severity=_SEVERITY_ERROR,
                    subject=default_subject,
                    message="Transition entry must be a mapping.",
                    details={"index": idx},
                )
            )
            continue

        item_id = ""
        for id_key in ("item_id", "id", "track_key"):
            raw_id = entry.get(id_key)
            if isinstance(raw_id, str) and raw_id.strip():
                item_id = raw_id.strip()
                break
        subject = item_id or default_subject

        if "from_status" in entry:
            from_status = entry["from_status"]
        elif "from" in entry:
            from_status = entry["from"]
        else:
            findings.append(
                TrackLayerFinding(
                    code="missing_transition_field",
                    severity=_SEVERITY_ERROR,
                    subject=subject,
                    message="Missing required field 'from_status' (or 'from').",
                    details={"field": "from_status", "index": idx},
                )
            )
            continue

        if "to_status" in entry:
            to_status = entry["to_status"]
        elif "to" in entry:
            to_status = entry["to"]
        else:
            findings.append(
                TrackLayerFinding(
                    code="missing_transition_field",
                    severity=_SEVERITY_ERROR,
                    subject=subject,
                    message="Missing required field 'to_status' (or 'to').",
                    details={"field": "to_status", "index": idx},
                )
            )
            continue

        finding = verify_track_transition(
            from_status,
            to_status,
            item_id=subject,
            allow_self_transition=allow_self_transition,
        )
        if finding is not None:
            findings.append(finding)

    return _build_report(findings, checked_count=checked)


def verify_epic_references(
    items: Sequence[Any],
    known_epics: Sequence[Any] | set[Any] | frozenset[Any] | None = None,
    *,
    require_epic_ref: bool = False,
    epic_states: Mapping[Any, Any] | None = None,
) -> TrackLayerVerificationReport:
    """Verify epic references on a sequence of track-layer items."""
    findings: list[TrackLayerFinding] = []
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        findings.append(
            TrackLayerFinding(
                code="malformed_item",
                severity=_SEVERITY_ERROR,
                subject="items",
                message="Items must be a sequence of mappings.",
            )
        )
        return _build_report(findings, checked_count=0)

    known_set = _normalize_known_epics(known_epics)
    state_map = _normalize_epic_states(epic_states)

    checked = 0
    for idx, item in enumerate(items):
        checked += 1
        if not isinstance(item, Mapping):
            findings.append(
                TrackLayerFinding(
                    code="malformed_item",
                    severity=_SEVERITY_ERROR,
                    subject=f"item[{idx}]",
                    message="Item must be a mapping.",
                    details={"index": idx},
                )
            )
            continue

        subject = _item_subject(item, idx)
        present, raw_ref = _extract_raw_epic_ref(item)

        if not present or raw_ref is None:
            if require_epic_ref:
                findings.append(
                    TrackLayerFinding(
                        code="missing_epic_ref",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message="Item is missing a required epic reference.",
                        details={"index": idx},
                    )
                )
            continue

        valid, epic_num = _parse_epic_number(raw_ref)
        if not valid or epic_num is None:
            findings.append(
                TrackLayerFinding(
                    code="invalid_epic_ref",
                    severity=_SEVERITY_ERROR,
                    subject=subject,
                    message=f"Invalid epic reference: {raw_ref!r}",
                    details={"epic_ref": raw_ref, "index": idx},
                )
            )
            continue

        if known_set is not None and epic_num not in known_set:
            findings.append(
                TrackLayerFinding(
                    code="dangling_epic_ref",
                    severity=_SEVERITY_ERROR,
                    subject=subject,
                    message=f"Epic reference #{epic_num} not found in known_epics.",
                    details={"epic_number": epic_num, "index": idx},
                )
            )

        if state_map is not None:
            state = state_map.get(epic_num)
            if state is not None and state in _INACTIVE_EPIC_STATES:
                findings.append(
                    TrackLayerFinding(
                        code="inactive_epic_ref",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Epic reference #{epic_num} is inactive ({state}).",
                        details={
                            "epic_number": epic_num,
                            "state": state,
                            "index": idx,
                        },
                    )
                )

    return _build_report(findings, checked_count=checked)


def verify_track_layer_state(
    items: Sequence[Any],
    *,
    known_epics: Sequence[Any] | set[Any] | frozenset[Any] | None = None,
    transitions: Sequence[Any] | None = None,
    require_epic_ref: bool = False,
    allow_self_transition: bool = False,
    epic_states: Mapping[Any, Any] | None = None,
) -> TrackLayerVerificationReport:
    """Verify state invariants across a sequence of track-layer items."""
    findings: list[TrackLayerFinding] = []
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        findings.append(
            TrackLayerFinding(
                code="malformed_item",
                severity=_SEVERITY_ERROR,
                subject="items",
                message="Items must be a sequence of mappings.",
            )
        )
        return _build_report(findings, checked_count=0)

    seen_fingerprints: set[str] = set()
    seen_track_keys: set[str] = set()
    seen_titles: set[str] = set()

    checked = 0
    for idx, item in enumerate(items):
        checked += 1
        if not isinstance(item, Mapping):
            findings.append(
                TrackLayerFinding(
                    code="malformed_item",
                    severity=_SEVERITY_ERROR,
                    subject=f"item[{idx}]",
                    message="Item must be a mapping.",
                    details={"index": idx},
                )
            )
            continue

        subject = _item_subject(item, idx)

        for req_field in _REQUIRED_ITEM_FIELDS:
            if req_field not in item:
                findings.append(
                    TrackLayerFinding(
                        code="missing_required_field",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Missing required field {req_field!r}.",
                        details={"field": req_field, "index": idx},
                    )
                )
                continue
            val = item[req_field]
            if req_field == "labels":
                if not isinstance(val, list) or len(val) == 0:
                    findings.append(
                        TrackLayerFinding(
                            code="missing_required_field",
                            severity=_SEVERITY_ERROR,
                            subject=subject,
                            message="Field 'labels' must be a non-empty list.",
                            details={"field": "labels", "index": idx},
                        )
                    )
            elif not isinstance(val, str) or not val.strip():
                findings.append(
                    TrackLayerFinding(
                        code="missing_required_field",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Field {req_field!r} must be a non-empty string.",
                        details={"field": req_field, "index": idx},
                    )
                )

        fingerprint = item.get("fingerprint")
        if isinstance(fingerprint, str) and fingerprint.strip():
            fp_clean = fingerprint.strip()
            if not _FINGERPRINT_RE.match(fp_clean):
                findings.append(
                    TrackLayerFinding(
                        code="invalid_fingerprint",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Invalid fingerprint format: {fp_clean!r}",
                        details={"fingerprint": fp_clean, "index": idx},
                    )
                )
            elif fp_clean.lower() in seen_fingerprints:
                findings.append(
                    TrackLayerFinding(
                        code="duplicate_fingerprint",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Duplicate fingerprint: {fp_clean!r}",
                        details={"fingerprint": fp_clean, "index": idx},
                    )
                )
            else:
                seen_fingerprints.add(fp_clean.lower())

        track_key = item.get("track_key")
        if isinstance(track_key, str) and track_key.strip():
            tk_clean = track_key.strip()
            if tk_clean in seen_track_keys:
                findings.append(
                    TrackLayerFinding(
                        code="duplicate_track_key",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Duplicate track_key: {tk_clean!r}",
                        details={"track_key": tk_clean, "index": idx},
                    )
                )
            else:
                seen_track_keys.add(tk_clean)

        title = item.get("title")
        if isinstance(title, str) and title.strip():
            norm_title = _normalize_title(title)
            if norm_title in seen_titles:
                findings.append(
                    TrackLayerFinding(
                        code="duplicate_title",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Duplicate normalized title: {title!r}",
                        details={"normalized_title": norm_title, "index": idx},
                    )
                )
            else:
                seen_titles.add(norm_title)

        if "signal_source" in item:
            sig_src = item["signal_source"]
            if not isinstance(sig_src, str) or sig_src.strip() not in VALID_SIGNAL_SOURCES:
                findings.append(
                    TrackLayerFinding(
                        code="invalid_signal_source",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Invalid signal_source: {sig_src!r}",
                        details={"signal_source": sig_src, "index": idx},
                    )
                )

        if "priority" in item:
            priority = item["priority"]
            if not isinstance(priority, str) or priority.strip() not in VALID_PRIORITIES:
                findings.append(
                    TrackLayerFinding(
                        code="invalid_priority",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Invalid priority: {priority!r}",
                        details={"priority": priority, "index": idx},
                    )
                )

        if "status" in item and item["status"] is not None:
            norm_status = _normalize_status(item["status"])
            if norm_status not in VALID_TRACK_STATUSES:
                findings.append(
                    TrackLayerFinding(
                        code="invalid_status",
                        severity=_SEVERITY_ERROR,
                        subject=subject,
                        message=f"Invalid status: {item['status']!r}",
                        details={"status": item["status"], "index": idx},
                    )
                )

        if item.get("bucket_a_clean") is False:
            findings.append(
                TrackLayerFinding(
                    code="hygiene_violation",
                    severity=_SEVERITY_ERROR,
                    subject=subject,
                    message="Item failed Bucket-A hygiene check (bucket_a_clean=False).",
                    details={"index": idx},
                )
            )

    epic_report = verify_epic_references(
        items,
        known_epics=known_epics,
        require_epic_ref=require_epic_ref,
        epic_states=epic_states,
    )
    findings.extend(epic_report.findings)

    if transitions is not None:
        trans_report = verify_track_transitions(
            transitions,
            allow_self_transition=allow_self_transition,
        )
        findings.extend(trans_report.findings)
        checked += trans_report.checked_count

    return _build_report(findings, checked_count=checked)


def verify_track_layer_plan(
    plan: Any,
    *,
    known_epics: Sequence[Any] | set[Any] | frozenset[Any] | None = None,
    transitions: Sequence[Any] | None = None,
    require_epic_ref: bool = False,
    allow_self_transition: bool = False,
    epic_states: Mapping[Any, Any] | None = None,
) -> TrackLayerVerificationReport:
    """Verify a roadmap track-layer replenishment plan mapping."""
    findings: list[TrackLayerFinding] = []
    if not isinstance(plan, Mapping):
        findings.append(
            TrackLayerFinding(
                code="malformed_plan",
                severity=_SEVERITY_ERROR,
                subject="plan",
                message="Plan must be a mapping.",
            )
        )
        return _build_report(findings, checked_count=0)

    checked = 1

    schema_version = plan.get("schema_version")
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        findings.append(
            TrackLayerFinding(
                code="unsupported_schema_version",
                severity=_SEVERITY_ERROR,
                subject="plan",
                message=f"Unsupported schema_version: {schema_version!r}",
                details={
                    "schema_version": schema_version,
                    "supported": sorted(SUPPORTED_SCHEMA_VERSIONS),
                },
            )
        )

    deficit_val: int | None = None
    runway = plan.get("runway")
    if not isinstance(runway, Mapping):
        findings.append(
            TrackLayerFinding(
                code="missing_runway",
                severity=_SEVERITY_ERROR,
                subject="runway",
                message="Plan is missing a valid 'runway' mapping.",
            )
        )
    else:
        valid_metrics: dict[str, int] = {}
        for field_name in _REQUIRED_RUNWAY_INT_FIELDS:
            if field_name not in runway:
                findings.append(
                    TrackLayerFinding(
                        code="missing_required_field",
                        severity=_SEVERITY_ERROR,
                        subject="runway",
                        message=f"Runway missing required field {field_name!r}.",
                        details={"field": field_name},
                    )
                )
                continue
            val = runway[field_name]
            if not _is_non_negative_int(val):
                findings.append(
                    TrackLayerFinding(
                        code="invalid_runway_metric",
                        severity=_SEVERITY_ERROR,
                        subject="runway",
                        message=f"Runway metric {field_name!r} must be a non-negative int.",
                        details={"field": field_name, "value": val},
                    )
                )
                continue
            valid_metrics[field_name] = val

        if "needs_replenishment" not in runway:
            findings.append(
                TrackLayerFinding(
                    code="missing_required_field",
                    severity=_SEVERITY_ERROR,
                    subject="runway",
                    message="Runway missing required field 'needs_replenishment'.",
                    details={"field": "needs_replenishment"},
                )
            )
        elif not isinstance(runway["needs_replenishment"], bool):
            findings.append(
                TrackLayerFinding(
                    code="invalid_runway_metric",
                    severity=_SEVERITY_ERROR,
                    subject="runway",
                    message="Runway field 'needs_replenishment' must be a bool.",
                    details={
                        "field": "needs_replenishment",
                        "value": runway["needs_replenishment"],
                    },
                )
            )

        if "deficit" in valid_metrics:
            deficit_val = valid_metrics["deficit"]

        if (
            "deficit" in valid_metrics
            and "low_water_mark" in valid_metrics
            and "ready_count" in valid_metrics
        ):
            expected_deficit = max(
                0, valid_metrics["low_water_mark"] - valid_metrics["ready_count"]
            )
            if valid_metrics["deficit"] != expected_deficit:
                findings.append(
                    TrackLayerFinding(
                        code="runway_deficit_mismatch",
                        severity=_SEVERITY_ERROR,
                        subject="runway",
                        message=(
                            f"Runway deficit {valid_metrics['deficit']} != "
                            f"expected {expected_deficit}."
                        ),
                        details={
                            "deficit": valid_metrics["deficit"],
                            "expected_deficit": expected_deficit,
                        },
                    )
                )

        if "deficit" in valid_metrics and isinstance(
            runway.get("needs_replenishment"), bool
        ):
            expected_needs = valid_metrics["deficit"] > 0
            if runway["needs_replenishment"] != expected_needs:
                findings.append(
                    TrackLayerFinding(
                        code="runway_needs_replenishment_mismatch",
                        severity=_SEVERITY_ERROR,
                        subject="runway",
                        message=(
                            f"Runway needs_replenishment "
                            f"{runway['needs_replenishment']} != expected {expected_needs}."
                        ),
                        details={
                            "needs_replenishment": runway["needs_replenishment"],
                            "expected": expected_needs,
                        },
                    )
                )

        sum_keys = (
            "ready_count",
            "in_progress_count",
            "epics_open",
            "decisions_open",
            "blocked_count",
        )
        if "open_total" in valid_metrics and all(
            k in valid_metrics for k in sum_keys
        ):
            expected_total = sum(valid_metrics[k] for k in sum_keys)
            if valid_metrics["open_total"] != expected_total:
                findings.append(
                    TrackLayerFinding(
                        code="runway_count_inconsistent",
                        severity=_SEVERITY_ERROR,
                        subject="runway",
                        message=(
                            f"Runway open_total {valid_metrics['open_total']} != "
                            f"component sum {expected_total}."
                        ),
                        details={
                            "open_total": valid_metrics["open_total"],
                            "component_sum": expected_total,
                        },
                    )
                )

    signals = plan.get("signals")
    if isinstance(signals, Mapping):
        for sig_name, sig_entry in signals.items():
            if not isinstance(sig_entry, Mapping):
                findings.append(
                    TrackLayerFinding(
                        code="invalid_signal_entry",
                        severity=_SEVERITY_ERROR,
                        subject=f"signals.{sig_name}",
                        message=f"Signal entry {sig_name!r} must be a mapping.",
                    )
                )
                continue
            status = sig_entry.get("status")
            if not isinstance(status, str) or status.strip() not in VALID_SIGNAL_STATUSES:
                findings.append(
                    TrackLayerFinding(
                        code="invalid_signal_status",
                        severity=_SEVERITY_ERROR,
                        subject=f"signals.{sig_name}",
                        message=f"Invalid signal status: {status!r}",
                        details={"status": status},
                    )
                )
            if "count" in sig_entry and not _is_non_negative_int(sig_entry["count"]):
                findings.append(
                    TrackLayerFinding(
                        code="invalid_signal_count",
                        severity=_SEVERITY_ERROR,
                        subject=f"signals.{sig_name}",
                        message=f"Signal count must be a non-negative int: {sig_entry['count']!r}",
                        details={"count": sig_entry["count"]},
                    )
                )
    elif signals is not None:
        findings.append(
            TrackLayerFinding(
                code="invalid_signal_entry",
                severity=_SEVERITY_ERROR,
                subject="signals",
                message="Plan 'signals' must be a mapping.",
            )
        )

    plan_epic = plan.get("epic")
    if "epic" in plan and plan_epic is not None:
        is_draft_epic = (
            isinstance(plan_epic, Mapping)
            and plan_epic.get("number") is None
            and plan_epic.get("id") is None
        )
        if not is_draft_epic:
            valid_epic, epic_num = _parse_epic_number(plan_epic)
            if not valid_epic or epic_num is None:
                findings.append(
                    TrackLayerFinding(
                        code="invalid_epic_ref",
                        severity=_SEVERITY_ERROR,
                        subject="plan.epic",
                        message=f"Invalid plan epic reference: {plan_epic!r}",
                        details={"epic": plan_epic},
                    )
                )
            else:
                known_set = _normalize_known_epics(known_epics)
                if known_set is not None and epic_num not in known_set:
                    findings.append(
                        TrackLayerFinding(
                            code="dangling_epic_ref",
                            severity=_SEVERITY_ERROR,
                            subject="plan.epic",
                            message=f"Plan epic #{epic_num} not found in known_epics.",
                            details={"epic_number": epic_num},
                        )
                    )
        if isinstance(plan_epic, Mapping) and plan_epic.get("bucket_a_clean") is False:
            findings.append(
                TrackLayerFinding(
                    code="hygiene_violation",
                    severity=_SEVERITY_ERROR,
                    subject="plan.epic",
                    message="Plan epic failed Bucket-A hygiene check (bucket_a_clean=False).",
                )
            )

    proposals = plan.get("proposals")
    if proposals is not None:
        if not isinstance(proposals, Sequence) or isinstance(
            proposals, (str, bytes)
        ):
            findings.append(
                TrackLayerFinding(
                    code="malformed_proposals",
                    severity=_SEVERITY_ERROR,
                    subject="proposals",
                    message="Plan 'proposals' must be a sequence of mappings.",
                )
            )
        else:
            if deficit_val is not None and len(proposals) > deficit_val:
                findings.append(
                    TrackLayerFinding(
                        code="proposal_exceeds_deficit",
                        severity=_SEVERITY_ERROR,
                        subject="proposals",
                        message=(
                            f"Proposal count {len(proposals)} exceeds runway "
                            f"deficit {deficit_val}."
                        ),
                        details={
                            "proposal_count": len(proposals),
                            "deficit": deficit_val,
                        },
                    )
                )
            state_report = verify_track_layer_state(
                proposals,
                known_epics=known_epics,
                require_epic_ref=require_epic_ref,
                epic_states=epic_states,
            )
            findings.extend(state_report.findings)
            checked += state_report.checked_count

    hygiene = plan.get("hygiene")
    if isinstance(hygiene, Mapping) and hygiene.get("bucket_a_verified") is False:
        findings.append(
            TrackLayerFinding(
                code="hygiene_violation",
                severity=_SEVERITY_ERROR,
                subject="hygiene",
                message="Plan hygiene check failed (bucket_a_verified=False).",
            )
        )

    if transitions is not None:
        trans_report = verify_track_transitions(
            transitions,
            allow_self_transition=allow_self_transition,
        )
        findings.extend(trans_report.findings)
        checked += trans_report.checked_count

    return _build_report(findings, checked_count=checked)
