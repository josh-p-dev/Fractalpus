"""Lossless shift-handoff capsule integrity verifier preventing drift across rotations.

Verifies:
- Conversation ID (CID) well-formedness, non-self-referential rotation links,
  and stale/retired CID detection against optional live/retired CID sets.
- Dropped open-epic detection comparing ``previous_open_epics`` against
  ``handoff_open_epics`` (``open_epics`` / ``active_epics``) with explicit
  ``closed_epics`` / ``transferred_epics`` reason records.
- Secret-leak and machine-local host path drift via
  :func:`fractalpus.capsules.airlock.audit_capsule_airlock`.
- Schema continuity, monotonic UTC rotation timestamps, and a deterministic
  SHA-256 ``integrity_sha256`` verdict digest.

Pure Python 3.10+ stdlib + internal ``fractalpus.capsules`` imports only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.capsules.airlock import audit_capsule_airlock

__all__ = [
    "HANDOFF_INTEGRITY_SCHEMA_VERSION",
    "HandoffIntegrityReport",
    "verify_shift_handoff_integrity",
]

HANDOFF_INTEGRITY_SCHEMA_VERSION = "handoff_integrity.v1"

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_CID_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{5,127}$")
_ACTIVE_CID_KEYS: tuple[str, ...] = (
    "active_cid",
    "next_shift_cid",
    "coordinator_cid",
    "l0_cid",
    "l1_cid",
    "l2_cid",
    "l3_cid",
)
_ALL_CID_KEYS: tuple[str, ...] = ("parent_cid", "previous_cid", *_ACTIVE_CID_KEYS)


@dataclass(frozen=True)
class HandoffIntegrityReport:
    """Deterministic, JSON-serializable shift-handoff integrity verdict."""

    ok: bool
    violations: tuple[str, ...]
    integrity_sha256: str
    dropped_epics: tuple[str, ...]
    stale_cids: tuple[str, ...]
    airlock_findings: tuple[dict[str, Any], ...]
    schema_version: str = HANDOFF_INTEGRITY_SCHEMA_VERSION
    checked_cids: tuple[str, ...] = ()
    previous_open_epics: tuple[str, ...] = ()
    handoff_open_epics: tuple[str, ...] = ()
    timestamp_monotonic: bool = True

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic JSON-serializable dict representation."""
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "violations": list(self.violations),
            "integrity_sha256": self.integrity_sha256,
            "dropped_epics": list(self.dropped_epics),
            "stale_cids": list(self.stale_cids),
            "airlock_findings": [dict(f) for f in self.airlock_findings],
            "checked_cids": list(self.checked_cids),
            "previous_open_epics": list(self.previous_open_epics),
            "handoff_open_epics": list(self.handoff_open_epics),
            "timestamp_monotonic": self.timestamp_monotonic,
        }


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _is_valid_cid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    return bool(_UUID_RE.match(stripped) or _CID_TOKEN_RE.match(stripped))


def _parse_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _normalize_epic_id(item: Any) -> str | None:
    if isinstance(item, bool):
        return None
    if isinstance(item, int):
        return f"#{item}"
    if isinstance(item, str):
        stripped = item.strip()
        if not stripped:
            return None
        return stripped
    if isinstance(item, Mapping):
        for key in ("id", "epic", "epic_id", "number"):
            if key in item:
                norm = _normalize_epic_id(item[key])
                if norm:
                    return norm
    return None


def _extract_epic_set(raw: Any) -> set[str]:
    if raw is None or isinstance(raw, (str, bytes, bytearray)):
        return set()
    if not isinstance(raw, Iterable):
        return set()
    result: set[str] = set()
    for item in raw:
        norm = _normalize_epic_id(item)
        if norm:
            result.add(norm)
    return result


def _extract_accounted_epics(mapping: Mapping[str, Any], field_name: str) -> set[str]:
    raw = mapping.get(field_name)
    if raw is None:
        return set()
    accounted: set[str] = set()
    if isinstance(raw, Mapping):
        for key, val in raw.items():
            eid = _normalize_epic_id(key)
            if not eid:
                continue
            reason = val.get("reason", "") if isinstance(val, Mapping) else str(val or "")
            if str(reason).strip():
                accounted.add(eid)
        return accounted
    if isinstance(raw, (str, bytes, bytearray)) or not isinstance(raw, Sequence):
        return accounted
    for item in raw:
        if isinstance(item, Mapping):
            eid = _normalize_epic_id(item)
            reason = str(item.get("reason") or item.get("closure_reason") or "").strip()
            if eid and reason:
                accounted.add(eid)
    return accounted


def _extract_handoff_section(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    nested = payload.get("shift_handoff")
    if isinstance(nested, Mapping):
        return nested
    return payload


def _collect_cids(section: Mapping[str, Any], root: Mapping[str, Any]) -> tuple[dict[str, str], list[str]]:
    named: dict[str, str] = {}
    chain: list[str] = []

    sources: list[Mapping[str, Any]] = [root]
    if section is not root:
        sources.append(section)
    exact_cids = section.get("exact_cids")
    if isinstance(exact_cids, Mapping):
        sources.append(exact_cids)

    for src in sources:
        for key, val in src.items():
            if not isinstance(key, str):
                continue
            if (key in _ALL_CID_KEYS or key.endswith("_cid")) and val is not None:
                named[key] = str(val).strip() if isinstance(val, str) else repr(val)

    raw_chain = section.get("rotation_chain", root.get("rotation_chain", ()))
    if isinstance(raw_chain, Sequence) and not isinstance(raw_chain, (str, bytes, bytearray)):
        for item in raw_chain:
            chain.append(str(item).strip() if isinstance(item, str) else repr(item))

    return named, chain


def verify_shift_handoff_integrity(
    payload: Mapping[str, Any] | Any,
    *,
    previous_open_epics: Iterable[Any] | None = None,
    retired_cids: Iterable[str] | None = None,
    live_cids: Iterable[str] | None = None,
    previous_timestamp_utc: str | datetime | None = None,
    extra_airlock_patterns: Sequence[str] = (),
) -> HandoffIntegrityReport:
    """Verify lossless shift-handoff capsule integrity across rotations.

    Fail-closed checks:
    1. Secret-leak and machine-local path drift via ``audit_capsule_airlock``.
    2. CID format validation, non-self-referential rotation checks, and stale/retired
       CID detection against optional ``retired_cids`` / ``live_cids`` sets.
    3. Dropped open-epic detection comparing ``previous_open_epics`` against
       ``handoff_open_epics`` / ``open_epics`` / ``active_epics`` with explicit
       ``closed_epics`` / ``transferred_epics`` reason records.
    4. UTC timestamp parsing and monotonic rotation continuity.
    """
    violations: list[str] = []
    stale_cids: set[str] = set()
    checked_cids: list[str] = []
    dropped_epics: list[str] = []
    airlock_findings: list[dict[str, Any]] = []
    timestamp_monotonic = True

    if not isinstance(payload, Mapping):
        to_dict = getattr(payload, "to_dict", None)
        if callable(to_dict):
            payload = to_dict()
    if not isinstance(payload, Mapping):
        violations.append("payload must be a mapping or expose to_dict()")
        verdict_body = {
            "schema_version": HANDOFF_INTEGRITY_SCHEMA_VERSION,
            "ok": False,
            "violations": violations,
            "dropped_epics": [],
            "stale_cids": [],
            "airlock_findings": [],
            "checked_cids": [],
            "previous_open_epics": [],
            "handoff_open_epics": [],
            "timestamp_monotonic": False,
        }
        return HandoffIntegrityReport(
            ok=False,
            violations=tuple(violations),
            integrity_sha256=_canonical_sha256(verdict_body),
            dropped_epics=(),
            stale_cids=(),
            airlock_findings=(),
            timestamp_monotonic=False,
        )

    section = _extract_handoff_section(payload)

    # 1. Secret-leak and machine-local path drift via System-0 airlock.
    airlock_report = audit_capsule_airlock(payload, extra_patterns=extra_airlock_patterns)
    if not airlock_report.clean:
        airlock_findings = [f.to_dict() for f in airlock_report.findings]
        violations.append(
            f"airlock_failed: {airlock_report.findings_count} secret/local-path finding(s)"
        )

    # 2. CID format, self-reference, and stale/retired CID detection.
    retired_set = {str(c).strip() for c in (retired_cids or ()) if str(c).strip()}
    live_set = {str(c).strip() for c in (live_cids or ()) if str(c).strip()}
    has_live_set = live_cids is not None

    named_cids, chain_cids = _collect_cids(section, payload)
    for key, val in sorted(named_cids.items()):
        checked_cids.append(val)
        if not _is_valid_cid(val):
            violations.append(f"invalid_cid_format: {key}={val!r}")
            continue
        if key in _ACTIVE_CID_KEYS or key.endswith("_active_cid"):
            if val in retired_set:
                stale_cids.add(val)
                violations.append(f"stale_retired_cid: {key}={val}")
            elif has_live_set and val not in live_set:
                stale_cids.add(val)
                violations.append(f"stale_unlisted_cid: {key}={val}")

    for idx, val in enumerate(chain_cids):
        checked_cids.append(val)
        if not _is_valid_cid(val):
            violations.append(f"invalid_cid_format: rotation_chain[{idx}]={val!r}")
        if idx > 0 and val == chain_cids[idx - 1]:
            violations.append(f"self_referential_rotation: rotation_chain[{idx}] repeats prior CID")

    parent_cid = named_cids.get("parent_cid")
    next_shift_cid = named_cids.get("next_shift_cid")
    active_cid = named_cids.get("active_cid")
    if parent_cid and next_shift_cid and parent_cid == next_shift_cid:
        violations.append("self_referential_rotation: parent_cid equals next_shift_cid")
    if active_cid and next_shift_cid and active_cid == next_shift_cid:
        violations.append("self_referential_rotation: active_cid equals next_shift_cid")

    # 3. Dropped open-epic detection.
    prev_raw = (
        previous_open_epics
        if previous_open_epics is not None
        else section.get("previous_open_epics", payload.get("previous_open_epics"))
    )
    prev_epics = _extract_epic_set(prev_raw)

    active_runway = section.get("active_runway")
    runway_epics: Any = (
        active_runway.get("open_epics") if isinstance(active_runway, Mapping) else None
    )
    handoff_epics = (
        _extract_epic_set(section.get("handoff_open_epics"))
        | _extract_epic_set(section.get("open_epics"))
        | _extract_epic_set(section.get("active_epics"))
        | _extract_epic_set(runway_epics)
        | _extract_epic_set(payload.get("handoff_open_epics"))
        | _extract_epic_set(payload.get("open_epics"))
        | _extract_epic_set(payload.get("active_epics"))
    )

    accounted_epics = (
        _extract_accounted_epics(section, "closed_epics")
        | _extract_accounted_epics(section, "transferred_epics")
        | _extract_accounted_epics(payload, "closed_epics")
        | _extract_accounted_epics(payload, "transferred_epics")
    )

    if prev_epics:
        missing = sorted(prev_epics - handoff_epics - accounted_epics)
        if missing:
            dropped_epics = missing
            violations.append(f"dropped_open_epics: {', '.join(missing)}")

    # 4. UTC timestamp continuity.
    prev_ts_raw = (
        previous_timestamp_utc
        if previous_timestamp_utc is not None
        else section.get("previous_timestamp_utc", payload.get("previous_timestamp_utc"))
    )
    curr_ts_raw = section.get("timestamp_utc", payload.get("created_at_utc"))
    exp_ts_raw = section.get("expires_at_utc", payload.get("expires_at_utc"))

    prev_dt = _parse_utc(prev_ts_raw) if prev_ts_raw is not None else None
    curr_dt = _parse_utc(curr_ts_raw) if curr_ts_raw is not None else None
    exp_dt = _parse_utc(exp_ts_raw) if exp_ts_raw is not None else None

    if prev_ts_raw is not None and prev_dt is None:
        timestamp_monotonic = False
        violations.append(f"invalid_timestamp_utc: previous_timestamp_utc={prev_ts_raw!r}")
    if curr_ts_raw is not None and curr_dt is None:
        timestamp_monotonic = False
        violations.append(f"invalid_timestamp_utc: current_timestamp_utc={curr_ts_raw!r}")
    if exp_ts_raw is not None and exp_dt is None:
        timestamp_monotonic = False
        violations.append(f"invalid_timestamp_utc: expires_at_utc={exp_ts_raw!r}")

    if prev_dt is not None and curr_dt is not None and curr_dt < prev_dt:
        timestamp_monotonic = False
        violations.append("non_monotonic_timestamp: current timestamp precedes previous timestamp")
    if curr_dt is not None and exp_dt is not None and exp_dt <= curr_dt:
        timestamp_monotonic = False
        violations.append("non_monotonic_timestamp: expires_at_utc must follow created_at_utc")

    sorted_dropped = tuple(sorted(dropped_epics))
    sorted_stale = tuple(sorted(stale_cids))
    unique_checked = tuple(dict.fromkeys(checked_cids))
    sorted_prev = tuple(sorted(prev_epics))
    sorted_handoff = tuple(sorted(handoff_epics))
    ok = len(violations) == 0

    verdict_body: dict[str, Any] = {
        "schema_version": HANDOFF_INTEGRITY_SCHEMA_VERSION,
        "ok": ok,
        "violations": violations,
        "dropped_epics": list(sorted_dropped),
        "stale_cids": list(sorted_stale),
        "airlock_findings": airlock_findings,
        "checked_cids": list(unique_checked),
        "previous_open_epics": list(sorted_prev),
        "handoff_open_epics": list(sorted_handoff),
        "timestamp_monotonic": timestamp_monotonic,
    }
    return HandoffIntegrityReport(
        ok=ok,
        violations=tuple(violations),
        integrity_sha256=_canonical_sha256(verdict_body),
        dropped_epics=sorted_dropped,
        stale_cids=sorted_stale,
        airlock_findings=tuple(airlock_findings),
        checked_cids=unique_checked,
        previous_open_epics=sorted_prev,
        handoff_open_epics=sorted_handoff,
        timestamp_monotonic=timestamp_monotonic,
    )
