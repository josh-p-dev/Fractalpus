"""Structured, expiring cross-shift pinned override ledger.

Pure Python stdlib storage backed by atomic JSON writes via ``fractalpus.fs_atomic``.
Active overrides are injected above narrative handoff prose during shift compaction;
revoked and expired overrides are excluded and their stale prose holds are stripped.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json

LEDGER_SCHEMA_VERSION = "1.0"
LEDGER_FILENAME = "override_ledger.json"


def _utc_now(now_utc: datetime | str | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if isinstance(now_utc, datetime):
        if now_utc.tzinfo is None:
            return now_utc.replace(tzinfo=timezone.utc)
        return now_utc.astimezone(timezone.utc)
    return parse_iso_utc(now_utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime.

    Raises ``ValueError`` for empty or invalid timestamps.
    """
    if not isinstance(value, str):
        raise TypeError(f"Expected ISO-8601 timestamp string, got {type(value).__name__}")
    raw = value.strip()
    if not raw:
        raise ValueError("Timestamp string must not be empty")
    candidate = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 timestamp: {value!r}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def resolve_ledger_path(
    repo_root: Path | str | None = None,
    *,
    ops_dir: Path | str | None = None,
) -> Path:
    """Resolve ``<ops_dir>/override_ledger.json`` or ``<repo_root>/.ops/override_ledger.json``."""
    if ops_dir is not None:
        return Path(ops_dir) / LEDGER_FILENAME
    base = Path(repo_root) if repo_root is not None else Path.cwd()
    return base / ".ops" / LEDGER_FILENAME


def _record_digest(record: dict[str, Any]) -> str:
    canonical = {
        "id": record["id"],
        "text": record["text"],
        "status": record["status"],
        "created_utc": record["created_utc"],
        "expires_utc": record.get("expires_utc"),
        "revoked_utc": record.get("revoked_utc"),
        "revoked_reason": record.get("revoked_reason"),
        "supersedes": record.get("supersedes"),
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def compute_ledger_digest(records: list[dict[str, Any]]) -> str:
    """Compute a deterministic SHA-256 digest over a list of override records."""
    normalized = [
        {
            "id": str(r.get("id", "")),
            "text": str(r.get("text", "")),
            "created_utc": str(r.get("created_utc", "")),
            "expires_utc": r.get("expires_utc"),
            "supersedes": r.get("supersedes"),
        }
        for r in records
    ]
    normalized.sort(key=lambda item: (item["id"], item["created_utc"]))
    blob = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _is_expired(record: dict[str, Any], now: datetime) -> bool:
    expires_raw = record.get("expires_utc")
    if not expires_raw:
        return False
    try:
        expires_dt = parse_iso_utc(str(expires_raw))
    except ValueError:
        return True
    return expires_dt <= now


def _is_active(record: dict[str, Any], now: datetime) -> bool:
    return record.get("status") == "active" and not _is_expired(record, now)


def _load_ledger(ledger_path: Path) -> dict[str, Any]:
    if not ledger_path.is_file():
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "overrides": [],
        }
    raw = ledger_path.read_text(encoding="utf-8")
    if not raw.strip():
        return {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "overrides": [],
        }
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("overrides"), list):
        raise TypeError(f"Malformed override ledger at {ledger_path}")
    return data


def _save_ledger(ledger_path: Path, data: dict[str, Any]) -> None:
    payload = {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "overrides": data["overrides"],
    }
    atomic_write_json(ledger_path, payload, indent=2, sort_keys=True)


def add_override(
    text: str,
    *,
    expires_utc: str | None = None,
    supersedes: str | None = None,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Add a new pinned override record and atomically persist the ledger.

    If ``supersedes`` is supplied, the prior override with that ID is automatically
    marked ``revoked`` with ``revoked_reason="superseded_by:<new_id>"``.
    """
    directive = str(text or "").strip()
    if not directive:
        raise ValueError("Override text must not be empty")

    expires_norm: str | None = None
    if expires_utc is not None and str(expires_utc).strip() != "":
        expires_norm = _format_utc(parse_iso_utc(str(expires_utc)))

    now = _utc_now(now_utc)
    now_iso = _format_utc(now)
    ledger_path = resolve_ledger_path(repo_root, ops_dir=ops_dir)
    data = _load_ledger(ledger_path)
    overrides: list[dict[str, Any]] = data["overrides"]

    superseded_target: dict[str, Any] | None = None
    supersedes_id = str(supersedes).strip() if supersedes else None
    if supersedes_id:
        for existing in overrides:
            if existing.get("id") == supersedes_id:
                superseded_target = existing
                break
        if superseded_target is None:
            raise KeyError(f"Cannot supersede unknown override id: {supersedes_id}")

    id_seed = f"{directive}|{now_iso}|{len(overrides)}|{supersedes_id or ''}|{expires_norm or ''}"
    override_id = f"ovr-{hashlib.sha256(id_seed.encode('utf-8')).hexdigest()[:12]}"

    if superseded_target is not None:
        superseded_target["status"] = "revoked"
        superseded_target["revoked_utc"] = now_iso
        superseded_target["revoked_reason"] = f"superseded_by:{override_id}"
        superseded_target["digest"] = _record_digest(superseded_target)

    record: dict[str, Any] = {
        "id": override_id,
        "text": directive,
        "status": "active",
        "created_utc": now_iso,
        "expires_utc": expires_norm,
        "revoked_utc": None,
        "revoked_reason": None,
        "supersedes": supersedes_id,
    }
    record["digest"] = _record_digest(record)
    overrides.append(record)
    _save_ledger(ledger_path, data)
    return dict(record)


def revoke_override(
    override_id: str,
    *,
    reason: str | None = None,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    now_utc: datetime | str | None = None,
) -> dict[str, Any]:
    """Revoke an existing override by ID and persist atomically."""
    target_id = str(override_id or "").strip()
    if not target_id:
        raise ValueError("Override id must not be empty")

    now_iso = _format_utc(_utc_now(now_utc))
    ledger_path = resolve_ledger_path(repo_root, ops_dir=ops_dir)
    data = _load_ledger(ledger_path)
    overrides: list[dict[str, Any]] = data["overrides"]

    for record in overrides:
        if record.get("id") == target_id:
            record["status"] = "revoked"
            record["revoked_utc"] = now_iso
            record["revoked_reason"] = str(reason).strip() if reason else None
            record["digest"] = _record_digest(record)
            _save_ledger(ledger_path, data)
            return dict(record)

    raise KeyError(f"Unknown override id: {target_id}")


def list_overrides(
    *,
    include_all: bool = False,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    now_utc: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """List overrides from the ledger. By default returns only active, non-expired entries."""
    now = _utc_now(now_utc)
    ledger_path = resolve_ledger_path(repo_root, ops_dir=ops_dir)
    data = _load_ledger(ledger_path)
    out: list[dict[str, Any]] = []
    for record in data["overrides"]:
        expired = _is_expired(record, now)
        if not include_all and not _is_active(record, now):
            continue
        item = dict(record)
        item["expired"] = expired
        out.append(item)
    return out


def active_overrides(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    now_utc: datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Return only active (unrevoked and unexpired) override records."""
    return list_overrides(
        include_all=False,
        repo_root=repo_root,
        ops_dir=ops_dir,
        now_utc=now_utc,
    )


def render_active_overrides_block(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    now_utc: datetime | str | None = None,
) -> str:
    """Render a pinned Markdown block of active overrides with deterministic SHA-256 digest.

    Returns an empty string when there are no active overrides.
    """
    active = active_overrides(repo_root=repo_root, ops_dir=ops_dir, now_utc=now_utc)
    if not active:
        return ""
    digest = compute_ledger_digest(active)
    lines = [
        f"## Pinned Active Overrides (ledger_sha256={digest})",
    ]
    for record in active:
        suffix = f" (expires={record['expires_utc']})" if record.get("expires_utc") else ""
        lines.append(f"- [{record['id']}] {record['text']}{suffix}")
    return "\n".join(lines)


def strip_revoked_override_holds(
    text: str,
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    now_utc: datetime | str | None = None,
) -> tuple[str, int]:
    """Strip lines referencing revoked or expired override IDs or exact directive text.

    Returns ``(cleaned_text, stripped_count)``.
    """
    if not text:
        return "", 0
    now = _utc_now(now_utc)
    ledger_path = resolve_ledger_path(repo_root, ops_dir=ops_dir)
    data = _load_ledger(ledger_path)

    inactive_ids: set[str] = set()
    inactive_texts: set[str] = set()
    for record in data["overrides"]:
        if not _is_active(record, now):
            rid = str(record.get("id") or "").strip()
            rtext = str(record.get("text") or "").strip()
            if rid:
                inactive_ids.add(rid)
            if rtext:
                inactive_texts.add(rtext)

    if not inactive_ids and not inactive_texts:
        return text, 0

    kept: list[str] = []
    stripped_count = 0
    for line in text.splitlines():
        should_strip = False
        for rid in inactive_ids:
            if rid in line:
                should_strip = True
                break
        if not should_strip:
            for rtext in inactive_texts:
                if rtext and rtext in line:
                    should_strip = True
                    break
        if should_strip:
            stripped_count += 1
        else:
            kept.append(line)

    cleaned = "\n".join(kept)
    if text.endswith("\n") and cleaned:
        cleaned += "\n"
    return cleaned, stripped_count
