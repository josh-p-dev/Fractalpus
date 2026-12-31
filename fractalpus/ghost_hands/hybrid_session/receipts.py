# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Fail-closed receipt schema and validators for hybrid browser+native sessions."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SCHEMA_VERSION = "HybridSessionReceiptV1"
VALID_SURFACES = frozenset({"cdp", "native", "handoff", "focus", "teardown"})
VALID_STATUSES = frozenset({"ok", "error", "abstained"})
VALID_PROVENANCES = frozenset({"live_execution", "dry_run", "synthetic_test"})
VALID_BACKENDS = frozenset({"hdesk", "xvfb", "macos_spaces", "isolated_virtual"})
VALID_DIRECTIONS = frozenset(
    {"browser_to_native", "native_to_browser", "clipboard_write", "clipboard_read"}
)
VALID_HANDOFF_KINDS = frozenset({"file", "clipboard"})

__all__ = [
    "SCHEMA_VERSION",
    "VALID_BACKENDS",
    "VALID_DIRECTIONS",
    "VALID_HANDOFF_KINDS",
    "VALID_PROVENANCES",
    "VALID_STATUSES",
    "VALID_SURFACES",
    "FocusSwitchRecord",
    "HandoffTransferRecord",
    "HybridActionStep",
    "HybridSessionReceiptV1",
    "TeardownAudit",
    "build_receipt",
    "validate_receipt_dict",
]


def _fail(msg: str) -> None:
    raise ValueError(msg)


def _require_mapping(data: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(data, Mapping):
        _fail(f"{label} must be a mapping, got {type(data).__name__}")
    return data


def _require_field(data: Mapping[str, Any], key: str, label: str) -> Any:
    if key not in data:
        raise ValueError(f"{label} missing required field {key!r}")
    return data[key]


def _require_strict_int(value: Any, field: str, *, min_value: int | None = None) -> int:
    if type(value) is not int:
        raise ValueError(f"{field} must be an int (not bool), got {type(value).__name__}")
    if min_value is not None and value < min_value:
        raise ValueError(f"{field} must be >= {min_value}, got {value}")
    return value


def _require_bool(value: Any, field: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{field} must be a bool, got {type(value).__name__}")
    return value


def _require_number(value: Any, field: str, *, min_value: float | None = None) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{field} must be a number, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{field} must be finite, got {value!r}")
    if min_value is not None and fval < min_value:
        raise ValueError(f"{field} must be >= {min_value}, got {fval}")
    return fval


def _require_str(value: Any, field: str, *, non_empty: bool = False) -> str:
    if not isinstance(value, str):
        _fail(f"{field} must be a str, got {type(value).__name__}")
    if non_empty and not value.strip():
        _fail(f"{field} must be a non-empty str")
    return value


def _require_optional_str(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _fail(f"{field} must be str or None, got {type(value).__name__}")
    return value


def _require_enum(value: Any, field: str, allowed: frozenset[str]) -> str:
    sval = _require_str(value, field, non_empty=True)
    if sval not in allowed:
        raise ValueError(f"{field} must be one of {sorted(allowed)}, got {sval!r}")
    return sval


@dataclass(frozen=True)
class HybridActionStep:
    step_index: int
    surface: str
    action: str
    target_id: str
    status: str
    simulated: bool
    provenance: str
    elapsed_ms: float
    detail: str | None = None
    error: str | None = None

    def __post_init__(self) -> None:
        _require_strict_int(self.step_index, "step_index", min_value=0)
        _require_enum(self.surface, "surface", VALID_SURFACES)
        _require_str(self.action, "action", non_empty=True)
        _require_str(self.target_id, "target_id")
        _require_enum(self.status, "status", VALID_STATUSES)
        _require_bool(self.simulated, "simulated")
        _require_enum(self.provenance, "provenance", VALID_PROVENANCES)
        if self.simulated and self.provenance == "live_execution":
            raise ValueError("simulated=True cannot have provenance='live_execution'")
        _require_number(self.elapsed_ms, "elapsed_ms", min_value=0.0)
        _require_optional_str(self.detail, "detail")
        _require_optional_str(self.error, "error")

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "surface": self.surface,
            "action": self.action,
            "target_id": self.target_id,
            "status": self.status,
            "simulated": self.simulated,
            "provenance": self.provenance,
            "elapsed_ms": float(self.elapsed_ms),
            "detail": self.detail,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HybridActionStep:
        d = _require_mapping(data, "HybridActionStep")
        return cls(
            step_index=_require_strict_int(
                _require_field(d, "step_index", "HybridActionStep"), "step_index", min_value=0
            ),
            surface=_require_enum(
                _require_field(d, "surface", "HybridActionStep"), "surface", VALID_SURFACES
            ),
            action=_require_str(
                _require_field(d, "action", "HybridActionStep"), "action", non_empty=True
            ),
            target_id=_require_str(
                _require_field(d, "target_id", "HybridActionStep"), "target_id"
            ),
            status=_require_enum(
                _require_field(d, "status", "HybridActionStep"), "status", VALID_STATUSES
            ),
            simulated=_require_bool(
                _require_field(d, "simulated", "HybridActionStep"), "simulated"
            ),
            provenance=_require_enum(
                _require_field(d, "provenance", "HybridActionStep"),
                "provenance",
                VALID_PROVENANCES,
            ),
            elapsed_ms=_require_number(
                _require_field(d, "elapsed_ms", "HybridActionStep"), "elapsed_ms", min_value=0.0
            ),
            detail=_require_optional_str(d.get("detail"), "detail"),
            error=_require_optional_str(d.get("error"), "error"),
        )


@dataclass(frozen=True)
class FocusSwitchRecord:
    sequence: int
    from_surface: str
    to_surface: str
    target_id: str
    focus_intact: bool
    primary_desktop_changed: bool
    restored: bool
    violation_reason: str | None = None
    timestamp: float = 0.0

    def __post_init__(self) -> None:
        _require_strict_int(self.sequence, "sequence", min_value=0)
        _require_str(self.from_surface, "from_surface", non_empty=True)
        _require_str(self.to_surface, "to_surface", non_empty=True)
        _require_str(self.target_id, "target_id")
        _require_bool(self.focus_intact, "focus_intact")
        _require_bool(self.primary_desktop_changed, "primary_desktop_changed")
        _require_bool(self.restored, "restored")
        _require_optional_str(self.violation_reason, "violation_reason")
        _require_number(self.timestamp, "timestamp", min_value=0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sequence": self.sequence,
            "from_surface": self.from_surface,
            "to_surface": self.to_surface,
            "target_id": self.target_id,
            "focus_intact": self.focus_intact,
            "primary_desktop_changed": self.primary_desktop_changed,
            "restored": self.restored,
            "violation_reason": self.violation_reason,
            "timestamp": float(self.timestamp),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FocusSwitchRecord:
        d = _require_mapping(data, "FocusSwitchRecord")
        return cls(
            sequence=_require_strict_int(
                _require_field(d, "sequence", "FocusSwitchRecord"), "sequence", min_value=0
            ),
            from_surface=_require_str(
                _require_field(d, "from_surface", "FocusSwitchRecord"),
                "from_surface",
                non_empty=True,
            ),
            to_surface=_require_str(
                _require_field(d, "to_surface", "FocusSwitchRecord"),
                "to_surface",
                non_empty=True,
            ),
            target_id=_require_str(
                _require_field(d, "target_id", "FocusSwitchRecord"), "target_id"
            ),
            focus_intact=_require_bool(
                _require_field(d, "focus_intact", "FocusSwitchRecord"), "focus_intact"
            ),
            primary_desktop_changed=_require_bool(
                _require_field(d, "primary_desktop_changed", "FocusSwitchRecord"),
                "primary_desktop_changed",
            ),
            restored=_require_bool(
                _require_field(d, "restored", "FocusSwitchRecord"), "restored"
            ),
            violation_reason=_require_optional_str(d.get("violation_reason"), "violation_reason"),
            timestamp=_require_number(d.get("timestamp", 0.0), "timestamp", min_value=0.0),
        )


@dataclass(frozen=True)
class HandoffTransferRecord:
    transfer_id: str
    direction: str
    kind: str
    byte_count: int
    sha256: str
    verified: bool
    relative_name: str
    timestamp: float = 0.0

    def __post_init__(self) -> None:
        _require_str(self.transfer_id, "transfer_id", non_empty=True)
        _require_enum(self.direction, "direction", VALID_DIRECTIONS)
        _require_enum(self.kind, "kind", VALID_HANDOFF_KINDS)
        _require_strict_int(self.byte_count, "byte_count", min_value=0)
        sha = _require_str(self.sha256, "sha256", non_empty=True)
        if len(sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in sha):
            raise ValueError(f"sha256 must be a 64-char hex digest, got {sha!r}")
        _require_bool(self.verified, "verified")
        _require_str(self.relative_name, "relative_name")
        _require_number(self.timestamp, "timestamp", min_value=0.0)

    def to_dict(self) -> dict[str, Any]:
        return {
            "transfer_id": self.transfer_id,
            "direction": self.direction,
            "kind": self.kind,
            "byte_count": self.byte_count,
            "sha256": self.sha256,
            "verified": self.verified,
            "relative_name": self.relative_name,
            "timestamp": float(self.timestamp),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HandoffTransferRecord:
        d = _require_mapping(data, "HandoffTransferRecord")
        return cls(
            transfer_id=_require_str(
                _require_field(d, "transfer_id", "HandoffTransferRecord"),
                "transfer_id",
                non_empty=True,
            ),
            direction=_require_enum(
                _require_field(d, "direction", "HandoffTransferRecord"),
                "direction",
                VALID_DIRECTIONS,
            ),
            kind=_require_enum(
                _require_field(d, "kind", "HandoffTransferRecord"),
                "kind",
                VALID_HANDOFF_KINDS,
            ),
            byte_count=_require_strict_int(
                _require_field(d, "byte_count", "HandoffTransferRecord"),
                "byte_count",
                min_value=0,
            ),
            sha256=_require_str(
                _require_field(d, "sha256", "HandoffTransferRecord"), "sha256", non_empty=True
            ),
            verified=_require_bool(
                _require_field(d, "verified", "HandoffTransferRecord"), "verified"
            ),
            relative_name=_require_str(
                _require_field(d, "relative_name", "HandoffTransferRecord"), "relative_name"
            ),
            timestamp=_require_number(d.get("timestamp", 0.0), "timestamp", min_value=0.0),
        )


@dataclass(frozen=True)
class TeardownAudit:
    reason: str
    resources_registered: int
    resources_closed: int
    user_tabs_preserved: int
    errors: int
    leaked_resources: int
    leaked_details: tuple[str, ...] = ()
    temp_dirs_remaining: int = 0
    processes_remaining: int = 0
    desktops_remaining: int = 0
    handles_remaining: int = 0
    entries: tuple[dict[str, Any], ...] = ()
    clipboard_cleared: bool = True
    teardown_errors: tuple[str, ...] = ()
    clean_teardown: bool = True

    def __post_init__(self) -> None:
        _require_str(self.reason, "reason", non_empty=True)
        _require_strict_int(self.resources_registered, "resources_registered", min_value=0)
        _require_strict_int(self.resources_closed, "resources_closed", min_value=0)
        _require_strict_int(self.user_tabs_preserved, "user_tabs_preserved", min_value=0)
        _require_strict_int(self.errors, "errors", min_value=0)
        _require_strict_int(self.leaked_resources, "leaked_resources", min_value=0)
        _require_strict_int(self.temp_dirs_remaining, "temp_dirs_remaining", min_value=0)
        _require_strict_int(self.processes_remaining, "processes_remaining", min_value=0)
        _require_strict_int(self.desktops_remaining, "desktops_remaining", min_value=0)
        _require_strict_int(self.handles_remaining, "handles_remaining", min_value=0)
        _require_bool(self.clipboard_cleared, "clipboard_cleared")
        _require_bool(self.clean_teardown, "clean_teardown")
        if not isinstance(self.leaked_details, tuple):
            _fail("leaked_details must be a tuple of str")
        for item in self.leaked_details:
            if not isinstance(item, str):
                _fail("leaked_details entries must be str")
        if not isinstance(self.teardown_errors, tuple):
            _fail("teardown_errors must be a tuple of str")
        for item in self.teardown_errors:
            if not isinstance(item, str):
                _fail("teardown_errors entries must be str")
        if not isinstance(self.entries, tuple):
            _fail("entries must be a tuple of dict")
        for entry in self.entries:
            if not isinstance(entry, dict):
                _fail("entries items must be dict")

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "resources_registered": self.resources_registered,
            "resources_closed": self.resources_closed,
            "user_tabs_preserved": self.user_tabs_preserved,
            "errors": self.errors,
            "leaked_resources": self.leaked_resources,
            "leaked_details": list(self.leaked_details),
            "temp_dirs_remaining": self.temp_dirs_remaining,
            "processes_remaining": self.processes_remaining,
            "desktops_remaining": self.desktops_remaining,
            "handles_remaining": self.handles_remaining,
            "entries": [dict(e) for e in self.entries],
            "clipboard_cleared": self.clipboard_cleared,
            "teardown_errors": list(self.teardown_errors),
            "clean_teardown": self.clean_teardown,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TeardownAudit:
        d = _require_mapping(data, "TeardownAudit")
        raw_details = d.get("leaked_details", ())
        if isinstance(raw_details, (str, bytes)) or not isinstance(raw_details, Sequence):
            _fail("leaked_details must be a sequence of str")
        leaked_details = tuple(_require_str(x, "leaked_details[]") for x in raw_details)

        raw_teardown_errors = d.get("teardown_errors", ())
        if isinstance(raw_teardown_errors, (str, bytes)) or not isinstance(
            raw_teardown_errors, Sequence
        ):
            _fail("teardown_errors must be a sequence of str")
        teardown_errors = tuple(
            _require_str(x, "teardown_errors[]") for x in raw_teardown_errors
        )

        raw_entries = d.get("entries", ())
        if isinstance(raw_entries, (str, bytes)) or not isinstance(raw_entries, Sequence):
            _fail("entries must be a sequence of mappings")
        entries = tuple(dict(_require_mapping(x, "entries[]")) for x in raw_entries)

        errors_val = _require_strict_int(
            _require_field(d, "errors", "TeardownAudit"), "errors", min_value=0
        )
        leaked_val = _require_strict_int(
            _require_field(d, "leaked_resources", "TeardownAudit"),
            "leaked_resources",
            min_value=0,
        )
        clipboard_cleared = _require_bool(
            d.get("clipboard_cleared", True), "clipboard_cleared"
        )
        default_clean = errors_val == 0 and leaked_val == 0 and clipboard_cleared
        clean_teardown = _require_bool(
            d.get("clean_teardown", default_clean), "clean_teardown"
        )

        return cls(
            reason=_require_str(
                _require_field(d, "reason", "TeardownAudit"), "reason", non_empty=True
            ),
            resources_registered=_require_strict_int(
                _require_field(d, "resources_registered", "TeardownAudit"),
                "resources_registered",
                min_value=0,
            ),
            resources_closed=_require_strict_int(
                _require_field(d, "resources_closed", "TeardownAudit"),
                "resources_closed",
                min_value=0,
            ),
            user_tabs_preserved=_require_strict_int(
                _require_field(d, "user_tabs_preserved", "TeardownAudit"),
                "user_tabs_preserved",
                min_value=0,
            ),
            errors=errors_val,
            leaked_resources=leaked_val,
            leaked_details=leaked_details,
            temp_dirs_remaining=_require_strict_int(
                d.get("temp_dirs_remaining", 0), "temp_dirs_remaining", min_value=0
            ),
            processes_remaining=_require_strict_int(
                d.get("processes_remaining", 0), "processes_remaining", min_value=0
            ),
            desktops_remaining=_require_strict_int(
                d.get("desktops_remaining", 0), "desktops_remaining", min_value=0
            ),
            handles_remaining=_require_strict_int(
                d.get("handles_remaining", 0), "handles_remaining", min_value=0
            ),
            entries=entries,
            clipboard_cleared=clipboard_cleared,
            teardown_errors=teardown_errors,
            clean_teardown=clean_teardown,
        )


@dataclass(frozen=True)
class HybridSessionReceiptV1:
    schema_version: str
    session_id: str
    backend: str
    desktop_id: str
    fencing_token: int
    simulated: bool
    provenance: str
    started_at: float
    completed_at: float
    steps: tuple[HybridActionStep, ...]
    focus_switches: tuple[FocusSwitchRecord, ...]
    handoffs: tuple[HandoffTransferRecord, ...]
    focus_stolen: int
    focus_intact: bool
    teardown: TeardownAudit
    ok: bool
    error: str | None = None

    def __post_init__(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {SCHEMA_VERSION!r}, got {self.schema_version!r}"
            )
        _require_str(self.session_id, "session_id", non_empty=True)
        _require_enum(self.backend, "backend", VALID_BACKENDS)
        _require_str(self.desktop_id, "desktop_id", non_empty=True)
        _require_strict_int(self.fencing_token, "fencing_token", min_value=0)
        _require_bool(self.simulated, "simulated")
        _require_enum(self.provenance, "provenance", VALID_PROVENANCES)
        if self.simulated and self.provenance == "live_execution":
            raise ValueError("simulated=True cannot have provenance='live_execution'")
        started = _require_number(self.started_at, "started_at", min_value=0.0)
        completed = _require_number(self.completed_at, "completed_at", min_value=0.0)
        if completed < started:
            raise ValueError(
                f"completed_at ({completed}) must be >= started_at ({started})"
            )
        if not isinstance(self.steps, tuple) or not all(
            isinstance(s, HybridActionStep) for s in self.steps
        ):
            raise ValueError("steps must be a tuple of HybridActionStep")
        if not isinstance(self.focus_switches, tuple) or not all(
            isinstance(f, FocusSwitchRecord) for f in self.focus_switches
        ):
            raise ValueError("focus_switches must be a tuple of FocusSwitchRecord")
        if not isinstance(self.handoffs, tuple) or not all(
            isinstance(h, HandoffTransferRecord) for h in self.handoffs
        ):
            raise ValueError("handoffs must be a tuple of HandoffTransferRecord")
        _require_strict_int(self.focus_stolen, "focus_stolen", min_value=0)
        _require_bool(self.focus_intact, "focus_intact")
        if not isinstance(self.teardown, TeardownAudit):
            _fail(f"teardown must be TeardownAudit, got {type(self.teardown).__name__}")
        _require_bool(self.ok, "ok")
        _require_optional_str(self.error, "error")
        if self.ok:
            if any(s.status != "ok" for s in self.steps):
                raise ValueError("ok=True is invalid when any step has status != 'ok'")
            if self.focus_stolen > 0 or not self.focus_intact:
                raise ValueError("ok=True is invalid when focus was stolen or not intact")
            if (
                self.teardown.leaked_resources > 0
                or self.teardown.errors > 0
                or not self.teardown.clean_teardown
                or not self.teardown.clipboard_cleared
            ):
                raise ValueError("ok=True is invalid when teardown had errors or leaks")
            if self.error is not None:
                raise ValueError("ok=True is invalid when error is set")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "backend": self.backend,
            "desktop_id": self.desktop_id,
            "fencing_token": self.fencing_token,
            "simulated": self.simulated,
            "provenance": self.provenance,
            "started_at": float(self.started_at),
            "completed_at": float(self.completed_at),
            "steps": [s.to_dict() for s in self.steps],
            "focus_switches": [f.to_dict() for f in self.focus_switches],
            "handoffs": [h.to_dict() for h in self.handoffs],
            "focus_stolen": self.focus_stolen,
            "focus_intact": self.focus_intact,
            "teardown": self.teardown.to_dict(),
            "ok": self.ok,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HybridSessionReceiptV1:
        d = _require_mapping(data, "HybridSessionReceiptV1")
        raw_steps = _require_field(d, "steps", "HybridSessionReceiptV1")
        if isinstance(raw_steps, (str, bytes)) or not isinstance(raw_steps, Sequence):
            _fail("steps must be a sequence")
        steps = tuple(HybridActionStep.from_dict(x) for x in raw_steps)

        raw_focus = _require_field(d, "focus_switches", "HybridSessionReceiptV1")
        if isinstance(raw_focus, (str, bytes)) or not isinstance(raw_focus, Sequence):
            _fail("focus_switches must be a sequence")
        focus_switches = tuple(FocusSwitchRecord.from_dict(x) for x in raw_focus)

        raw_handoffs = _require_field(d, "handoffs", "HybridSessionReceiptV1")
        if isinstance(raw_handoffs, (str, bytes)) or not isinstance(raw_handoffs, Sequence):
            _fail("handoffs must be a sequence")
        handoffs = tuple(HandoffTransferRecord.from_dict(x) for x in raw_handoffs)

        teardown = TeardownAudit.from_dict(
            _require_field(d, "teardown", "HybridSessionReceiptV1")
        )

        return cls(
            schema_version=_require_str(
                _require_field(d, "schema_version", "HybridSessionReceiptV1"),
                "schema_version",
                non_empty=True,
            ),
            session_id=_require_str(
                _require_field(d, "session_id", "HybridSessionReceiptV1"),
                "session_id",
                non_empty=True,
            ),
            backend=_require_enum(
                _require_field(d, "backend", "HybridSessionReceiptV1"),
                "backend",
                VALID_BACKENDS,
            ),
            desktop_id=_require_str(
                _require_field(d, "desktop_id", "HybridSessionReceiptV1"),
                "desktop_id",
                non_empty=True,
            ),
            fencing_token=_require_strict_int(
                _require_field(d, "fencing_token", "HybridSessionReceiptV1"),
                "fencing_token",
                min_value=0,
            ),
            simulated=_require_bool(
                _require_field(d, "simulated", "HybridSessionReceiptV1"), "simulated"
            ),
            provenance=_require_enum(
                _require_field(d, "provenance", "HybridSessionReceiptV1"),
                "provenance",
                VALID_PROVENANCES,
            ),
            started_at=_require_number(
                _require_field(d, "started_at", "HybridSessionReceiptV1"),
                "started_at",
                min_value=0.0,
            ),
            completed_at=_require_number(
                _require_field(d, "completed_at", "HybridSessionReceiptV1"),
                "completed_at",
                min_value=0.0,
            ),
            steps=steps,
            focus_switches=focus_switches,
            handoffs=handoffs,
            focus_stolen=_require_strict_int(
                _require_field(d, "focus_stolen", "HybridSessionReceiptV1"),
                "focus_stolen",
                min_value=0,
            ),
            focus_intact=_require_bool(
                _require_field(d, "focus_intact", "HybridSessionReceiptV1"), "focus_intact"
            ),
            teardown=teardown,
            ok=_require_bool(_require_field(d, "ok", "HybridSessionReceiptV1"), "ok"),
            error=_require_optional_str(d.get("error"), "error"),
        )


def validate_receipt_dict(data: Mapping[str, Any]) -> HybridSessionReceiptV1:
    """Fail-closed validation of a raw mapping into a HybridSessionReceiptV1."""
    return HybridSessionReceiptV1.from_dict(data)


def build_receipt(
    *,
    session_id: str,
    backend: str,
    desktop_id: str,
    fencing_token: int,
    simulated: bool,
    provenance: str,
    started_at: float,
    completed_at: float,
    steps: Sequence[HybridActionStep],
    focus_switches: Sequence[FocusSwitchRecord],
    handoffs: Sequence[HandoffTransferRecord],
    focus_stolen: int,
    focus_intact: bool,
    teardown: TeardownAudit,
    ok: bool,
    error: str | None = None,
) -> HybridSessionReceiptV1:
    """Construct and validate a HybridSessionReceiptV1."""
    return HybridSessionReceiptV1(
        schema_version=SCHEMA_VERSION,
        session_id=session_id,
        backend=backend,
        desktop_id=desktop_id,
        fencing_token=fencing_token,
        simulated=simulated,
        provenance=provenance,
        started_at=started_at,
        completed_at=completed_at,
        steps=tuple(steps),
        focus_switches=tuple(focus_switches),
        handoffs=tuple(handoffs),
        focus_stolen=focus_stolen,
        focus_intact=focus_intact,
        teardown=teardown,
        ok=ok,
        error=error,
    )
