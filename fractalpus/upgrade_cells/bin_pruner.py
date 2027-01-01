"""Safe pruner for superseded versioned native binary directories."""

from __future__ import annotations

import re
import shutil
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

_SEMVER_DIR_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _parse_version_dir(name: str) -> tuple[int, int, int] | None:
    match = _SEMVER_DIR_RE.match(name.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    for item in directory.rglob("*"):
        if item.is_file():
            try:
                total += item.stat().st_size
            except OSError:
                continue
    return total


@dataclass(frozen=True)
class PruneResult:
    """Outcome of pruning superseded versioned binary directories."""

    kept_versions: tuple[str, ...]
    pruned_versions: tuple[str, ...]
    skipped_locked: tuple[str, ...]
    reclaimed_bytes: int


def prune_old_bin_dirs(
    bin_root: Path | str,
    *,
    current_version: str,
    rollback_count: int = 1,
    locked_paths: Collection[Path | str] = (),
    dry_run: bool = False,
) -> PruneResult:
    """Prune superseded versioned binary directories, keeping current + rollback slot(s).

    Never deletes active locked executables; reports total reclaimed bytes.
    """
    if rollback_count < 0:
        raise ValueError("rollback_count must be >= 0")

    root = Path(bin_root)
    if not root.is_dir():
        return PruneResult(
            kept_versions=(),
            pruned_versions=(),
            skipped_locked=(),
            reclaimed_bytes=0,
        )

    clean_current = current_version.strip().lstrip("v")
    locked_resolved = {Path(p).resolve() for p in locked_paths}

    version_dirs: list[tuple[tuple[int, int, int], Path]] = []
    for entry in root.iterdir():
        if not entry.is_dir():
            continue
        parsed = _parse_version_dir(entry.name)
        if parsed is not None:
            version_dirs.append((parsed, entry))

    version_dirs.sort(key=lambda item: item[0], reverse=True)

    keep_names: set[str] = set()
    candidates_for_rollback: list[Path] = []
    for _parsed, path in version_dirs:
        norm_name = path.name.strip().lstrip("v")
        if norm_name == clean_current:
            keep_names.add(path.name)
        else:
            candidates_for_rollback.append(path)

    for path in candidates_for_rollback[:rollback_count]:
        keep_names.add(path.name)

    kept: list[str] = []
    pruned: list[str] = []
    skipped_locked: list[str] = []
    reclaimed = 0

    for _parsed, path in version_dirs:
        if path.name in keep_names:
            kept.append(path.name)
            continue

        resolved_dir = path.resolve()
        has_locked_child = any(
            lp == resolved_dir or resolved_dir in lp.parents for lp in locked_resolved
        )
        if has_locked_child:
            skipped_locked.append(path.name)
            kept.append(path.name)
            continue

        dir_bytes = _dir_size_bytes(path)
        if dry_run:
            pruned.append(path.name)
            reclaimed += dir_bytes
            continue

        try:
            shutil.rmtree(path)
        except OSError:
            skipped_locked.append(path.name)
            kept.append(path.name)
            continue

        pruned.append(path.name)
        reclaimed += dir_bytes

    return PruneResult(
        kept_versions=tuple(kept),
        pruned_versions=tuple(pruned),
        skipped_locked=tuple(skipped_locked),
        reclaimed_bytes=reclaimed,
    )
