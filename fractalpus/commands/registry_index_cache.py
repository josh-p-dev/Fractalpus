"""Atomic, fingerprint-keyed registry index cache for skills and CLI command cells.

Pure Python 3.10+ stdlib only. Persists a BOM-free UTF-8 JSON index under
``.ops/cache/registry_index.json`` (configurable via ``cache_path``) and fails
open on unwritable or read-only directories so CLI commands never crash.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CACHE_SCHEMA_VERSION = "fractalpus.registry_index.v1"
DEFAULT_CACHE_RELPATH = Path(".ops") / "cache" / "registry_index.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def default_cache_path(repo_root: Path | None = None) -> Path:
    """Return the default repo-local cache file path."""
    root = repo_root if repo_root is not None else Path(__file__).resolve().parents[2]
    return root / DEFAULT_CACHE_RELPATH


def _sha384_file(path: Path) -> str:
    digest = hashlib.sha384()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _scan_skill_files(
    skills_dir: Path | None,
    *,
    include_content_hash: bool = True,
) -> list[dict[str, Any]]:
    """List ``skills/*/SKILL.md`` using ``os.scandir`` (no ``glob``/``rglob``)."""
    if skills_dir is None or not skills_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    try:
        with os.scandir(skills_dir) as top_iter:
            for entry in top_iter:
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    skill_md = Path(entry.path) / "SKILL.md"
                    if not skill_md.is_file():
                        continue
                    st = skill_md.stat()
                    record: dict[str, Any] = {
                        "path": f"{entry.name}/SKILL.md",
                        "mtime_ns": int(st.st_mtime_ns),
                        "size": int(st.st_size),
                    }
                    if include_content_hash:
                        record["sha384"] = _sha384_file(skill_md)
                    records.append(record)
                except OSError:
                    continue
    except OSError:
        return []
    records.sort(key=lambda r: r["path"])
    return records


def _scan_command_files(
    commands_dir: Path | None,
    *,
    include_content_hash: bool = True,
) -> list[dict[str, Any]]:
    """List ``fractalpus/commands/*_cmd.py`` using ``os.scandir`` (no ``glob``/``rglob``)."""
    if commands_dir is None or not commands_dir.is_dir():
        return []
    records: list[dict[str, Any]] = []
    try:
        with os.scandir(commands_dir) as it:
            for entry in it:
                name = entry.name
                if name.startswith("_") or not name.endswith("_cmd.py"):
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    cmd_path = Path(entry.path)
                    record: dict[str, Any] = {
                        "path": name,
                        "mtime_ns": int(st.st_mtime_ns),
                        "size": int(st.st_size),
                    }
                    if include_content_hash:
                        record["sha384"] = _sha384_file(cmd_path)
                    records.append(record)
                except OSError:
                    continue
    except OSError:
        return []
    records.sort(key=lambda r: r["path"])
    return records


def _digest_records(records: list[dict[str, Any]]) -> str:
    canonical = json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(canonical).hexdigest()


def compute_registry_fingerprint(
    skills_dir: Path | None = None,
    commands_dir: Path | None = None,
    *,
    include_content_hash: bool = True,
) -> dict[str, Any]:
    """Compute mtime_ns + size + SHA-384 fingerprints for skills and command cells."""
    skill_records = _scan_skill_files(skills_dir, include_content_hash=include_content_hash)
    cmd_records = _scan_command_files(commands_dir, include_content_hash=include_content_hash)
    skills_fp = _digest_records(skill_records)
    commands_fp = _digest_records(cmd_records)
    combined_payload = f"skills:{skills_fp}|commands:{commands_fp}".encode()
    combined_fp = hashlib.sha384(combined_payload).hexdigest()
    return {
        "skills": skills_fp,
        "commands": commands_fp,
        "combined": combined_fp,
        "skills_count": len(skill_records),
        "commands_count": len(cmd_records),
        "skills_files": skill_records,
        "commands_files": cmd_records,
    }


def _empty_index() -> dict[str, Any]:
    return {
        "schema": CACHE_SCHEMA_VERSION,
        "generated_at": _utc_now_iso(),
        "skills": None,
        "commands": None,
    }


def load_registry_index(cache_path: Path | None = None) -> dict[str, Any] | None:
    """Load and schema-validate the cached registry index, or return ``None``."""
    target = cache_path if cache_path is not None else default_cache_path()
    if not target.is_file():
        return None
    try:
        raw = target.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict) or data.get("schema") != CACHE_SCHEMA_VERSION:
        return None
    return data


def save_registry_index(
    index_data: dict[str, Any],
    cache_path: Path | None = None,
) -> bool:
    """Atomically write BOM-free UTF-8 JSON to ``cache_path``. Fail-open on ``OSError``."""
    target = cache_path if cache_path is not None else default_cache_path()
    tmp_path: str | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(index_data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=".registry_index_",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(payload)
            fh.flush()
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except OSError:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return False


def _context_digest(context_key: str) -> str:
    return hashlib.sha384(context_key.encode("utf-8")).hexdigest()


def get_or_build_skills_index(
    skills_dir: Path,
    builder: Callable[[], list[dict[str, Any]]],
    *,
    cache_path: Path | None = None,
    context_key: str = "",
) -> list[dict[str, Any]]:
    """Return cached skill metadata when fingerprint matches, otherwise rebuild atomically."""
    resolved_cache = cache_path if cache_path is not None else default_cache_path(skills_dir.parent)
    records = _scan_skill_files(skills_dir, include_content_hash=True)
    fingerprint = _digest_records(records)
    ctx_hash = _context_digest(context_key)

    cached = load_registry_index(resolved_cache)
    if isinstance(cached, dict):
        section = cached.get("skills")
        if (
            isinstance(section, dict)
            and section.get("fingerprint") == fingerprint
            and section.get("context_hash") == ctx_hash
            and isinstance(section.get("entries"), list)
        ):
            return section["entries"]

    entries = builder()
    doc = cached if isinstance(cached, dict) else _empty_index()
    doc["schema"] = CACHE_SCHEMA_VERSION
    doc["generated_at"] = _utc_now_iso()
    doc["skills"] = {
        "fingerprint": fingerprint,
        "context_hash": ctx_hash,
        "count": len(entries),
        "entries": entries,
    }
    save_registry_index(doc, resolved_cache)
    return entries


def get_or_build_commands_index(
    commands_dir: Path,
    builder: Callable[[], list[dict[str, Any]]],
    *,
    cache_path: Path | None = None,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Return cached command metadata when fingerprint matches, otherwise rebuild atomically."""
    resolved_cache = cache_path if cache_path is not None else default_cache_path(repo_root)
    records = _scan_command_files(commands_dir, include_content_hash=True)
    fingerprint = _digest_records(records)

    cached = load_registry_index(resolved_cache)
    if isinstance(cached, dict):
        section = cached.get("commands")
        if (
            isinstance(section, dict)
            and section.get("fingerprint") == fingerprint
            and isinstance(section.get("entries"), list)
        ):
            return section["entries"]

    entries = builder()
    doc = cached if isinstance(cached, dict) else _empty_index()
    doc["schema"] = CACHE_SCHEMA_VERSION
    doc["generated_at"] = _utc_now_iso()
    doc["commands"] = {
        "fingerprint": fingerprint,
        "count": len(entries),
        "entries": entries,
    }
    save_registry_index(doc, resolved_cache)
    return entries
