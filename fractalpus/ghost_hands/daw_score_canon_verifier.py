"""Canon Law 1 DAW Orchestral Score Workflow Hardware-Only Input Verifier (IA-2, Issue #9414).

Fail-closed verifier over DAW orchestral score action traces:
1. Permits genuine OS hardware input actions (mouse move/click/double-click/drag/scroll,
   key press/hotkey/key combo, text typing, DAW window focus) over hardware transports
   and strictly read-only perception (UIA/AX/window bounds/pixels).
2. Rejects hard-banned DAW/DCC CLI & protocol bypasses with exact action index and
   explicit violation codes:
   - ``FLUIDSYNTH_CLI_BYPASS`` (``fluidsynth`` CLI / soundfont CLI synthesis)
   - ``REAPER_RENDERPROJECT_BYPASS`` (``reaper -renderproject``, ``-renderproject``)
   - ``HEADLESS_BLENDER_BYPASS`` (``blender --background``, ``--background``,
     ``--python`` with blender/bpy, ``bpy`` headless bypass)
   - ``PRIVATE_OSC_RPC_BYPASS`` (``osc_bypass``, ``rpc_bypass``, private OSC/RPC
     bypasses replacing real DAW UI interaction, headless ``reascript``,
     ``headless_render``)
3. Emits a deterministic ``SHA-384`` receipt digest over the ordered trace.

Invariants:
- Pure Python 3.10+ stdlib; zero external runtime dependencies.
- Uses ``datetime.timezone.utc`` (never ``datetime.UTC``).
- Uses ``hashlib.sha384`` exclusively for trace digests.
- Zero invented concurrency caps and zero Stage B (#5610) coupling.
"""

from __future__ import annotations

import hashlib
import json
import re
import string
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

__all__ = [
    "ALLOWED_DAW_HARDWARE_ACTIONS",
    "ALLOWED_HARDWARE_TRANSPORTS",
    "ALLOWED_READ_ONLY_ACTIONS",
    "ALLOWED_READ_ONLY_TRANSPORTS",
    "SCHEMA_VERSION",
    "SHA384_HEX_LEN",
    "VIOLATION_DIGEST_MISMATCH",
    "VIOLATION_EMPTY_TRACE",
    "VIOLATION_FLUIDSYNTH_CLI_BYPASS",
    "VIOLATION_HEADLESS_BLENDER_BYPASS",
    "VIOLATION_INVALID_ACTION_INDEX",
    "VIOLATION_INVALID_ACTION_KIND",
    "VIOLATION_INVALID_ACTION_TYPE",
    "VIOLATION_INVALID_TIMESTAMP",
    "VIOLATION_INVALID_TRANSPORT",
    "VIOLATION_PRIVATE_OSC_RPC_BYPASS",
    "VIOLATION_READ_ONLY_MUTATION_MISMATCH",
    "VIOLATION_REAPER_RENDERPROJECT_BYPASS",
    "DawScoreAction",
    "DawScoreCanonReceipt",
    "DawScoreCanonViolation",
    "compute_daw_score_trace_sha384",
    "verify_daw_score_canon_compliance",
]

SCHEMA_VERSION = "fractalpus.daw_score.canon_law1.v1"
SHA384_HEX_LEN = 96
_HEX_CHARS: frozenset[str] = frozenset(string.hexdigits)

VIOLATION_FLUIDSYNTH_CLI_BYPASS = "FLUIDSYNTH_CLI_BYPASS"
VIOLATION_REAPER_RENDERPROJECT_BYPASS = "REAPER_RENDERPROJECT_BYPASS"
VIOLATION_HEADLESS_BLENDER_BYPASS = "HEADLESS_BLENDER_BYPASS"
VIOLATION_PRIVATE_OSC_RPC_BYPASS = "PRIVATE_OSC_RPC_BYPASS"
VIOLATION_INVALID_ACTION_INDEX = "INVALID_ACTION_INDEX"
VIOLATION_INVALID_ACTION_KIND = "INVALID_ACTION_KIND"
VIOLATION_INVALID_ACTION_TYPE = "INVALID_ACTION_TYPE"
VIOLATION_INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
VIOLATION_INVALID_TRANSPORT = "INVALID_TRANSPORT"
VIOLATION_READ_ONLY_MUTATION_MISMATCH = "READ_ONLY_MUTATION_MISMATCH"
VIOLATION_EMPTY_TRACE = "EMPTY_TRACE"
VIOLATION_DIGEST_MISMATCH = "DIGEST_MISMATCH"

ALLOWED_DAW_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_double_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "hotkey",
        "key_combo",
        "type_text",
        "focus_daw_window",
    }
)

ALLOWED_READ_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "read_perception",
        "read_only_perception",
        "read_uia",
        "read_ax",
        "read_window_bounds",
        "capture_pixels",
        "screenshot",
        "wgc_capture",
        "dxgi_capture",
        "inspect_bounds",
    }
)

ALLOWED_HARDWARE_TRANSPORTS: frozenset[str] = frozenset(
    {
        "os_hardware",
        "hardware",
        "hardware_input",
        "sendinput",
        "evdev",
        "uinput",
        "cgevent",
        "xdotool_hardware",
        "dry_run_hardware_driver",
        "custom_hardware_driver",
    }
)

ALLOWED_READ_ONLY_TRANSPORTS: frozenset[str] = frozenset(
    {
        "read_only",
        "read_only_perception",
        "uia",
        "ax",
        "accessibility",
        "window_bounds",
        "pixels",
        "wgc",
        "dxgi",
        "screencapture",
        "observation",
    }
)

_FLUIDSYNTH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth_cli"),
    (re.compile(r"\bsoundfont_cli\b", re.IGNORECASE), "soundfont_cli_synthesis"),
)

_REAPER_RENDERPROJECT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"reaper\s+-renderproject\b", re.IGNORECASE), "reaper_renderproject"),
    (re.compile(r"(?:^|[\s\"'=/\\])-renderproject\b", re.IGNORECASE), "renderproject_flag"),
)

_HEADLESS_BLENDER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"blender\s+(?:--background|-b)\b", re.IGNORECASE),
        "blender_background_flag",
    ),
    (re.compile(r"(?:^|[\s\"'=/\\])--background\b", re.IGNORECASE), "headless_background_flag"),
    (
        re.compile(r"blender\b.*--python\b|--python\b.*\b(?:blender|bpy)\b", re.IGNORECASE),
        "blender_python_bypass",
    ),
    (re.compile(r"\bbpy(?:\.ops|\.context|\.data|_exec)?\b", re.IGNORECASE), "bpy_headless_bypass"),
)

_PRIVATE_OSC_RPC_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bosc_bypass\b", re.IGNORECASE), "osc_bypass"),
    (re.compile(r"\brpc_bypass\b", re.IGNORECASE), "rpc_bypass"),
    (re.compile(r"\bprivate_(?:osc|rpc)(?:_bypass|_driver)?\b", re.IGNORECASE), "private_osc_rpc"),
    (re.compile(r"\breascript\b", re.IGNORECASE), "headless_reascript"),
    (re.compile(r"\bheadless_render\b", re.IGNORECASE), "headless_render"),
)

_BYPASS_RULE_GROUPS: tuple[tuple[str, tuple[tuple[re.Pattern[str], str], ...]], ...] = (
    (VIOLATION_FLUIDSYNTH_CLI_BYPASS, _FLUIDSYNTH_PATTERNS),
    (VIOLATION_REAPER_RENDERPROJECT_BYPASS, _REAPER_RENDERPROJECT_PATTERNS),
    (VIOLATION_HEADLESS_BLENDER_BYPASS, _HEADLESS_BLENDER_PATTERNS),
    (VIOLATION_PRIVATE_OSC_RPC_BYPASS, _PRIVATE_OSC_RPC_PATTERNS),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_int_index(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_sha384_hex(digest: Any) -> bool:
    return (
        isinstance(digest, str)
        and len(digest) == SHA384_HEX_LEN
        and all(ch in _HEX_CHARS for ch in digest)
    )


def _is_valid_utc_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    offset = parsed.utcoffset()
    return offset is not None and offset.total_seconds() == 0.0


def _normalize_for_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(k): _normalize_for_json(v)
            for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_for_json(item) for item in value]
    if isinstance(value, (set, frozenset)):
        items = [_normalize_for_json(item) for item in value]
        return sorted(items, key=lambda x: json.dumps(x, sort_keys=True, default=str))
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _canonical_json(value: Any) -> str:
    return json.dumps(_normalize_for_json(value), sort_keys=True, separators=(",", ":"), default=str)


def _iter_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            found.append(str(k))
            found.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for item in obj:
            found.extend(_iter_strings(item))
    elif obj is not None and not isinstance(obj, (int, float, bool)):
        found.append(str(obj))
    return found


def _scan_bypass_violations(
    action_index: int | None,
    texts: Sequence[str],
    *,
    field_label: str,
) -> list[DawScoreCanonViolation]:
    hits: list[DawScoreCanonViolation] = []
    seen: set[tuple[str, str]] = set()
    for text in texts:
        for code, patterns in _BYPASS_RULE_GROUPS:
            for pattern, label in patterns:
                if pattern.search(text):
                    key = (code, label)
                    if key in seen:
                        continue
                    seen.add(key)
                    hits.append(
                        DawScoreCanonViolation(
                            action_index=action_index,
                            code=code,
                            message=(
                                f"action[{action_index}] {field_label}: forbidden {label} detected"
                            ),
                            detail=label,
                        )
                    )
    return hits


@dataclass(frozen=True)
class DawScoreAction:
    """Immutable record of a single DAW orchestral score action or read-only observation."""

    action_index: int
    action_kind: str
    transport: str
    target: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)
    timestamp_utc: str = field(default_factory=_utc_now_iso)
    read_only: bool = False

    def to_canonical_dict(self) -> dict[str, Any]:
        """Return canonical JSON-serializable representation for SHA-384 hashing."""
        return {
            "action_index": (
                self.action_index
                if _is_valid_int_index(self.action_index)
                else str(self.action_index)
            ),
            "action_kind": str(self.action_kind).strip().lower(),
            "metadata": _normalize_for_json(self.metadata),
            "payload": _normalize_for_json(self.payload),
            "read_only": bool(self.read_only),
            "target": str(self.target),
            "timestamp_utc": str(self.timestamp_utc),
            "transport": str(self.transport).strip().lower(),
        }


@dataclass(frozen=True)
class DawScoreCanonViolation:
    """Structured fail-closed Canon Law 1 violation diagnostic."""

    action_index: int | None
    code: str
    message: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize violation to a plain dictionary."""
        return {
            "action_index": self.action_index,
            "code": self.code,
            "message": self.message,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DawScoreCanonReceipt:
    """Immutable Canon Law 1 verification receipt with deterministic SHA-384 digest."""

    compliant: bool
    violations: tuple[DawScoreCanonViolation, ...]
    checked_count: int
    sha384_digest: str
    verified_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a plain dictionary."""
        return {
            "compliant": self.compliant,
            "violations": [v.to_dict() for v in self.violations],
            "checked_count": self.checked_count,
            "sha384_digest": self.sha384_digest,
            "verified_at": self.verified_at,
        }


def compute_daw_score_trace_sha384(actions: Sequence[DawScoreAction]) -> str:
    """Compute a deterministic SHA-384 digest over an ordered DAW score action trace."""
    canonical_actions: list[dict[str, Any]] = []
    for entry in actions:
        if isinstance(entry, DawScoreAction):
            canonical_actions.append(entry.to_canonical_dict())
        else:
            canonical_actions.append(
                {"invalid_entry_type": type(entry).__name__, "value": str(entry)}
            )
    envelope = {
        "action_count": len(actions),
        "actions": canonical_actions,
        "schema": SCHEMA_VERSION,
    }
    return hashlib.sha384(_canonical_json(envelope).encode("utf-8")).hexdigest()


def verify_daw_score_canon_compliance(
    actions: Sequence[DawScoreAction],
    *,
    require_non_empty: bool = False,
    expected_sha384: str | None = None,
    require_contiguous_indices: bool = True,
) -> DawScoreCanonReceipt:
    """Verify a DAW orchestral score action trace against Canon Law 1 fail-closed.

    Args:
        actions: Ordered sequence of :class:`DawScoreAction` records.
        require_non_empty: When ``True``, an empty trace fails closed.
        expected_sha384: Optional expected 96-hex SHA-384 trace digest.
        require_contiguous_indices: When ``True``, action indices must be contiguous
            starting from ``0`` (no gaps, negatives, or duplicates).

    Returns:
        Frozen :class:`DawScoreCanonReceipt` with compliance status, exact violations,
        and deterministic SHA-384 digest.
    """
    violations: list[DawScoreCanonViolation] = []
    sha384_digest = compute_daw_score_trace_sha384(actions)

    if not actions and require_non_empty:
        violations.append(
            DawScoreCanonViolation(
                action_index=None,
                code=VIOLATION_EMPTY_TRACE,
                message="empty_trace: at least one DAW score action is required",
                detail="require_non_empty=True",
            )
        )

    seen_indices: set[int] = set()

    for expected_idx, action in enumerate(actions):
        if not isinstance(action, DawScoreAction):
            violations.append(
                DawScoreCanonViolation(
                    action_index=expected_idx,
                    code=VIOLATION_INVALID_ACTION_TYPE,
                    message=(
                        f"action[{expected_idx}]: expected DawScoreAction, "
                        f"got {type(action).__name__}"
                    ),
                    detail=type(action).__name__,
                )
            )
            continue

        raw_idx = action.action_index
        diag_idx = raw_idx if _is_valid_int_index(raw_idx) else expected_idx

        if not _is_valid_int_index(raw_idx) or raw_idx < 0:
            violations.append(
                DawScoreCanonViolation(
                    action_index=diag_idx,
                    code=VIOLATION_INVALID_ACTION_INDEX,
                    message=(
                        f"action[{expected_idx}]: invalid action_index {raw_idx!r} "
                        "(expected non-negative int)"
                    ),
                    detail=repr(raw_idx),
                )
            )
        else:
            if raw_idx in seen_indices:
                violations.append(
                    DawScoreCanonViolation(
                        action_index=raw_idx,
                        code=VIOLATION_INVALID_ACTION_INDEX,
                        message=f"action[{expected_idx}]: duplicate action_index {raw_idx}",
                        detail=str(raw_idx),
                    )
                )
            seen_indices.add(raw_idx)
            if require_contiguous_indices and raw_idx != expected_idx:
                violations.append(
                    DawScoreCanonViolation(
                        action_index=raw_idx,
                        code=VIOLATION_INVALID_ACTION_INDEX,
                        message=(
                            f"action[{expected_idx}]: non-contiguous action_index {raw_idx} "
                            f"(expected {expected_idx})"
                        ),
                        detail=f"expected={expected_idx},actual={raw_idx}",
                    )
                )

        if not _is_valid_utc_timestamp(action.timestamp_utc):
            violations.append(
                DawScoreCanonViolation(
                    action_index=diag_idx,
                    code=VIOLATION_INVALID_TIMESTAMP,
                    message=(
                        f"action[{diag_idx}]: timestamp_utc must be a valid UTC ISO-8601 string"
                    ),
                    detail=str(action.timestamp_utc),
                )
            )

        action_kind = str(action.action_kind).strip().lower()
        transport = str(action.transport).strip().lower()

        bypass_hits = _scan_bypass_violations(
            diag_idx,
            [
                action_kind,
                transport,
                str(action.target),
                *_iter_strings(action.payload),
                *_iter_strings(action.metadata),
            ],
            field_label="action",
        )
        violations.extend(bypass_hits)

        is_hw_kind = action_kind in ALLOWED_DAW_HARDWARE_ACTIONS
        is_ro_kind = action_kind in ALLOWED_READ_ONLY_ACTIONS
        is_hw_transport = transport in ALLOWED_HARDWARE_TRANSPORTS
        is_ro_transport = transport in ALLOWED_READ_ONLY_TRANSPORTS

        if not is_hw_kind and not is_ro_kind:
            violations.append(
                DawScoreCanonViolation(
                    action_index=diag_idx,
                    code=VIOLATION_INVALID_ACTION_KIND,
                    message=(
                        f"action[{diag_idx}]: disallowed or unrecognized action_kind "
                        f"{action.action_kind!r}"
                    ),
                    detail=action_kind,
                )
            )

        if not is_hw_transport and not is_ro_transport:
            violations.append(
                DawScoreCanonViolation(
                    action_index=diag_idx,
                    code=VIOLATION_INVALID_TRANSPORT,
                    message=(
                        f"action[{diag_idx}]: disallowed or non-hardware transport "
                        f"{action.transport!r}"
                    ),
                    detail=transport,
                )
            )

        if is_hw_kind and (action.read_only or is_ro_transport):
            violations.append(
                DawScoreCanonViolation(
                    action_index=diag_idx,
                    code=VIOLATION_READ_ONLY_MUTATION_MISMATCH,
                    message=(
                        f"action[{diag_idx}]: hardware mutation '{action_kind}' cannot use "
                        "read_only flag or read-only transport"
                    ),
                    detail=f"kind={action_kind},transport={transport},read_only={action.read_only}",
                )
            )
        elif is_ro_kind and is_hw_transport and not action.read_only:
            violations.append(
                DawScoreCanonViolation(
                    action_index=diag_idx,
                    code=VIOLATION_READ_ONLY_MUTATION_MISMATCH,
                    message=(
                        f"action[{diag_idx}]: read-only action '{action_kind}' must use "
                        "read-only perception transport"
                    ),
                    detail=f"kind={action_kind},transport={transport},read_only={action.read_only}",
                )
            )

    if expected_sha384 is not None:
        if not _is_valid_sha384_hex(expected_sha384):
            violations.append(
                DawScoreCanonViolation(
                    action_index=None,
                    code=VIOLATION_DIGEST_MISMATCH,
                    message=(
                        f"digest: invalid expected_sha384 format "
                        f"(expected {SHA384_HEX_LEN} hex characters)"
                    ),
                    detail=str(expected_sha384),
                )
            )
        elif sha384_digest != expected_sha384.lower():
            violations.append(
                DawScoreCanonViolation(
                    action_index=None,
                    code=VIOLATION_DIGEST_MISMATCH,
                    message=(
                        f"digest: sha384 mismatch "
                        f"(expected {expected_sha384.lower()}, actual {sha384_digest})"
                    ),
                    detail=sha384_digest,
                )
            )

    return DawScoreCanonReceipt(
        compliant=not violations,
        violations=tuple(violations),
        checked_count=len(actions),
        sha384_digest=sha384_digest,
        verified_at=_utc_now_iso(),
    )
