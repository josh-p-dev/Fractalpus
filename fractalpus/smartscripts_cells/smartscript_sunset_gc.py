"""Receipt-backed SmartScript auto-deprecation and sunset garbage collection.

Deterministic staged lifecycle state machine converting sustained drift or
zero-usage receipts into ``active -> deprecated -> sunset_reclaimed``
transitions while protecting pinned packs and enforcing grace windows.

Pure Python 3.10+ stdlib only; zero external dependencies; zero invented caps.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "STATE_ACTIVE",
    "STATE_DEPRECATED",
    "STATE_SUNSET_RECLAIMED",
    "STATUS_INVALID_INPUT",
    "STATUS_OK",
    "VALID_STATES",
    "SmartScriptLifecycleRecord",
    "SunsetGCPlan",
    "SunsetGCReceipt",
    "SunsetTransitionDecision",
    "normalize_utc_timestamp",
    "plan_smartscript_sunset_gc",
    "write_sunset_gc_receipt_atomic",
]

RECEIPT_SCHEMA_VERSION = "1.0"

STATE_ACTIVE = "active"
STATE_DEPRECATED = "deprecated"
STATE_SUNSET_RECLAIMED = "sunset_reclaimed"
VALID_STATES = frozenset({STATE_ACTIVE, STATE_DEPRECATED, STATE_SUNSET_RECLAIMED})

STATUS_OK = "ok"
STATUS_INVALID_INPUT = "invalid_input"


def normalize_utc_timestamp(value: Any) -> datetime | None:
    """Normalize a datetime or ISO-8601 string to timezone-aware UTC.

    Naive datetimes and ISO strings without an offset are treated as UTC via
    ``replace(tzinfo=timezone.utc)``. Aware non-UTC datetimes are converted via
    ``astimezone(timezone.utc)``. Returns ``None`` for invalid values.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    normalized = normalize_utc_timestamp(value)
    return normalized.isoformat() if normalized is not None else None


@dataclass(frozen=True)
class SmartScriptLifecycleRecord:
    """Lifecycle snapshot for a single SmartScript pack."""

    pack_id: str
    state: str = STATE_ACTIVE
    pinned: bool = False
    deprecated_at_utc: datetime | None = None
    sunset_at_utc: datetime | None = None
    last_used_utc: datetime | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "state": self.state,
            "pinned": self.pinned,
            "deprecated_at_utc": _iso_utc(self.deprecated_at_utc),
            "sunset_at_utc": _iso_utc(self.sunset_at_utc),
            "last_used_utc": _iso_utc(self.last_used_utc),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SunsetTransitionDecision:
    """Per-pack transition decision emitted by sunset GC planning."""

    pack_id: str
    previous_state: str
    next_state: str
    pinned: bool
    changed: bool
    sunset_at_utc: datetime | None
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "previous_state": self.previous_state,
            "next_state": self.next_state,
            "pinned": self.pinned,
            "changed": self.changed,
            "sunset_at_utc": _iso_utc(self.sunset_at_utc),
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class SunsetGCReceipt:
    """Deterministic receipt emitted when packs are reclaimed by sunset GC."""

    schema_version: str
    generated_at_utc: datetime
    grace_window_seconds: float
    reclaimed_pack_ids: tuple[str, ...]
    deprecated_pack_ids: tuple[str, ...]
    recovered_pack_ids: tuple[str, ...]
    protected_pinned_pack_ids: tuple[str, ...]
    reasons_by_pack: dict[str, tuple[str, ...]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generated_at_utc": _iso_utc(self.generated_at_utc),
            "grace_window_seconds": self.grace_window_seconds,
            "reclaimed_pack_ids": list(self.reclaimed_pack_ids),
            "deprecated_pack_ids": list(self.deprecated_pack_ids),
            "recovered_pack_ids": list(self.recovered_pack_ids),
            "protected_pinned_pack_ids": list(self.protected_pinned_pack_ids),
            "reasons_by_pack": {
                pack_id: list(reasons)
                for pack_id, reasons in sorted(self.reasons_by_pack.items())
            },
        }


@dataclass(frozen=True)
class SunsetGCPlan:
    """Result of planning SmartScript sunset GC transitions."""

    status: str
    evaluated_at_utc: datetime | None
    grace_window_seconds: float
    decisions: tuple[SunsetTransitionDecision, ...]
    deprecated_pack_ids: tuple[str, ...]
    reclaimed_pack_ids: tuple[str, ...]
    recovered_pack_ids: tuple[str, ...]
    protected_pinned_pack_ids: tuple[str, ...]
    updated_records: tuple[SmartScriptLifecycleRecord, ...]
    receipt: SunsetGCReceipt | None
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "evaluated_at_utc": _iso_utc(self.evaluated_at_utc),
            "grace_window_seconds": self.grace_window_seconds,
            "decisions": [d.to_dict() for d in self.decisions],
            "deprecated_pack_ids": list(self.deprecated_pack_ids),
            "reclaimed_pack_ids": list(self.reclaimed_pack_ids),
            "recovered_pack_ids": list(self.recovered_pack_ids),
            "protected_pinned_pack_ids": list(self.protected_pinned_pack_ids),
            "updated_records": [r.to_dict() for r in self.updated_records],
            "receipt": self.receipt.to_dict() if self.receipt is not None else None,
            "errors": list(self.errors),
        }


def write_sunset_gc_receipt_atomic(receipt: SunsetGCReceipt, destination: Path | str) -> Path:
    """Atomically write a ``SunsetGCReceipt`` JSON file via temp file + ``os.replace``."""
    target = Path(destination)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _coerce_record(
    raw: Any,
    *,
    index: int,
) -> tuple[SmartScriptLifecycleRecord | None, str | None]:
    prefix = f"records[{index}]"
    if isinstance(raw, SmartScriptLifecycleRecord):
        pack_id = raw.pack_id
        state = raw.state
        pinned = raw.pinned
        deprecated_raw: Any = raw.deprecated_at_utc
        sunset_raw: Any = raw.sunset_at_utc
        last_used_raw: Any = raw.last_used_utc
        reason = raw.reason
    elif isinstance(raw, Mapping):
        pack_id = raw.get("pack_id")
        state = raw.get("state", STATE_ACTIVE)
        pinned = raw.get("pinned", False)
        deprecated_raw = raw.get("deprecated_at_utc")
        sunset_raw = raw.get("sunset_at_utc")
        last_used_raw = raw.get("last_used_utc")
        reason = raw.get("reason", "")
    else:
        return None, f"{prefix}: expected SmartScriptLifecycleRecord or Mapping, got {type(raw).__name__}"

    if not isinstance(pack_id, str) or not pack_id.strip():
        return None, f"{prefix}: pack_id must be a non-empty string"
    if not isinstance(state, str) or state not in VALID_STATES:
        return None, f"{prefix}: invalid state {state!r}"
    if not isinstance(pinned, bool):
        return None, f"{prefix}: pinned must be a bool"
    if not isinstance(reason, str):
        return None, f"{prefix}: reason must be a string"

    deprecated_at: datetime | None = None
    if deprecated_raw is not None:
        deprecated_at = normalize_utc_timestamp(deprecated_raw)
        if deprecated_at is None:
            return None, f"{prefix}: deprecated_at_utc must be a valid datetime or ISO-8601 string"

    sunset_at: datetime | None = None
    if sunset_raw is not None:
        sunset_at = normalize_utc_timestamp(sunset_raw)
        if sunset_at is None:
            return None, f"{prefix}: sunset_at_utc must be a valid datetime or ISO-8601 string"

    last_used: datetime | None = None
    if last_used_raw is not None:
        last_used = normalize_utc_timestamp(last_used_raw)
        if last_used is None:
            return None, f"{prefix}: last_used_utc must be a valid datetime or ISO-8601 string"

    return (
        SmartScriptLifecycleRecord(
            pack_id=pack_id.strip(),
            state=state,
            pinned=pinned,
            deprecated_at_utc=deprecated_at,
            sunset_at_utc=sunset_at,
            last_used_utc=last_used,
            reason=reason,
        ),
        None,
    )


def _normalize_id_set(value: Any, *, field_name: str) -> tuple[frozenset[str] | None, str | None]:
    if value is None:
        return frozenset(), None
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, (Sequence, AbstractSet)):
        return None, f"{field_name} must be a sequence or set of pack_id strings"
    items: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            return None, f"{field_name} entries must be non-empty strings"
        items.add(item.strip())
    return frozenset(items), None


def _fail_closed_plan(errors: Sequence[str], *, grace_seconds: float = 0.0) -> SunsetGCPlan:
    return SunsetGCPlan(
        status=STATUS_INVALID_INPUT,
        evaluated_at_utc=None,
        grace_window_seconds=grace_seconds,
        decisions=(),
        deprecated_pack_ids=(),
        reclaimed_pack_ids=(),
        recovered_pack_ids=(),
        protected_pinned_pack_ids=(),
        updated_records=(),
        receipt=None,
        errors=tuple(errors),
    )


def plan_smartscript_sunset_gc(
    records: Sequence[SmartScriptLifecycleRecord | Mapping[str, Any]] | None,
    *,
    drifted_pack_ids: Sequence[str] | AbstractSet[str] | None = None,
    zero_usage_pack_ids: Sequence[str] | AbstractSet[str] | None = None,
    now_utc: datetime | str | None = None,
    grace_window: timedelta = timedelta(days=7),
) -> SunsetGCPlan:
    """Plan deterministic SmartScript sunset GC transitions.

    Rules:
    - Pinned packs are immune: never deprecated or reclaimed, even under drift
      or zero-usage receipts past their grace window.
    - Non-pinned healthy packs (neither drifted nor zero-usage) remain
      ``active`` or recover from ``deprecated`` back to ``active``.
    - Newly degraded / zero-usage non-pinned ``active`` packs transition to
      ``deprecated`` with ``sunset_at_utc = now_utc + grace_window``.
    - Non-pinned ``deprecated`` packs whose ``sunset_at_utc`` is in the future
      remain ``deprecated`` and are NOT reclaimed.
    - Only non-pinned ``deprecated`` packs strictly at or past
      ``sunset_at_utc`` (and still eligible under drift/zero-usage receipts)
      transition to ``sunset_reclaimed`` with a structured ``SunsetGCReceipt``.
    - Invalid inputs, timestamps, or negative grace windows fail closed with
      ``status="invalid_input"`` and zero transitions.
    """
    errors: list[str] = []
    if not isinstance(grace_window, timedelta) or grace_window.total_seconds() < 0.0:
        return _fail_closed_plan(["grace_window must be a non-negative timedelta"])
    grace_seconds = float(grace_window.total_seconds())

    evaluated_at = datetime.now(timezone.utc) if now_utc is None else normalize_utc_timestamp(now_utc)
    if evaluated_at is None:
        errors.append("now_utc must be a valid datetime or ISO-8601 string")

    if (
        records is None
        or isinstance(records, (str, bytes, Mapping))
        or not isinstance(records, Sequence)
    ):
        errors.append("records must be a sequence of SmartScriptLifecycleRecord or Mapping")
        return _fail_closed_plan(errors, grace_seconds=grace_seconds)

    drifted_set, err_d = _normalize_id_set(drifted_pack_ids, field_name="drifted_pack_ids")
    if err_d is not None:
        errors.append(err_d)
    zero_usage_set, err_z = _normalize_id_set(zero_usage_pack_ids, field_name="zero_usage_pack_ids")
    if err_z is not None:
        errors.append(err_z)

    coerced_records: list[SmartScriptLifecycleRecord] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(records):
        rec, err = _coerce_record(raw, index=idx)
        if err is not None:
            errors.append(err)
        elif rec is not None:
            if rec.pack_id in seen_ids:
                errors.append(f"records[{idx}]: duplicate pack_id {rec.pack_id!r}")
            else:
                seen_ids.add(rec.pack_id)
                coerced_records.append(rec)

    if errors or evaluated_at is None or drifted_set is None or zero_usage_set is None:
        return _fail_closed_plan(errors, grace_seconds=grace_seconds)

    decisions: list[SunsetTransitionDecision] = []
    updated_records: list[SmartScriptLifecycleRecord] = []
    deprecated_ids: list[str] = []
    reclaimed_ids: list[str] = []
    recovered_ids: list[str] = []
    protected_pinned_ids: list[str] = []
    reasons_by_pack: dict[str, tuple[str, ...]] = {}

    for rec in sorted(coerced_records, key=lambda r: r.pack_id):
        eligibility_reasons: list[str] = []
        if rec.pack_id in drifted_set:
            eligibility_reasons.append("sustained_drift")
        if rec.pack_id in zero_usage_set:
            eligibility_reasons.append("zero_usage")
        eligible = bool(eligibility_reasons)

        if rec.pinned:
            protected_pinned_ids.append(rec.pack_id)
            reasons = ("pinned_immune",) if eligible else ("pinned_healthy",)
            decisions.append(
                SunsetTransitionDecision(
                    pack_id=rec.pack_id,
                    previous_state=rec.state,
                    next_state=rec.state,
                    pinned=True,
                    changed=False,
                    sunset_at_utc=rec.sunset_at_utc,
                    reasons=reasons,
                )
            )
            updated_records.append(rec)
            if eligible:
                reasons_by_pack[rec.pack_id] = reasons
            continue

        if rec.state == STATE_SUNSET_RECLAIMED:
            decisions.append(
                SunsetTransitionDecision(
                    pack_id=rec.pack_id,
                    previous_state=rec.state,
                    next_state=rec.state,
                    pinned=False,
                    changed=False,
                    sunset_at_utc=rec.sunset_at_utc,
                    reasons=("already_reclaimed",),
                )
            )
            updated_records.append(rec)
            continue

        if not eligible:
            if rec.state == STATE_DEPRECATED:
                recovered_ids.append(rec.pack_id)
                reasons = ("healthy_recovery",)
                decisions.append(
                    SunsetTransitionDecision(
                        pack_id=rec.pack_id,
                        previous_state=rec.state,
                        next_state=STATE_ACTIVE,
                        pinned=False,
                        changed=True,
                        sunset_at_utc=None,
                        reasons=reasons,
                    )
                )
                updated_records.append(
                    SmartScriptLifecycleRecord(
                        pack_id=rec.pack_id,
                        state=STATE_ACTIVE,
                        pinned=False,
                        deprecated_at_utc=None,
                        sunset_at_utc=None,
                        last_used_utc=rec.last_used_utc,
                        reason="healthy_recovery",
                    )
                )
                reasons_by_pack[rec.pack_id] = reasons
            else:
                decisions.append(
                    SunsetTransitionDecision(
                        pack_id=rec.pack_id,
                        previous_state=rec.state,
                        next_state=rec.state,
                        pinned=False,
                        changed=False,
                        sunset_at_utc=rec.sunset_at_utc,
                        reasons=("healthy",),
                    )
                )
                updated_records.append(rec)
            continue

        if rec.state == STATE_ACTIVE:
            sunset_at = evaluated_at + grace_window
            deprecated_ids.append(rec.pack_id)
            reasons = tuple(eligibility_reasons)
            decisions.append(
                SunsetTransitionDecision(
                    pack_id=rec.pack_id,
                    previous_state=STATE_ACTIVE,
                    next_state=STATE_DEPRECATED,
                    pinned=False,
                    changed=True,
                    sunset_at_utc=sunset_at,
                    reasons=reasons,
                )
            )
            updated_records.append(
                SmartScriptLifecycleRecord(
                    pack_id=rec.pack_id,
                    state=STATE_DEPRECATED,
                    pinned=False,
                    deprecated_at_utc=evaluated_at,
                    sunset_at_utc=sunset_at,
                    last_used_utc=rec.last_used_utc,
                    reason=",".join(reasons),
                )
            )
            reasons_by_pack[rec.pack_id] = reasons
            continue

        # rec.state == STATE_DEPRECATED and eligible
        if rec.sunset_at_utc is None:
            sunset_at = evaluated_at + grace_window
            reasons = (*eligibility_reasons, "grace_window_initialized")
            decisions.append(
                SunsetTransitionDecision(
                    pack_id=rec.pack_id,
                    previous_state=STATE_DEPRECATED,
                    next_state=STATE_DEPRECATED,
                    pinned=False,
                    changed=False,
                    sunset_at_utc=sunset_at,
                    reasons=reasons,
                )
            )
            updated_records.append(
                SmartScriptLifecycleRecord(
                    pack_id=rec.pack_id,
                    state=STATE_DEPRECATED,
                    pinned=False,
                    deprecated_at_utc=rec.deprecated_at_utc or evaluated_at,
                    sunset_at_utc=sunset_at,
                    last_used_utc=rec.last_used_utc,
                    reason=",".join(reasons),
                )
            )
            reasons_by_pack[rec.pack_id] = reasons
        elif evaluated_at < rec.sunset_at_utc:
            reasons = (*eligibility_reasons, "grace_window_active")
            decisions.append(
                SunsetTransitionDecision(
                    pack_id=rec.pack_id,
                    previous_state=STATE_DEPRECATED,
                    next_state=STATE_DEPRECATED,
                    pinned=False,
                    changed=False,
                    sunset_at_utc=rec.sunset_at_utc,
                    reasons=reasons,
                )
            )
            updated_records.append(rec)
            reasons_by_pack[rec.pack_id] = reasons
        else:
            reclaimed_ids.append(rec.pack_id)
            reasons = (*eligibility_reasons, "grace_window_expired")
            decisions.append(
                SunsetTransitionDecision(
                    pack_id=rec.pack_id,
                    previous_state=STATE_DEPRECATED,
                    next_state=STATE_SUNSET_RECLAIMED,
                    pinned=False,
                    changed=True,
                    sunset_at_utc=rec.sunset_at_utc,
                    reasons=reasons,
                )
            )
            updated_records.append(
                SmartScriptLifecycleRecord(
                    pack_id=rec.pack_id,
                    state=STATE_SUNSET_RECLAIMED,
                    pinned=False,
                    deprecated_at_utc=rec.deprecated_at_utc,
                    sunset_at_utc=rec.sunset_at_utc,
                    last_used_utc=rec.last_used_utc,
                    reason=",".join(reasons),
                )
            )
            reasons_by_pack[rec.pack_id] = reasons

    receipt: SunsetGCReceipt | None = None
    if reclaimed_ids or deprecated_ids or recovered_ids or any(
        r == ("pinned_immune",) for r in reasons_by_pack.values()
    ):
        receipt = SunsetGCReceipt(
            schema_version=RECEIPT_SCHEMA_VERSION,
            generated_at_utc=evaluated_at,
            grace_window_seconds=grace_seconds,
            reclaimed_pack_ids=tuple(reclaimed_ids),
            deprecated_pack_ids=tuple(deprecated_ids),
            recovered_pack_ids=tuple(recovered_ids),
            protected_pinned_pack_ids=tuple(protected_pinned_ids),
            reasons_by_pack=reasons_by_pack,
        )

    return SunsetGCPlan(
        status=STATUS_OK,
        evaluated_at_utc=evaluated_at,
        grace_window_seconds=grace_seconds,
        decisions=tuple(decisions),
        deprecated_pack_ids=tuple(deprecated_ids),
        reclaimed_pack_ids=tuple(reclaimed_ids),
        recovered_pack_ids=tuple(recovered_ids),
        protected_pinned_pack_ids=tuple(protected_pinned_ids),
        updated_records=tuple(updated_records),
        receipt=receipt,
        errors=(),
    )
