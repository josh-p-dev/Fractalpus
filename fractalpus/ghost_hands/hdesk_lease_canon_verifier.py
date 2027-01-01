"""Canon Law 1 verifier for the Native HDesk Lease-Bridge (HG-1, #9270).

Enforces Canon Law 1 fail-closed over HDesk virtual-desktop lease traces:
1. Strict separation of read-only perception (UIA/AX/WGC/DXGI/vision inspection)
   from hardware-only mutations (OS hardware mouse/keyboard input), rejecting
   synthetic bypass markers (``WM_SETTEXT``, ``bpy``, ``--background``,
   ``Runtime.evaluate``, ``fluidsynth``, ``-renderproject``, private OSC/RPC
   bypasses, and ``hardware_choreographer.BANNED_SHORTCUT_PATTERNS``).
2. Deterministic lease conflict rejection (duplicate ``desktop_name``,
   non-isolated/default desktop, expired TTL, conflicting active ``holder_cid``
   on the same desktop/window station).
3. Deterministic release semantics (active release frees the desktop for
   re-acquisition; unknown/already-released leases reported cleanly; expired
   leases deterministically reclaimed).
4. Deterministic ``SHA-384`` receipt digest over canonicalized verification traces.

Python 3.10+ pure stdlib only (uses ``datetime.timezone.utc``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.hardware_choreographer import BANNED_SHORTCUT_PATTERNS

__all__ = [
    "CANON_HARDWARE_MUTATION_OPS",
    "CANON_PERCEPTION_OPS",
    "EXTRA_BANNED_BYPASS_PATTERNS",
    "HDeskLeaseCanonReceipt",
    "HDeskLeaseRecord",
    "HDeskLeaseRegistry",
    "detect_banned_bypass_markers",
    "verify_hdesk_lease_canon_invariants",
]

CANON_PERCEPTION_OPS: frozenset[str] = frozenset(
    {
        "perception",
        "observe",
        "read_only_perception",
        "read_perception",
        "uia_inspect",
        "ax_inspect",
        "wgc_capture",
        "dxgi_capture",
        "vision_inspect",
        "inspect",
        "read",
    }
)

CANON_HARDWARE_MUTATION_OPS: frozenset[str] = frozenset(
    {
        "hardware_write",
        "hardware_action",
        "hardware_input",
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_type",
        "action",
        "write",
        "mutate",
    }
)

EXTRA_BANNED_BYPASS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "wm_settext_bypass",
        re.compile(r"\bwm_settext\b", re.IGNORECASE),
    ),
    (
        "bpy_bypass",
        re.compile(r"\bbpy\b", re.IGNORECASE),
    ),
    (
        "headless_background_flag",
        re.compile(r"(?:^|\s)--background(?:\s|$)", re.IGNORECASE),
    ),
    (
        "runtime_evaluate_bypass",
        re.compile(r"runtime\.evaluate", re.IGNORECASE),
    ),
    (
        "fluidsynth_bypass",
        re.compile(r"\bfluidsynth\b", re.IGNORECASE),
    ),
    (
        "renderproject_flag",
        re.compile(r"(?:^|\s)-renderproject(?:\s|$)", re.IGNORECASE),
    ),
    (
        "private_osc_rpc_bypass",
        re.compile(
            r"\b(?:private\s+(?:osc|rpc)|(?:osc|rpc)\s+(?:bypass|inject|driver))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "cdp_js_bypass",
        re.compile(r"\bcdp[_-]?js\b", re.IGNORECASE),
    ),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_op(raw_op: str) -> str:
    return raw_op.strip().lower().replace("-", "_").replace(" ", "_")


def _canonical_sha384_digest(canonical_items: Sequence[dict[str, Any]]) -> str:
    payload = json.dumps(
        list(canonical_items),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha384(payload).hexdigest()


def detect_banned_bypass_markers(
    *fragments: Any,
    metadata: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Scan text fragments and metadata for Canon Law 1 synthetic bypass markers."""
    parts: list[str] = []
    for frag in fragments:
        if frag is not None:
            parts.append(str(frag))
    if isinstance(metadata, Mapping):
        for key, value in metadata.items():
            parts.append(str(key))
            parts.append(str(value))
    haystack = " ".join(parts)
    if not haystack.strip():
        return ()

    hits: list[str] = []
    for rule_name, pattern in BANNED_SHORTCUT_PATTERNS:
        if pattern.search(haystack):
            hits.append(rule_name)
    for rule_name, pattern in EXTRA_BANNED_BYPASS_PATTERNS:
        if pattern.search(haystack):
            hits.append(rule_name)
    return tuple(dict.fromkeys(hits))


@dataclass(frozen=True)
class HDeskLeaseRecord:
    """Immutable trace record for a single HDesk lease-bridge event."""

    event_type: str = "acquire"
    lease_id: str = ""
    holder_cid: str = ""
    desktop_name: str = ""
    window_station: str = "WinSta0"
    isolated: bool = False
    expires_at_ms: int = 0
    operation_kind: str = ""
    detail: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def canonical_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable, deterministically ordered representation."""
        meta_copy: dict[str, Any] = {}
        if isinstance(self.metadata, Mapping):
            for key in sorted(self.metadata.keys(), key=str):
                val = self.metadata[key]
                if isinstance(val, (str, int, float, bool)) or val is None:
                    meta_copy[str(key)] = val
                else:
                    meta_copy[str(key)] = repr(val)
        return {
            "event_type": _normalize_op(self.event_type),
            "lease_id": str(self.lease_id),
            "holder_cid": str(self.holder_cid),
            "desktop_name": str(self.desktop_name),
            "window_station": str(self.window_station),
            "isolated": bool(self.isolated),
            "expires_at_ms": int(self.expires_at_ms),
            "operation_kind": _normalize_op(self.operation_kind),
            "detail": str(self.detail),
            "metadata": meta_copy,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the record to a plain dictionary."""
        return self.canonical_dict()


@dataclass(frozen=True)
class HDeskLeaseCanonReceipt:
    """Deterministic SHA-384 receipt produced by HDesk lease Canon Law 1 verification."""

    compliant: bool
    total_events: int
    perception_ops: int
    hardware_mutation_ops: int
    accepted_count: int
    rejected_count: int
    released_count: int
    reclaimed_expired_count: int
    violations: tuple[str, ...]
    sha384_digest: str
    verified_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize the receipt to a JSON-compatible dictionary."""
        return {
            "compliant": bool(self.compliant),
            "total_events": int(self.total_events),
            "perception_ops": int(self.perception_ops),
            "hardware_mutation_ops": int(self.hardware_mutation_ops),
            "accepted_count": int(self.accepted_count),
            "rejected_count": int(self.rejected_count),
            "released_count": int(self.released_count),
            "reclaimed_expired_count": int(self.reclaimed_expired_count),
            "violations": list(self.violations),
            "sha384_digest": str(self.sha384_digest),
            "verified_at_utc": str(self.verified_at_utc),
        }


class HDeskLeaseRegistry:
    """Deterministic in-memory registry tracking HDesk lease ownership and releases."""

    def __init__(self) -> None:
        self._active_by_id: dict[str, dict[str, Any]] = {}
        self._active_by_desktop: dict[str, str] = {}
        self._released_ids: set[str] = set()
        self.reclaimed_expired_count: int = 0

    @staticmethod
    def _desktop_key(desktop_name: str, window_station: str) -> str:
        ws = window_station.strip().lower() or "winsta0"
        return f"{ws}\\{desktop_name.strip().lower()}"

    def reclaim_expired(self, now_ms: int) -> int:
        """Deterministically reclaim all expired active leases."""
        expired_ids = [
            lid
            for lid, entry in self._active_by_id.items()
            if int(entry["expires_at_ms"]) <= int(now_ms)
        ]
        for lid in expired_ids:
            entry = self._active_by_id.pop(lid)
            dkey = self._desktop_key(entry["desktop_name"], entry["window_station"])
            if self._active_by_desktop.get(dkey) == lid:
                self._active_by_desktop.pop(dkey, None)
            self.reclaimed_expired_count += 1
        return len(expired_ids)

    def acquire(self, record: HDeskLeaseRecord, now_ms: int) -> tuple[bool, str]:
        """Attempt to acquire an isolated HDesk lease deterministically."""
        self.reclaim_expired(now_ms)

        desktop_name = record.desktop_name.strip()
        if not desktop_name or desktop_name.lower() == "default":
            return False, "non_isolated_default_desktop"
        if not record.isolated:
            return False, "not_isolated"
        if int(record.expires_at_ms) <= int(now_ms):
            self.reclaimed_expired_count += 1
            return False, "ttl_expired"

        bypass_hits = detect_banned_bypass_markers(
            record.desktop_name,
            record.operation_kind,
            record.detail,
            metadata=record.metadata,
        )
        if bypass_hits:
            return False, f"banned_bypass_marker:{bypass_hits[0]}"

        dkey = self._desktop_key(record.desktop_name, record.window_station)
        existing_lid = self._active_by_desktop.get(dkey)
        if existing_lid is not None:
            existing = self._active_by_id.get(existing_lid)
            if existing is not None and existing["holder_cid"] != record.holder_cid:
                return False, "conflicting_holder_cid"
            return False, "duplicate_desktop"

        lease_id = record.lease_id.strip() or f"{dkey}:{record.holder_cid}"
        if lease_id in self._active_by_id:
            return False, "duplicate_lease_id"

        entry = {
            "lease_id": lease_id,
            "holder_cid": record.holder_cid,
            "desktop_name": desktop_name,
            "window_station": record.window_station.strip() or "WinSta0",
            "isolated": True,
            "expires_at_ms": int(record.expires_at_ms),
        }
        self._active_by_id[lease_id] = entry
        self._active_by_desktop[dkey] = lease_id
        self._released_ids.discard(lease_id)
        return True, "isolated_valid"

    def release(self, lease_id: str, now_ms: int) -> tuple[bool, str]:
        """Deterministically release an active lease, freeing its desktop."""
        lid = lease_id.strip()
        if not lid:
            return False, "unknown_lease"

        entry = self._active_by_id.get(lid)
        if entry is None:
            if lid in self._released_ids:
                return False, "already_released"
            return False, "unknown_lease"

        if int(entry["expires_at_ms"]) <= int(now_ms):
            self._active_by_id.pop(lid)
            dkey = self._desktop_key(entry["desktop_name"], entry["window_station"])
            if self._active_by_desktop.get(dkey) == lid:
                self._active_by_desktop.pop(dkey, None)
            self._released_ids.add(lid)
            self.reclaimed_expired_count += 1
            return False, "ttl_expired_reclaimed"

        self._active_by_id.pop(lid)
        dkey = self._desktop_key(entry["desktop_name"], entry["window_station"])
        if self._active_by_desktop.get(dkey) == lid:
            self._active_by_desktop.pop(dkey, None)
        self._released_ids.add(lid)
        return True, "released"

    def active_leases(self) -> list[dict[str, Any]]:
        """Return a snapshot of currently active leases."""
        return [dict(v) for v in self._active_by_id.values()]


def _coerce_record(
    raw: HDeskLeaseRecord | Mapping[str, Any],
    fallback_index: int,
) -> tuple[HDeskLeaseRecord | None, str | None]:
    if isinstance(raw, HDeskLeaseRecord):
        return raw, None
    if isinstance(raw, Mapping):
        try:
            expires_at_ms = int(raw.get("expires_at_ms", 0))
        except (TypeError, ValueError):
            expires_at_ms = 0
        meta = raw.get("metadata")
        meta_map: Mapping[str, Any] = meta if isinstance(meta, Mapping) else {}
        return (
            HDeskLeaseRecord(
                event_type=str(raw.get("event_type", "acquire")),
                lease_id=str(raw.get("lease_id", "")),
                holder_cid=str(raw.get("holder_cid", "")),
                desktop_name=str(raw.get("desktop_name", "")),
                window_station=str(raw.get("window_station", "WinSta0")),
                isolated=bool(raw.get("isolated", False)),
                expires_at_ms=expires_at_ms,
                operation_kind=str(raw.get("operation_kind", "")),
                detail=str(raw.get("detail", "")),
                metadata=dict(meta_map),
            ),
            None,
        )
    return None, f"event[{fallback_index}]:invalid_record_type:{type(raw).__name__}"


def verify_hdesk_lease_canon_invariants(
    now_ms: int,
    events: Sequence[HDeskLeaseRecord | Mapping[str, Any]],
) -> HDeskLeaseCanonReceipt:
    """Verify Canon Law 1 invariants fail-closed over an HDesk lease-bridge trace."""
    violations: list[str] = []
    canonical_items: list[dict[str, Any]] = []
    registry = HDeskLeaseRegistry()
    perception_ops = 0
    hardware_mutation_ops = 0
    accepted_count = 0
    rejected_count = 0
    released_count = 0

    if not isinstance(events, Sequence) or isinstance(events, (str, bytes)):
        violations.append(f"trace:invalid_events_container:{type(events).__name__}")
        return HDeskLeaseCanonReceipt(
            compliant=False,
            total_events=0,
            perception_ops=0,
            hardware_mutation_ops=0,
            accepted_count=0,
            rejected_count=0,
            released_count=0,
            reclaimed_expired_count=0,
            violations=tuple(violations),
            sha384_digest=_canonical_sha384_digest(canonical_items),
            verified_at_utc=_utc_now_iso(),
        )

    for idx, raw in enumerate(events):
        record, err = _coerce_record(raw, idx)
        if err is not None or record is None:
            violations.append(err or f"event[{idx}]:unparseable_event")
            rejected_count += 1
            canonical_items.append({"event_index": idx, "error": err or "unparseable_event"})
            continue

        canonical_items.append({"event_index": idx, **record.canonical_dict()})

        # Check synthetic bypass markers on every event.
        bypass_hits = detect_banned_bypass_markers(
            record.event_type,
            record.desktop_name,
            record.operation_kind,
            record.detail,
            metadata=record.metadata,
        )
        for rule in bypass_hits:
            violations.append(f"event[{idx}]:banned_bypass_marker:{rule}")

        op_norm = _normalize_op(record.operation_kind)
        if op_norm:
            if op_norm in CANON_PERCEPTION_OPS:
                perception_ops += 1
            elif op_norm in CANON_HARDWARE_MUTATION_OPS:
                hardware_mutation_ops += 1
            else:
                violations.append(f"event[{idx}]:invalid_operation_kind:{record.operation_kind!r}")

        etype = _normalize_op(record.event_type)
        if etype in ("acquire", "lease", "validate"):
            ok, reason = registry.acquire(record, now_ms)
            if ok:
                accepted_count += 1
            else:
                rejected_count += 1
                if not reason.startswith("banned_bypass_marker:"):
                    violations.append(f"event[{idx}]:lease_rejected:{reason}")
        elif etype == "release":
            ok, reason = registry.release(record.lease_id, now_ms)
            if ok:
                released_count += 1
            else:
                rejected_count += 1
                violations.append(f"event[{idx}]:release_rejected:{reason}")
        elif etype in CANON_PERCEPTION_OPS:
            if not op_norm:
                perception_ops += 1
        elif etype in CANON_HARDWARE_MUTATION_OPS:
            if not op_norm:
                hardware_mutation_ops += 1
        else:
            rejected_count += 1
            violations.append(f"event[{idx}]:unknown_event_type:{record.event_type!r}")

    return HDeskLeaseCanonReceipt(
        compliant=len(violations) == 0,
        total_events=len(events),
        perception_ops=perception_ops,
        hardware_mutation_ops=hardware_mutation_ops,
        accepted_count=accepted_count,
        rejected_count=rejected_count,
        released_count=released_count,
        reclaimed_expired_count=registry.reclaimed_expired_count,
        violations=tuple(violations),
        sha384_digest=_canonical_sha384_digest(canonical_items),
        verified_at_utc=_utc_now_iso(),
    )
