"""Fail-closed secret-leak and atomic schema migration guard for skill preferences."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_bytes, atomic_write_json

_SECRET_VALUE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("sk-", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")),
    ("ghp_", re.compile(r"\bghp_[A-Za-z0-9]{10,}")),
    ("github_pat_", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{10,}")),
    ("AIza", re.compile(r"\bAIza[0-9A-Za-z_-]{10,}")),
    ("Bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{8,}", re.IGNORECASE)),
    ("xoxb-", re.compile(r"\bxoxb-[A-Za-z0-9-]{8,}")),
    ("xoxp-", re.compile(r"\bxoxp-[A-Za-z0-9-]{8,}")),
    ("AKIA", re.compile(r"\bAKIA[0-9A-Z]{12,}")),
    ("PRIVATE KEY", re.compile(r"-----BEGIN\s+[^\r\n]*PRIVATE\s+KEY-----")),
)

_SENSITIVE_KEY_NAME_RE = re.compile(
    r"(?:^|[._-])("
    r"api[_-]?key|access[_-]?key|secret[_-]?key|auth[_-]?token|bearer[_-]?token|"
    r"private[_-]?key|client[_-]?secret|password|passwd|credential"
    r")(?:$|[._-])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SchemaMigrationReceipt:
    """Receipt describing the outcome of an atomic skill-prefs schema migration."""

    migrated: bool
    from_version: int
    to_version: int
    blocked_secret_keys: tuple[str, ...] = ()
    backup_path: Path | None = None


def _matches_secret_value(text: str) -> bool:
    return any(pattern.search(text) for _, pattern in _SECRET_VALUE_PATTERNS)


def _scan_secrets_recursive(value: Any, path: str, blocked: set[str]) -> None:
    if isinstance(value, str):
        if _matches_secret_value(value):
            blocked.add(path)
        return
    if isinstance(value, Mapping):
        for raw_key, raw_val in value.items():
            key_str = str(raw_key)
            key_path = f"{path}.{key_str}" if path else key_str
            if _matches_secret_value(key_str):
                blocked.add(key_path)
            if _SENSITIVE_KEY_NAME_RE.search(key_str) and isinstance(raw_val, str) and raw_val.strip():
                blocked.add(key_path)
            _scan_secrets_recursive(raw_val, key_path, blocked)
        return
    if isinstance(value, (list, tuple, set)):
        for idx, item in enumerate(value):
            _scan_secrets_recursive(item, f"{path}[{idx}]", blocked)


def scan_secret_keys(payload: Any) -> tuple[str, ...]:
    """Return sorted key paths containing secret-like values or sensitive credential fields."""
    blocked: set[str] = set()
    _scan_secrets_recursive(payload, "", blocked)
    return tuple(sorted(blocked))


def _parse_schema_version(raw: Any, *, default: int = 1) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, int):
        return raw if raw >= 1 else 0
    if isinstance(raw, float):
        return int(raw) if raw >= 1 else 0
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return default
        head = stripped.split(".", 1)[0]
        if head.isdigit():
            parsed = int(head)
            return parsed if parsed >= 1 else 0
        return 0
    return 0


def _format_target_version(existing_raw: Any, target_version: int) -> int | str:
    if isinstance(existing_raw, str) and "." in existing_raw.strip():
        return f"{target_version}.0"
    return target_version


def _build_backup_path(prefs_path: Path, from_version: int) -> Path:
    return prefs_path.with_name(f"{prefs_path.name}.v{from_version}.bak")


def migrate_skill_prefs_safely(
    prefs_path: Path | str,
    payload: Mapping[str, Any] | None,
    target_version: int,
) -> SchemaMigrationReceipt:
    """Validate, secret-scan, back up, and atomically migrate a skill_prefs.json file.

    Fails closed without modifying or destroying the existing file when:
    - Existing JSON on disk is corrupt, truncated, unreadable, or not an object.
    - The payload contains secret-like values or populated credential keys.
    - Backup verification or atomic replacement fails.
    """
    if isinstance(target_version, bool) or not isinstance(target_version, int) or target_version < 1:
        raise ValueError("target_version must be a positive integer.")

    path = Path(prefs_path)
    existing_bytes: bytes | None = None
    existing_doc: dict[str, Any] | None = None
    disk_version = 1

    if path.exists():
        try:
            existing_bytes = path.read_bytes()
            parsed = json.loads(existing_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return SchemaMigrationReceipt(
                migrated=False,
                from_version=0,
                to_version=target_version,
                blocked_secret_keys=(),
                backup_path=None,
            )
        if not isinstance(parsed, dict):
            return SchemaMigrationReceipt(
                migrated=False,
                from_version=0,
                to_version=target_version,
                blocked_secret_keys=(),
                backup_path=None,
            )
        existing_doc = parsed
        disk_version = _parse_schema_version(existing_doc.get("schema_version"), default=1)

    if payload is None:
        if existing_doc is None:
            candidate: dict[str, Any] = {"schema_version": target_version, "skills": {}}
            from_version = target_version
        else:
            candidate = copy.deepcopy(existing_doc)
            from_version = disk_version
    elif not isinstance(payload, Mapping):
        return SchemaMigrationReceipt(
            migrated=False,
            from_version=disk_version if existing_doc is not None else 0,
            to_version=target_version,
            blocked_secret_keys=(),
            backup_path=None,
        )
    else:
        candidate = copy.deepcopy(dict(payload))
        from_version = (
            disk_version
            if existing_doc is not None
            else _parse_schema_version(candidate.get("schema_version"), default=1)
        )

    blocked = scan_secret_keys(candidate)
    if blocked:
        return SchemaMigrationReceipt(
            migrated=False,
            from_version=from_version,
            to_version=target_version,
            blocked_secret_keys=blocked,
            backup_path=None,
        )

    if "skills" in candidate and not isinstance(candidate["skills"], dict):
        return SchemaMigrationReceipt(
            migrated=False,
            from_version=from_version,
            to_version=target_version,
            blocked_secret_keys=(),
            backup_path=None,
        )

    upgraded = copy.deepcopy(candidate)
    raw_version_hint = (
        existing_doc.get("schema_version")
        if existing_doc is not None and "schema_version" in existing_doc
        else candidate.get("schema_version")
    )
    upgraded["schema_version"] = _format_target_version(raw_version_hint, target_version)
    if "skills" not in upgraded:
        upgraded["skills"] = {}
    if from_version < target_version:
        upgraded["migrated_from_version"] = from_version

    backup_path: Path | None = None
    if existing_bytes is not None:
        backup_path = _build_backup_path(path, from_version)
        try:
            atomic_write_bytes(backup_path, existing_bytes)
            if backup_path.read_bytes() != existing_bytes:
                return SchemaMigrationReceipt(
                    migrated=False,
                    from_version=from_version,
                    to_version=target_version,
                    blocked_secret_keys=(),
                    backup_path=None,
                )
        except OSError:
            return SchemaMigrationReceipt(
                migrated=False,
                from_version=from_version,
                to_version=target_version,
                blocked_secret_keys=(),
                backup_path=None,
            )

    try:
        atomic_write_json(path, upgraded)
    except OSError:
        if existing_bytes is not None:
            try:
                atomic_write_bytes(path, existing_bytes)
            except OSError:
                pass
        return SchemaMigrationReceipt(
            migrated=False,
            from_version=from_version,
            to_version=target_version,
            blocked_secret_keys=(),
            backup_path=backup_path,
        )

    return SchemaMigrationReceipt(
        migrated=True,
        from_version=from_version,
        to_version=target_version,
        blocked_secret_keys=(),
        backup_path=backup_path,
    )


__all__ = [
    "SchemaMigrationReceipt",
    "migrate_skill_prefs_safely",
    "scan_secret_keys",
]
