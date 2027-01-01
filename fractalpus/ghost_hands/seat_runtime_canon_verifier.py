"""Canon Law 1 hardware-only seat dispatch and isolated teardown verifier (HS-1, #9358).

Enforces Canon Law 1 fail-closed for Ghost Hands seat runtime operations:
1. Deterministically catches synthetic bypass flags/markers (CDP JS injection,
   ``Runtime.evaluate``, ``WM_SETTEXT``, headless/background flags, RPC/CLI
   bypasses, ``bpy``, ``fluidsynth``, ``reaper -renderproject``, ``urllib``/``curl``,
   and AX/UIA write markers) across dispatch events, commands, metadata, and
   config payloads.
2. Verifies hardware-only OS input dispatch (supported mouse/keyboard hardware
   event kinds, hardware transport paths, and isolated desktop index >= 2).
3. Verifies isolated teardown: deterministically catches leaked seats,
   unreleased registry entries, non-terminal guard states, lingering handles,
   processes, or displays, and focus/Desktop-1 bleed.
4. Emits immutable report dataclasses sealed with UTC timestamps
   (``datetime.timezone.utc``) and a canonical ``SHA-384`` digest.

Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "ALLOWED_HARDWARE_EVENT_KINDS",
    "ALLOWED_HARDWARE_PATHS",
    "BYPASS_PATTERNS",
    "TERMINAL_GUARD_STATES",
    "SeatDispatchVerificationReport",
    "SeatRuntimeCanonReport",
    "SeatRuntimeViolation",
    "SeatTeardownVerificationReport",
    "detect_seat_runtime_bypass_markers",
    "verify_seat_dispatch_canon",
    "verify_seat_runtime_canon",
    "verify_seat_teardown_isolation",
]

ALLOWED_HARDWARE_EVENT_KINDS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_down",
        "mouse_up",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "text_type",
    }
)

ALLOWED_HARDWARE_PATHS: frozenset[str] = frozenset(
    {
        "win32_sendinput",
        "x11_xtest_xdotool",
        "os_hardware",
        "hardware",
        "hardware_input",
        "sendinput",
        "evdev",
        "uinput",
        "cgevent",
    }
)

TERMINAL_GUARD_STATES: frozenset[str] = frozenset(
    {
        "released",
        "faulted",
        "closed",
        "terminated",
    }
)

BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "BYPASS_CDP_JS",
        re.compile(
            r"\b(?:cdp[_-]?js|cdp[_-]?js[_-]?inject|cdp[_-]?evaluate|js[_-]?inject|chrome_devtools_protocol)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "BYPASS_RUNTIME_EVALUATE",
        re.compile(r"runtime\.evaluate", re.IGNORECASE),
    ),
    (
        "BYPASS_WM_SETTEXT",
        re.compile(r"\bwm_settext\b", re.IGNORECASE),
    ),
    (
        "BYPASS_HEADLESS",
        re.compile(r"(?:^|\s|--)\bheadless\b|(?:^|\s)--background(?:\s|$)", re.IGNORECASE),
    ),
    (
        "BYPASS_RPC",
        re.compile(
            r"\b(?:rpc[_-]?bypass|private[_\s-]+rpc|private[_\s-]+osc|osc[_-]?bypass)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "BYPASS_CLI",
        re.compile(
            r"\bcli[_-]?bypass\b|reaper\s+-renderproject|(?:^|\s)-renderproject(?:\s|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "BYPASS_BPY",
        re.compile(r"\bbpy\b|blender\s+--background", re.IGNORECASE),
    ),
    (
        "BYPASS_FLUIDSYNTH",
        re.compile(r"\bfluidsynth\b", re.IGNORECASE),
    ),
    (
        "BYPASS_NETWORK_DOWNLOAD",
        re.compile(r"\b(?:urllib|curl|wget)\b", re.IGNORECASE),
    ),
    (
        "BYPASS_AX_WRITE",
        re.compile(
            r"\b(?:ax[_-]?write|write_ax_tree|mutate_ax|set_ax_value)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "BYPASS_UIA_WRITE",
        re.compile(
            r"\b(?:uia[_-]?write|uia[_-]?set[_-]?value|write_uia)\b",
            re.IGNORECASE,
        ),
    ),
)


def _utc_now_iso(clock: Callable[[], datetime] | None = None) -> str:
    now = clock() if clock is not None else datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    return now.isoformat()


def _normalize_token(raw: Any) -> str:
    return str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")


def _flatten_strings(obj: Any) -> list[str]:
    parts: list[str] = []
    if obj is None or isinstance(obj, (bool, int, float)):
        return parts
    if isinstance(obj, str):
        parts.append(obj)
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            parts.append(str(key))
            parts.extend(_flatten_strings(value))
    elif isinstance(obj, Sequence) and not isinstance(obj, (bytes, bytearray)):
        for item in obj:
            parts.extend(_flatten_strings(item))
    else:
        parts.append(str(obj))
    return parts


def _sha384_hex(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return hashlib.sha384(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SeatRuntimeViolation:
    """Structured Canon Law 1 violation for seat dispatch or teardown verification."""

    code: str
    message: str
    surface: str = ""
    seat_id: str = ""
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "surface": self.surface,
            "seat_id": self.seat_id,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class SeatDispatchVerificationReport:
    """Result of verifying Canon Law 1 hardware-only seat dispatch."""

    passed: bool
    seat_id: str
    surface_kind: str
    event_kind: str
    hardware_path: str
    violations: tuple[SeatRuntimeViolation, ...] = field(default_factory=tuple)
    verified_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "seat_id": self.seat_id,
            "surface_kind": self.surface_kind,
            "event_kind": self.event_kind,
            "hardware_path": self.hardware_path,
            "violations": [v.to_dict() for v in self.violations],
            "verified_at_utc": self.verified_at_utc,
        }


@dataclass(frozen=True)
class SeatTeardownVerificationReport:
    """Result of verifying isolated seat teardown without leaks or focus bleed."""

    passed: bool
    seat_id: str
    active_seat_count: int
    active_lease_count: int
    leaked_handles: tuple[str, ...] = field(default_factory=tuple)
    leaked_processes: tuple[str, ...] = field(default_factory=tuple)
    guard_state: str = ""
    violations: tuple[SeatRuntimeViolation, ...] = field(default_factory=tuple)
    verified_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "seat_id": self.seat_id,
            "active_seat_count": self.active_seat_count,
            "active_lease_count": self.active_lease_count,
            "leaked_handles": list(self.leaked_handles),
            "leaked_processes": list(self.leaked_processes),
            "guard_state": self.guard_state,
            "violations": [v.to_dict() for v in self.violations],
            "verified_at_utc": self.verified_at_utc,
        }


@dataclass(frozen=True)
class SeatRuntimeCanonReport:
    """Combined Canon Law 1 report for seat dispatch and teardown isolation."""

    passed: bool
    dispatch_report: SeatDispatchVerificationReport | None
    teardown_report: SeatTeardownVerificationReport | None
    violations: tuple[SeatRuntimeViolation, ...]
    sha384_digest: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "dispatch_report": (
                self.dispatch_report.to_dict() if self.dispatch_report is not None else None
            ),
            "teardown_report": (
                self.teardown_report.to_dict() if self.teardown_report is not None else None
            ),
            "violations": [v.to_dict() for v in self.violations],
            "sha384_digest": self.sha384_digest,
            "verified_at_utc": self.verified_at_utc,
        }


def detect_seat_runtime_bypass_markers(
    *fragments: Any,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Scan fragments and metadata for Canon Law 1 synthetic bypass markers.

    Returns deduplicated ``(violation_code, matched_text)`` pairs.
    """
    texts: list[str] = []
    for frag in fragments:
        texts.extend(_flatten_strings(frag))
    if metadata is not None:
        texts.extend(_flatten_strings(metadata))

    hits: list[tuple[str, str]] = []
    seen: set[str] = set()
    for text in texts:
        if not text.strip():
            continue
        for code, pattern in BYPASS_PATTERNS:
            if code in seen:
                continue
            match = pattern.search(text)
            if match is not None:
                seen.add(code)
                hits.append((code, match.group(0)))
    return tuple(hits)


def verify_seat_dispatch_canon(
    event: Any = None,
    *,
    seat: Any = None,
    receipt: Any = None,
    commands: Sequence[str] = (),
    config: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    desktop_index: int | None = None,
    hardware_path: str | None = None,
    allow_desktop_1_focus_steal: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> SeatDispatchVerificationReport:
    """Verify a seat dispatch event, receipt, command list, or config against Canon Law 1."""
    ts = _utc_now_iso(clock)
    violations: list[SeatRuntimeViolation] = []

    seat_id = str(getattr(seat, "seat_id", "") or getattr(receipt, "seat_id", "") or "")
    surface_kind = str(
        getattr(seat, "surface_kind", "") or getattr(receipt, "surface_kind", "") or ""
    )

    event_kind_raw = ""
    event_meta: Mapping[str, Any] | None = None
    if isinstance(event, Mapping):
        event_kind_raw = str(event.get("kind", "") or "")
        raw_meta = event.get("metadata")
        if isinstance(raw_meta, Mapping):
            event_meta = raw_meta
    elif event is not None:
        event_kind_raw = str(getattr(event, "kind", "") or "")
        raw_meta = getattr(event, "metadata", None)
        if isinstance(raw_meta, Mapping):
            event_meta = raw_meta
    if not event_kind_raw and receipt is not None:
        event_kind_raw = str(getattr(receipt, "event_kind", "") or "")

    event_kind = _normalize_token(event_kind_raw)
    hw_path = _normalize_token(
        hardware_path if hardware_path is not None else getattr(receipt, "hardware_path", "")
    )

    # 1. Check bypass markers across all inputs
    scan_fragments: list[Any] = [event_kind_raw, commands]
    if isinstance(event, Mapping):
        scan_fragments.append(dict(event))
    elif event is not None:
        for attr in ("text", "key", "keys"):
            val = getattr(event, attr, None)
            if val is not None:
                scan_fragments.append(val)
    if receipt is not None:
        details = getattr(receipt, "details", None)
        if isinstance(details, Mapping):
            scan_fragments.append(details)
    if config is not None:
        scan_fragments.append(config)

    merged_meta: dict[str, Any] = {}
    if event_meta is not None:
        merged_meta.update(event_meta)
    if metadata is not None:
        merged_meta.update(metadata)

    for code, matched in detect_seat_runtime_bypass_markers(*scan_fragments, metadata=merged_meta):
        violations.append(
            SeatRuntimeViolation(
                code=code,
                message=f"Synthetic bypass marker '{matched}' violates Canon Law 1.",
                surface=surface_kind,
                seat_id=seat_id,
                detail=matched,
            )
        )

    # 2. Check Desktop 1 focus protection
    effective_allow_steal = bool(
        allow_desktop_1_focus_steal or getattr(seat, "allow_desktop_1_focus_steal", False)
    )
    if effective_allow_steal:
        violations.append(
            SeatRuntimeViolation(
                code="DESKTOP_1_FOCUS_STEAL",
                message="allow_desktop_1_focus_steal=True violates Desktop 1 isolation.",
                surface=surface_kind,
                seat_id=seat_id,
                detail="allow_desktop_1_focus_steal=True",
            )
        )

    effective_desktop = (
        desktop_index if desktop_index is not None else getattr(seat, "desktop_index", None)
    )
    if effective_desktop is not None and int(effective_desktop) < 2:
        violations.append(
            SeatRuntimeViolation(
                code="INVALID_DESKTOP_INDEX",
                message=(
                    f"desktop_index={effective_desktop} must be >= 2 to protect Desktop 1."
                ),
                surface=surface_kind,
                seat_id=seat_id,
                detail=f"desktop_index={effective_desktop}",
            )
        )

    # 3. Check hardware-only event kind
    if event_kind and event_kind not in ALLOWED_HARDWARE_EVENT_KINDS:
        violations.append(
            SeatRuntimeViolation(
                code="UNSUPPORTED_EVENT_KIND",
                message=f"Event kind '{event_kind_raw}' is not an allowed OS hardware input kind.",
                surface=surface_kind,
                seat_id=seat_id,
                detail=event_kind_raw,
            )
        )

    # 4. Check hardware dispatch path
    if hw_path and hw_path not in ALLOWED_HARDWARE_PATHS:
        violations.append(
            SeatRuntimeViolation(
                code="NON_HARDWARE_DISPATCH_PATH",
                message=f"Dispatch path '{hw_path}' is not an allowed OS hardware path.",
                surface=surface_kind,
                seat_id=seat_id,
                detail=hw_path,
            )
        )

    return SeatDispatchVerificationReport(
        passed=len(violations) == 0,
        seat_id=seat_id,
        surface_kind=surface_kind,
        event_kind=event_kind,
        hardware_path=hw_path,
        violations=tuple(violations),
        verified_at_utc=ts,
    )


def verify_seat_teardown_isolation(
    manager: Any = None,
    *,
    seat: Any = None,
    seat_id: str | None = None,
    leaked_handles: Sequence[str] = (),
    leaked_processes: Sequence[str] = (),
    lingering_displays: Sequence[str] = (),
    focus_bleed: bool = False,
    desktop_1_bleed: bool = False,
    guard_state: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> SeatTeardownVerificationReport:
    """Verify isolated seat teardown with zero leaked seats, handles, processes, or bleed."""
    ts = _utc_now_iso(clock)
    violations: list[SeatRuntimeViolation] = []

    target_seat_id = str(seat_id or getattr(seat, "seat_id", "") or "")
    surface_kind = str(getattr(seat, "surface_kind", "") or "")

    active_seat_count = 0
    active_lease_count = 0

    if manager is not None:
        listed = manager.list_seats() if hasattr(manager, "list_seats") else []
        active_seat_count = len(listed)
        if target_seat_id:
            if hasattr(manager, "get_seat") and manager.get_seat(target_seat_id) is not None:
                violations.append(
                    SeatRuntimeViolation(
                        code="LEAKED_SEAT_ENTRY",
                        message=f"Seat '{target_seat_id}' is still registered after teardown.",
                        surface=surface_kind,
                        seat_id=target_seat_id,
                        detail=target_seat_id,
                    )
                )
            if hasattr(manager, "get_lease") and manager.get_lease(target_seat_id) is not None:
                active_lease_count = 1
                violations.append(
                    SeatRuntimeViolation(
                        code="LEAKED_SEAT_LEASE",
                        message=f"Lease for seat '{target_seat_id}' was not released on teardown.",
                        surface=surface_kind,
                        seat_id=target_seat_id,
                        detail=target_seat_id,
                    )
                )
        else:
            raw_leases = getattr(manager, "_leases", None)
            if isinstance(raw_leases, Mapping):
                active_lease_count = len(raw_leases)
            if active_seat_count > 0:
                violations.append(
                    SeatRuntimeViolation(
                        code="LEAKED_SEAT_ENTRY",
                        message=f"{active_seat_count} seat(s) remain active after teardown.",
                        surface=surface_kind,
                        seat_id=target_seat_id,
                        detail=f"active_seat_count={active_seat_count}",
                    )
                )
            if active_lease_count > 0:
                violations.append(
                    SeatRuntimeViolation(
                        code="LEAKED_SEAT_LEASE",
                        message=f"{active_lease_count} lease(s) remain active after teardown.",
                        surface=surface_kind,
                        seat_id=target_seat_id,
                        detail=f"active_lease_count={active_lease_count}",
                    )
                )

    effective_guard_state = guard_state
    if effective_guard_state is None and seat is not None:
        guard = getattr(seat, "guard", None)
        if guard is not None:
            effective_guard_state = str(getattr(guard, "state", "") or "")
    normalized_guard_state = _normalize_token(effective_guard_state or "")

    if normalized_guard_state and normalized_guard_state not in TERMINAL_GUARD_STATES:
        violations.append(
            SeatRuntimeViolation(
                code="NON_TERMINAL_GUARD_STATE",
                message=(
                    f"Seat guard state '{effective_guard_state}' is not terminal after teardown."
                ),
                surface=surface_kind,
                seat_id=target_seat_id,
                detail=str(effective_guard_state),
            )
        )

    handles_tuple = tuple(str(h) for h in leaked_handles if str(h).strip())
    if handles_tuple:
        violations.append(
            SeatRuntimeViolation(
                code="LEAKED_HANDLES",
                message=f"Leaked handle(s) detected after teardown: {', '.join(handles_tuple)}.",
                surface=surface_kind,
                seat_id=target_seat_id,
                detail=", ".join(handles_tuple),
            )
        )

    procs_tuple = tuple(str(p) for p in leaked_processes if str(p).strip())
    if procs_tuple:
        violations.append(
            SeatRuntimeViolation(
                code="LEAKED_PROCESSES",
                message=f"Leaked process(es) detected after teardown: {', '.join(procs_tuple)}.",
                surface=surface_kind,
                seat_id=target_seat_id,
                detail=", ".join(procs_tuple),
            )
        )

    displays_tuple = tuple(str(d) for d in lingering_displays if str(d).strip())
    if displays_tuple:
        violations.append(
            SeatRuntimeViolation(
                code="LINGERING_DISPLAYS",
                message=(
                    f"Lingering display(s) detected after teardown: {', '.join(displays_tuple)}."
                ),
                surface=surface_kind,
                seat_id=target_seat_id,
                detail=", ".join(displays_tuple),
            )
        )

    if focus_bleed:
        violations.append(
            SeatRuntimeViolation(
                code="FOCUS_BLEED",
                message="Focus bleed detected during or after seat teardown.",
                surface=surface_kind,
                seat_id=target_seat_id,
                detail="focus_bleed=True",
            )
        )

    if desktop_1_bleed:
        violations.append(
            SeatRuntimeViolation(
                code="DESKTOP_1_BLEED",
                message="Desktop 1 bleed detected during or after seat teardown.",
                surface=surface_kind,
                seat_id=target_seat_id,
                detail="desktop_1_bleed=True",
            )
        )

    return SeatTeardownVerificationReport(
        passed=len(violations) == 0,
        seat_id=target_seat_id,
        active_seat_count=active_seat_count,
        active_lease_count=active_lease_count,
        leaked_handles=handles_tuple,
        leaked_processes=procs_tuple,
        guard_state=normalized_guard_state,
        violations=tuple(violations),
        verified_at_utc=ts,
    )


def verify_seat_runtime_canon(
    *,
    seat: Any = None,
    manager: Any = None,
    event: Any = None,
    receipt: Any = None,
    commands: Sequence[str] = (),
    config: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    leaked_handles: Sequence[str] = (),
    leaked_processes: Sequence[str] = (),
    lingering_displays: Sequence[str] = (),
    focus_bleed: bool = False,
    desktop_1_bleed: bool = False,
    guard_state: str | None = None,
    clock: Callable[[], datetime] | None = None,
) -> SeatRuntimeCanonReport:
    """Run full Canon Law 1 verification across seat dispatch and isolated teardown."""
    ts = _utc_now_iso(clock)
    dispatch_report = verify_seat_dispatch_canon(
        event=event,
        seat=seat,
        receipt=receipt,
        commands=commands,
        config=config,
        metadata=metadata,
        clock=clock,
    )
    teardown_report = verify_seat_teardown_isolation(
        manager=manager,
        seat=seat,
        leaked_handles=leaked_handles,
        leaked_processes=leaked_processes,
        lingering_displays=lingering_displays,
        focus_bleed=focus_bleed,
        desktop_1_bleed=desktop_1_bleed,
        guard_state=guard_state,
        clock=clock,
    )
    combined_violations = dispatch_report.violations + teardown_report.violations
    passed = dispatch_report.passed and teardown_report.passed

    digest = _sha384_hex(
        {
            "passed": passed,
            "dispatch_report": dispatch_report.to_dict(),
            "teardown_report": teardown_report.to_dict(),
            "verified_at_utc": ts,
        }
    )

    return SeatRuntimeCanonReport(
        passed=passed,
        dispatch_report=dispatch_report,
        teardown_report=teardown_report,
        violations=combined_violations,
        sha384_digest=digest,
        verified_at_utc=ts,
    )
