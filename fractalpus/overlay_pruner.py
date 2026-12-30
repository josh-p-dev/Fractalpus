"""Stale overlay blast pruning utilities.

Safely prunes expired, retired, stale, archived, or stale-blast overlay entries
while strictly preserving all active, non-expired overlays and any explicitly
protected overlay IDs.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

__all__ = [
    "STALE_STATUSES",
    "OverlayPruneReport",
    "is_overlay_stale",
    "prune_overlay_store",
    "prune_stale_overlays",
]

STALE_STATUSES: frozenset[str] = frozenset(
    {"expired", "retired", "stale", "archived", "pruned"}
)

_ID_KEYS: tuple[str, ...] = ("overlay_id", "id", "name")
_STATUS_KEYS: tuple[str, ...] = ("status", "state")
_EXPIRY_KEYS: tuple[str, ...] = ("expiry_utc", "expires_utc", "expires_at")
_TIMESTAMP_KEYS: tuple[str, ...] = (
    "updated_utc",
    "last_used_utc",
    "resolved_utc",
    "created_utc",
    "timestamp_utc",
    "created_at",
    "updated_at",
)


@dataclass(frozen=True)
class OverlayPruneReport:
    """Immutable receipt describing a stale-overlay prune operation."""

    total_before: int
    total_after: int
    pruned_count: int
    preserved_active_count: int
    pruned_ids: tuple[str, ...]
    active_ids: tuple[str, ...]
    dry_run: bool
    pruned_utc: str


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_overlay_id(record: Mapping[str, Any], index: int = 0) -> str:
    for key in _ID_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return f"overlay-{index}"


def _extract_status(record: Mapping[str, Any]) -> str:
    for key in _STATUS_KEYS:
        val = record.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def _extract_expiry_dt(record: Mapping[str, Any]) -> datetime | None:
    for key in _EXPIRY_KEYS:
        dt = _parse_iso_utc(record.get(key))
        if dt is not None:
            return dt
    return None


def _extract_age_dt(record: Mapping[str, Any]) -> datetime | None:
    for key in _TIMESTAMP_KEYS:
        dt = _parse_iso_utc(record.get(key))
        if dt is not None:
            return dt
    return None


def _has_blast_marker(record: Mapping[str, Any]) -> bool:
    if bool(record.get("stale_blast")) or bool(record.get("blast")):
        return True
    overlay_id = str(record.get("overlay_id") or record.get("id") or "").lower()
    if "stale_blast" in overlay_id or "blast" in overlay_id:
        return True
    tags = record.get("tags")
    if isinstance(tags, Sequence) and not isinstance(tags, (str, bytes)):
        lowered = {str(t).strip().lower() for t in tags}
        if "blast" in lowered or "stale_blast" in lowered:
            return True
    return False


def is_overlay_stale(
    record: Mapping[str, Any],
    *,
    now_dt: datetime | None = None,
    max_age_days: int = 14,
) -> bool:
    """Return True if an overlay record is stale and safe to prune.

    Never marks an explicitly active (``status == "active"`` or ``state == "active"``)
    and non-expired overlay as stale.
    """
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    status = _extract_status(record)
    expiry_dt = _extract_expiry_dt(record)
    is_expired = expiry_dt is not None and ref > expiry_dt

    # Strictly preserve active, non-expired overlays.
    if status == "active" and not is_expired:
        return False

    if is_expired:
        return True
    if status in STALE_STATUSES or status == "inactive":
        return True
    if record.get("retired") is True or record.get("expired") is True or record.get("stale") is True:
        return True
    if _has_blast_marker(record):
        return True

    age_dt = _extract_age_dt(record)
    return bool(age_dt is not None and max_age_days >= 0 and ref - age_dt > timedelta(days=max_age_days))


def prune_stale_overlays(
    overlays: Sequence[Mapping[str, Any]],
    *,
    now_dt: datetime | None = None,
    max_age_days: int = 14,
    protected_ids: Sequence[str] = (),
    dry_run: bool = False,
) -> tuple[list[dict[str, Any]], OverlayPruneReport]:
    """Filter stale overlays out of ``overlays`` and return ``(kept_overlays, report)``."""
    ref = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    protected = {str(pid).strip() for pid in protected_ids if str(pid).strip()}

    kept: list[dict[str, Any]] = []
    pruned_ids: list[str] = []
    active_ids: list[str] = []

    for idx, record in enumerate(overlays):
        rec_dict = dict(record)
        oid = _extract_overlay_id(rec_dict, idx)
        if oid in protected:
            kept.append(rec_dict)
            if _extract_status(rec_dict) == "active":
                active_ids.append(oid)
            continue

        if is_overlay_stale(rec_dict, now_dt=ref, max_age_days=max_age_days):
            pruned_ids.append(oid)
        else:
            kept.append(rec_dict)
            if _extract_status(rec_dict) == "active":
                active_ids.append(oid)

    report = OverlayPruneReport(
        total_before=len(overlays),
        total_after=len(kept),
        pruned_count=len(pruned_ids),
        preserved_active_count=len(active_ids),
        pruned_ids=tuple(pruned_ids),
        active_ids=tuple(active_ids),
        dry_run=bool(dry_run),
        pruned_utc=ref.isoformat(),
    )
    return kept, report


def _atomic_write_text(path: Path, text: str) -> None:
    tmp_path = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(text, encoding="utf-8")
    os.replace(tmp_path, path)


def prune_overlay_store(
    store_path: Path | str,
    *,
    now_dt: datetime | None = None,
    max_age_days: int = 14,
    protected_ids: Sequence[str] = (),
    dry_run: bool = False,
) -> OverlayPruneReport:
    """Prune stale overlays from a ``.json`` or ``.jsonl`` store file.

    Supports ``.json`` files containing either a top-level list or a mapping with
    an ``"overlays"`` list key, and ``.jsonl`` files with one JSON object per line.
    Rewrites the store atomically when ``dry_run=False``.
    """
    path = Path(store_path)
    suffix = path.suffix.lower()

    if suffix == ".jsonl":
        raw_lines = path.read_text(encoding="utf-8").splitlines()
        records: list[dict[str, Any]] = []
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            item = json.loads(stripped)
            if isinstance(item, Mapping):
                records.append(dict(item))
        kept, report = prune_stale_overlays(
            records,
            now_dt=now_dt,
            max_age_days=max_age_days,
            protected_ids=protected_ids,
            dry_run=dry_run,
        )
        if not dry_run:
            out_text = "".join(json.dumps(item, sort_keys=True) + "\n" for item in kept)
            _atomic_write_text(path, out_text)
        return report

    if suffix == ".json":
        payload = json.loads(path.read_text(encoding="utf-8"))
        wrapped_key: str | None = None
        if isinstance(payload, list):
            records = [dict(item) for item in payload if isinstance(item, Mapping)]
        elif isinstance(payload, dict) and isinstance(payload.get("overlays"), list):
            wrapped_key = "overlays"
            records = [
                dict(item) for item in payload["overlays"] if isinstance(item, Mapping)
            ]
        else:
            raise ValueError(
                f"Unsupported JSON overlay store structure in {path}; "
                "expected list or object with 'overlays' list."
            )

        kept, report = prune_stale_overlays(
            records,
            now_dt=now_dt,
            max_age_days=max_age_days,
            protected_ids=protected_ids,
            dry_run=dry_run,
        )
        if not dry_run:
            out_payload: Any = kept if wrapped_key is None else {**payload, wrapped_key: kept}
            _atomic_write_text(path, json.dumps(out_payload, indent=2, sort_keys=True) + "\n")
        return report

    raise ValueError(f"Unsupported overlay store format: {path.suffix!r} (expected .json or .jsonl)")
