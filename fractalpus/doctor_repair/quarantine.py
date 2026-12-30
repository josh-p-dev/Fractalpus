"""Safe quarantine helper: preserve corrupt state under ``.ops/quarantine/<ts>/`` before repair."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone
from pathlib import Path


def make_quarantine_timestamp() -> str:
    """Return a filesystem-safe UTC timestamp string for quarantine directories."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")


def quarantine_file(
    ops_dir: Path,
    target: Path,
    *,
    timestamp: str,
    dry_run: bool,
) -> Path:
    """Copy ``target`` into ``<ops_dir>/quarantine/<timestamp>/...`` before mutation.

    In ``dry_run`` mode, computes and returns the destination path without
    creating directories or copying bytes.
    """
    resolved_ops = ops_dir.resolve()
    resolved_target = target.resolve()
    try:
        rel = resolved_target.relative_to(resolved_ops)
    except ValueError:
        rel = Path(resolved_target.name)

    dest = resolved_ops / "quarantine" / timestamp / rel
    if dest.exists():
        stem = dest.stem
        suffix = dest.suffix
        idx = 1
        while dest.exists():
            dest = dest.with_name(f"{stem}.{idx}{suffix}")
            idx += 1

    if not dry_run and resolved_target.is_file():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved_target, dest)
    return dest
