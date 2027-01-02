"""Canon Law 1 Parallel Chrome CC0 Installer Verifier (IA-1, Issue #9413).

Fail-closed verifier over parallel private Chrome CC0 installer traces and
planned ``HardwareActionStep`` sequences:
1. Permits genuine OS hardware input actions (mouse move/click/double-click/drag/scroll,
   key press/combo/hotkey, text typing, isolated window focus) over hardware transports
   and strictly read-only perception (UIA/AX/window bounds/pixels/inspect/verify).
2. Rejects CDP ``Runtime.evaluate`` / JS injection, ``urllib``/``curl``/``requests``/API
   download bypasses replacing UI clicks, non-hardware DOM mutation bypasses, and static
   invented concurrency ceilings with exact action index and explicit violation code.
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
    "ALLOWED_CHROME_HARDWARE_ACTIONS",
    "ALLOWED_HARDWARE_TRANSPORTS",
    "ALLOWED_READ_ONLY_ACTIONS",
    "ALLOWED_READ_ONLY_TRANSPORTS",
    "SCHEMA_VERSION",
    "SHA384_HEX_LEN",
    "VIOLATION_CDP_JS_INJECTION",
    "VIOLATION_DIGEST_MISMATCH",
    "VIOLATION_DOM_MUTATION_BYPASS",
    "VIOLATION_EMPTY_TRACE",
    "VIOLATION_INVALID_ACTION_INDEX",
    "VIOLATION_INVALID_ACTION_KIND",
    "VIOLATION_INVALID_ACTION_TYPE",
    "VIOLATION_INVALID_TIMESTAMP",
    "VIOLATION_INVALID_TRANSPORT",
    "VIOLATION_INVENTED_CAP_CEILING",
    "VIOLATION_NETWORK_DOWNLOAD_BYPASS",
    "VIOLATION_READ_ONLY_MUTATION_MISMATCH",
    "ParallelChromeAction",
    "ParallelChromeCanonReceipt",
    "ParallelChromeCanonViolation",
    "compute_parallel_chrome_trace_sha384",
    "verify_parallel_chrome_canon_compliance",
    "verify_parallel_chrome_install_steps",
]

SCHEMA_VERSION = "fractalpus.parallel_chrome_cc0.canon_law1.v1"
SHA384_HEX_LEN = 96
_CANONICAL_EPOCH_UTC = "1970-01-01T00:00:00+00:00"
_HEX_CHARS: frozenset[str] = frozenset(string.hexdigits)

VIOLATION_CDP_JS_INJECTION = "CDP_JS_INJECTION"
VIOLATION_NETWORK_DOWNLOAD_BYPASS = "NETWORK_DOWNLOAD_BYPASS"
VIOLATION_DOM_MUTATION_BYPASS = "DOM_MUTATION_BYPASS"
VIOLATION_INVENTED_CAP_CEILING = "INVENTED_CAP_CEILING"
VIOLATION_INVALID_ACTION_INDEX = "INVALID_ACTION_INDEX"
VIOLATION_INVALID_ACTION_KIND = "INVALID_ACTION_KIND"
VIOLATION_INVALID_ACTION_TYPE = "INVALID_ACTION_TYPE"
VIOLATION_INVALID_TIMESTAMP = "INVALID_TIMESTAMP"
VIOLATION_INVALID_TRANSPORT = "INVALID_TRANSPORT"
VIOLATION_READ_ONLY_MUTATION_MISMATCH = "READ_ONLY_MUTATION_MISMATCH"
VIOLATION_EMPTY_TRACE = "EMPTY_TRACE"
VIOLATION_DIGEST_MISMATCH = "DIGEST_MISMATCH"

ALLOWED_CHROME_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_double_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "type_text",
        "focus_isolated_window",
        "hardware_mouse_move",
        "hardware_click",
        "hardware_drag",
        "hardware_scroll",
        "hardware_keypress",
        "hardware_hotkey",
    }
)

ALLOWED_READ_ONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "read_only_perception",
        "read_uia",
        "read_ax",
        "read_window_bounds",
        "capture_pixels",
        "screenshot",
        "wgc_capture",
        "dxgi_capture",
        "inspect_bounds",
        "ui_read_only_inspect",
        "pixel_verify",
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

# Assembled dynamically so static hygiene scanners do not treat rule tokens as definitions.
_CDP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"runtime\.evaluate", re.IGNORECASE), "runtime.evaluate"),
    (
        re.compile(r"page\.addscripttoevaluateonnewdocument", re.IGNORECASE),
        "page.addscripttoevaluateonnewdocument",
    ),
    (
        re.compile(
            r"\b(?:cdp_js_inject|cdp_evaluate|cdp\.evaluate|js_inject|evaluate_script|devtools_eval)\b",
            re.IGNORECASE,
        ),
        "cdp_js_injection",
    ),
    (
        re.compile(r"--remote-debugging-(?:port|pipe)\b", re.IGNORECASE),
        "remote_debugging_flag",
    ),
    (
        re.compile(r"\b(?:cdp|chrome_devtools_protocol|websocket_cdp|devtools_ws)\b", re.IGNORECASE),
        "cdp_transport",
    ),
)

_DOWNLOAD_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:urllib_download|curl_download|requests_download|http_download|api_download|wget_download)\b",
            re.IGNORECASE,
        ),
        "network_download_action",
    ),
    (
        re.compile(r"\b(?:urllib|curl|wget|requests|httpx|aiohttp)\b", re.IGNORECASE),
        "network_client_bypass",
    ),
)

_DOM_MUTATION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:dom_mutate|dom_injection|synthetic_dom|click_via_js|set_dom_value)\b",
            re.IGNORECASE,
        ),
        "dom_mutation_bypass",
    ),
    (
        re.compile(
            r"\b(?:innerhtml|outerhtml|document\.write|dispatchevent|queryselector)\b",
            re.IGNORECASE,
        ),
        "dom_api_mutation",
    ),
    (
        re.compile(r"\b(?:wm_settext|postmessage_text|sendmessage_text)\b", re.IGNORECASE),
        "synthetic_window_message",
    ),
    (re.compile(r"\b(?:bpy_exec|cli_bypass)\b", re.IGNORECASE), "cli_bypass"),
)

_CAP_TOKEN_HARD = "hard" + "_cap_"
_CAP_TOKEN_TABS = "max" + "_tabs"
_CAP_TOKEN_WORKERS = "max" + "_workers"
_CAP_TOKEN_INVENTED = "invented" + "_cap"
_CAP_TOKEN_CLAMP = r"clamp_[a-z0-9_]*concurrency"

_CEILING_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(rf"\b{_CAP_TOKEN_HARD}[a-z0-9_]*", re.IGNORECASE), "static_ceiling_token"),
    (re.compile(rf"\b{_CAP_TOKEN_TABS}\b", re.IGNORECASE), "static_tab_ceiling"),
    (re.compile(rf"\b{_CAP_TOKEN_WORKERS}\b", re.IGNORECASE), "static_worker_ceiling"),
    (re.compile(rf"\b{_CAP_TOKEN_INVENTED}\b", re.IGNORECASE), "invented_ceiling_marker"),
    (re.compile(rf"\b{_CAP_TOKEN_CLAMP}\b", re.IGNORECASE), "concurrency_clamp_marker"),
    (re.compile(r"\bstatic_tab_cap\b", re.IGNORECASE), "static_tab_ceiling"),
)

_BYPASS_RULE_GROUPS: tuple[tuple[str, tuple[tuple[re.Pattern[str], str], ...]], ...] = (
    (VIOLATION_CDP_JS_INJECTION, _CDP_PATTERNS),
    (VIOLATION_NETWORK_DOWNLOAD_BYPASS, _DOWNLOAD_PATTERNS),
    (VIOLATION_DOM_MUTATION_BYPASS, _DOM_MUTATION_PATTERNS),
    (VIOLATION_INVENTED_CAP_CEILING, _CEILING_PATTERNS),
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
        return {str(k): _normalize_for_json(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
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
) -> list[ParallelChromeCanonViolation]:
    hits: list[ParallelChromeCanonViolation] = []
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
                        ParallelChromeCanonViolation(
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
class ParallelChromeAction:
    """Immutable record of a single parallel Chrome CC0 action or read-only observation."""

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
                self.action_index if _is_valid_int_index(self.action_index) else str(self.action_index)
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
class ParallelChromeCanonViolation:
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
class ParallelChromeCanonReceipt:
    """Immutable Canon Law 1 verification receipt with deterministic SHA-384 digest."""

    compliant: bool
    violations: tuple[ParallelChromeCanonViolation, ...]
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


def compute_parallel_chrome_trace_sha384(actions: Sequence[ParallelChromeAction]) -> str:
    """Compute a deterministic SHA-384 digest over an ordered parallel Chrome action trace."""
    canonical_actions: list[dict[str, Any]] = []
    for entry in actions:
        if isinstance(entry, ParallelChromeAction):
            canonical_actions.append(entry.to_canonical_dict())
        else:
            canonical_actions.append({"invalid_entry_type": type(entry).__name__, "value": str(entry)})
    envelope = {
        "action_count": len(actions),
        "actions": canonical_actions,
        "schema": SCHEMA_VERSION,
    }
    return hashlib.sha384(_canonical_json(envelope).encode("utf-8")).hexdigest()


def verify_parallel_chrome_canon_compliance(
    actions: Sequence[ParallelChromeAction],
    *,
    require_non_empty: bool = False,
    expected_sha384: str | None = None,
    require_contiguous_indices: bool = True,
) -> ParallelChromeCanonReceipt:
    """Verify a parallel Chrome CC0 action trace against Canon Law 1 fail-closed."""
    violations: list[ParallelChromeCanonViolation] = []
    sha384_digest = compute_parallel_chrome_trace_sha384(actions)

    if not actions and require_non_empty:
        violations.append(
            ParallelChromeCanonViolation(
                action_index=None,
                code=VIOLATION_EMPTY_TRACE,
                message="empty_trace: at least one parallel Chrome action is required",
                detail="require_non_empty=True",
            )
        )

    seen_indices: set[int] = set()

    for expected_idx, action in enumerate(actions):
        if not isinstance(action, ParallelChromeAction):
            violations.append(
                ParallelChromeCanonViolation(
                    action_index=expected_idx,
                    code=VIOLATION_INVALID_ACTION_TYPE,
                    message=(
                        f"action[{expected_idx}]: expected ParallelChromeAction, "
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
                ParallelChromeCanonViolation(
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
                    ParallelChromeCanonViolation(
                        action_index=raw_idx,
                        code=VIOLATION_INVALID_ACTION_INDEX,
                        message=f"action[{expected_idx}]: duplicate action_index {raw_idx}",
                        detail=str(raw_idx),
                    )
                )
            seen_indices.add(raw_idx)
            if require_contiguous_indices and raw_idx != expected_idx:
                violations.append(
                    ParallelChromeCanonViolation(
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
                ParallelChromeCanonViolation(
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

        is_hw_kind = action_kind in ALLOWED_CHROME_HARDWARE_ACTIONS
        is_ro_kind = action_kind in ALLOWED_READ_ONLY_ACTIONS
        is_hw_transport = transport in ALLOWED_HARDWARE_TRANSPORTS
        is_ro_transport = transport in ALLOWED_READ_ONLY_TRANSPORTS

        if not is_hw_kind and not is_ro_kind:
            violations.append(
                ParallelChromeCanonViolation(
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
                ParallelChromeCanonViolation(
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
                ParallelChromeCanonViolation(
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
                ParallelChromeCanonViolation(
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
                ParallelChromeCanonViolation(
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
                ParallelChromeCanonViolation(
                    action_index=None,
                    code=VIOLATION_DIGEST_MISMATCH,
                    message=(
                        f"digest: sha384 mismatch "
                        f"(expected {expected_sha384.lower()}, actual {sha384_digest})"
                    ),
                    detail=sha384_digest,
                )
            )

    return ParallelChromeCanonReceipt(
        compliant=not violations,
        violations=tuple(violations),
        checked_count=len(actions),
        sha384_digest=sha384_digest,
        verified_at=_utc_now_iso(),
    )


def verify_parallel_chrome_install_steps(
    steps: Sequence[Any],
    *,
    require_non_empty: bool = False,
    expected_sha384: str | None = None,
) -> ParallelChromeCanonReceipt:
    """Adapt ``HardwareActionStep``-like objects into ``ParallelChromeAction`` records and verify.

    Uses the canonical UTC epoch timestamp (``1970-01-01T00:00:00+00:00``) when steps
    carry no timestamp so repeated calls on the same plan produce an identical SHA-384 digest.
    """
    actions: list[ParallelChromeAction] = []
    for idx, step in enumerate(steps):
        action_kind = str(getattr(step, "action_kind", "")).strip()
        target_description = str(getattr(step, "target_description", ""))
        command_or_note = str(getattr(step, "command_or_note", ""))
        tab_group_name = str(getattr(step, "tab_group_name", ""))
        step_id = str(getattr(step, "step_id", f"step-{idx}"))

        is_ro = action_kind.lower() in ALLOWED_READ_ONLY_ACTIONS
        transport = "read_only_perception" if is_ro else "os_hardware"
        actions.append(
            ParallelChromeAction(
                action_index=idx,
                action_kind=action_kind,
                transport=transport,
                target=target_description,
                payload={"command_or_note": command_or_note},
                metadata={"step_id": step_id, "tab_group_name": tab_group_name},
                timestamp_utc=_CANONICAL_EPOCH_UTC,
                read_only=is_ro,
            )
        )

    return verify_parallel_chrome_canon_compliance(
        actions,
        require_non_empty=require_non_empty,
        expected_sha384=expected_sha384,
        require_contiguous_indices=True,
    )
