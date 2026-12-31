"""Safe quarantine helper: preserve corrupt state under ``.ops/quarantine/<ts>/`` before repair."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def make_quarantine_timestamp() -> str:
    """Return a filesystem-safe UTC timestamp string for quarantine directories."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``dest`` via a same-directory temp file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp.", suffix=".part")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_copy_file(src: Path, dest: Path) -> tuple[str, int]:
    """Atomically copy ``src`` to ``dest`` and return ``(sha256_hex, size_bytes)``."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp.", suffix=".part")
    tmp_path = Path(tmp_name)
    try:
        with src.open("rb") as src_fh, os.fdopen(fd, "wb") as dst_fh:
            while chunk := src_fh.read(65536):
                digest.update(chunk)
                size += len(chunk)
                dst_fh.write(chunk)
            dst_fh.flush()
        shutil.copystat(src, tmp_path)
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return digest.hexdigest(), size


def _append_manifest_entry(
    quarantine_root: Path,
    *,
    timestamp: str,
    entry: dict[str, Any],
) -> Path:
    """Atomically append a deterministic receipt entry to ``manifest.json``."""
    manifest_path = quarantine_root / "manifest.json"
    entries: list[dict[str, Any]] = []
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
        if isinstance(existing, dict) and isinstance(existing.get("entries"), list):
            entries = [item for item in existing["entries"] if isinstance(item, dict)]

    entries.append(entry)
    payload = {
        "schema_version": "1.0",
        "timestamp": timestamp,
        "entries": entries,
    }
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(manifest_path, encoded)
    return manifest_path


def quarantine_file(
    ops_dir: Path,
    target: Path,
    *,
    timestamp: str,
    dry_run: bool,
) -> Path:
    """Atomically copy ``target`` into ``<ops_dir>/quarantine/<timestamp>/...`` before mutation.

    In ``dry_run`` mode, computes and returns the destination path without
    creating directories, copying bytes, or writing a manifest receipt.
    """
    resolved_ops = ops_dir.resolve()
    resolved_target = target.resolve()
    try:
        rel = resolved_target.relative_to(resolved_ops)
    except ValueError:
        rel = Path(resolved_target.name)

    quarantine_root = resolved_ops / "quarantine" / timestamp
    dest = quarantine_root / rel
    if dest.exists():
        stem = dest.stem
        suffix = dest.suffix
        idx = 1
        while dest.exists():
            dest = dest.with_name(f"{stem}.{idx}{suffix}")
            idx += 1

    if not dry_run and resolved_target.is_file():
        sha256_hex, size_bytes = _atomic_copy_file(resolved_target, dest)
        entry = {
            "sha256": sha256_hex,
            "size": size_bytes,
            "source_rel": rel.as_posix(),
            "dest_rel": dest.relative_to(quarantine_root).as_posix(),
            "timestamp": timestamp,
        }
        _append_manifest_entry(quarantine_root, timestamp=timestamp, entry=entry)
    return dest
