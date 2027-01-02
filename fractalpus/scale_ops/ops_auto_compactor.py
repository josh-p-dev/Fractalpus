"""Autonomous ``.ops/`` auto-compaction engine with active-shift immunity.

Pure Python 3.10+ stdlib (plus ``fractalpus.fs_atomic.atomic_write_json``)
layered cleanly on top of :func:`fractalpus.scale_ops.ops_bloat_gc.run_ops_bloat_gc`
without modifying ``ops_bloat_gc.py``.

Reclaims expired operational bloat under an ``.ops/`` directory:

1. ``stale_artifacts`` — expired ``*.stale.*`` / ``*.stale`` files anywhere under ``.ops/``
2. ``exorcism``        — stale ``exorcism/*.json`` reports
3. ``bus_cursors``     — dead ``bus_inbox/`` cursor/offset files (``*cursor*``, ``*.offset*``)
4. ``wheel_caches``    — old wheel caches (``*.whl``, ``wheel_cache/``, ``wheels/``,
                         ``cache/wheels/``, ``.cache/wheels/``)

Active-shift immunity (0% deletion) strictly protects ``MISSION.json``,
``SHIFT_HANDOFF.md``, ``SHIFT_HANDOFF.json``, ``CURRENT.md``,
``fractalpus.json``, active locks (``*.lock``, ``*.pid``, ``locks/**``),
live bus leases (``*lease*``, ``leases/**``, ``bus_leases/**``, ``bus/leases/**``),
and ``shifts/**``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.scale_ops.ops_bloat_gc import (
    SECONDS_PER_DAY,
    BloatGcConfig,
    run_ops_bloat_gc,
)

ACTIVE_SHIFT_PROTECTED_NAMES: tuple[str, ...] = (
    "MISSION.json",
    "SHIFT_HANDOFF.md",
    "SHIFT_HANDOFF.json",
    "CURRENT.md",
    "fractalpus.json",
)

ACTIVE_SHIFT_PROTECTED_GLOBS: tuple[str, ...] = (
    "*.lock",
    "*.pid",
    "locks/*",
    "locks/**",
    "*lease*",
    "leases/*",
    "leases/**",
    "bus_leases/*",
    "bus_leases/**",
    "bus/leases/*",
    "bus/leases/**",
    "shifts/*",
    "shifts/**",
)

_WHEEL_CACHE_REL_DIRS: tuple[str, ...] = (
    "wheel_cache",
    "wheels",
    "cache/wheels",
    ".cache/wheels",
)


@dataclass
class OpsAutoCompactConfig:
    """Configuration for :func:`run_ops_auto_compact`."""

    podcasts_ttl_seconds: float = 7 * SECONDS_PER_DAY
    tool_spools_ttl_seconds: float = 3 * SECONDS_PER_DAY
    stale_binaries_ttl_seconds: float = 1 * SECONDS_PER_DAY
    cache_ttl_seconds: float = 7 * SECONDS_PER_DAY
    exorcism_ttl_seconds: float = 7 * SECONDS_PER_DAY
    cursor_ttl_seconds: float = 3 * SECONDS_PER_DAY
    wheel_cache_ttl_seconds: float = 7 * SECONDS_PER_DAY
    dry_run: bool = True
    protected_names: tuple[str, ...] = ()
    protected_globs: tuple[str, ...] = ()
    repo_root: Path | None = None
    now: float | None = None


@dataclass
class OpsAutoCompactReceipt:
    """Structured SHA-384 receipt emitted by :func:`run_ops_auto_compact`."""

    ok: bool
    dry_run: bool
    ops_dir: str
    timestamp: str
    scanned_count: int = 0
    reclaimed_count: int = 0
    bytes_reclaimed: int = 0
    skipped_count: int = 0
    categories: dict[str, dict[str, int]] = field(default_factory=dict)
    deleted: list[dict[str, Any]] = field(default_factory=list)
    candidates: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    protected_skipped_count: int = 0
    bloat_gc_receipt: dict[str, Any] | None = None
    receipt_path: str | None = None
    sha384: str = ""
    schema_version: str = "1.0"

    def canonical_payload(self) -> dict[str, Any]:
        """Return the canonical payload hashed for the ``sha384`` digest."""
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "dry_run": self.dry_run,
            "ops_dir": self.ops_dir,
            "timestamp": self.timestamp,
            "scanned_count": self.scanned_count,
            "reclaimed_count": self.reclaimed_count,
            "bytes_reclaimed": self.bytes_reclaimed,
            "skipped_count": self.skipped_count,
            "protected_skipped_count": self.protected_skipped_count,
            "categories": self.categories,
            "deleted": self.deleted,
            "candidates": self.candidates,
            "skipped": self.skipped,
            "bloat_gc_receipt": self.bloat_gc_receipt,
        }

    def compute_sha384(self) -> str:
        """Compute deterministic SHA-384 hex digest over canonical payload."""
        raw = json.dumps(
            self.canonical_payload(),
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha384(raw).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-safe dictionary including ``sha384``."""
        digest = self.sha384 or self.compute_sha384()
        payload = self.canonical_payload()
        payload["receipt_path"] = self.receipt_path
        payload["sha384"] = digest
        return payload


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rel_posix(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.name


def _is_protected(path: Path, ops_dir: Path, config: OpsAutoCompactConfig) -> bool:
    name = path.name
    protected_names = set(ACTIVE_SHIFT_PROTECTED_NAMES)
    protected_names.update(config.protected_names)
    if name in protected_names:
        return True
    rel = _rel_posix(path, ops_dir)
    for prefix in ("shifts/", "locks/", "leases/", "bus_leases/", "bus/leases/"):
        if rel.startswith(prefix):
            return True
    for pattern in (*ACTIVE_SHIFT_PROTECTED_GLOBS, *config.protected_globs):
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel, pattern):
            return True
    return False


def _is_stale_name(name: str) -> bool:
    return name.endswith(".stale") or ".stale." in name


def _is_cursor_name(name: str) -> bool:
    low = name.lower()
    return "cursor" in low or ".offset" in low


def _iter_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    files: list[Path] = []
    for root, _dirs, filenames in os.walk(directory):
        root_path = Path(root)
        for fname in filenames:
            fpath = root_path / fname
            if fpath.is_file() or fpath.is_symlink():
                files.append(fpath)
    return sorted(files)


def _prune_empty_dirs(target_root: Path, ops_dir: Path) -> None:
    if not target_root.is_dir():
        return
    for root, dirs, _files in os.walk(target_root, topdown=False):
        root_path = Path(root)
        if root_path == ops_dir or root_path == target_root:
            continue
        rel = _rel_posix(root_path, ops_dir)
        if any(
            rel == p or rel.startswith(f"{p}/")
            for p in ("shifts", "locks", "leases", "bus_leases", "bus/leases")
        ):
            continue
        if not dirs:
            try:
                if not any(root_path.iterdir()):
                    root_path.rmdir()
            except OSError:
                pass


def _ensure_category(categories: dict[str, dict[str, int]], name: str) -> dict[str, int]:
    return categories.setdefault(
        name,
        {"scanned": 0, "reclaimed": 0, "bytes_reclaimed": 0, "skipped": 0},
    )


def _collect_auto_compact_candidates(
    ops_dir: Path,
    config: OpsAutoCompactConfig,
    now_ts: float,
    already_seen: set[str],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, int]], int, list[Path]]:
    candidates: list[dict[str, Any]] = []
    categories: dict[str, dict[str, int]] = {}
    protected_skipped = 0
    prune_roots: list[Path] = []

    def add_candidate(fpath: Path, category: str, ttl_seconds: float, label: str) -> None:
        nonlocal protected_skipped
        key = str(fpath.resolve()) if fpath.exists() or fpath.is_symlink() else str(fpath)
        if key in already_seen:
            return
        cat = _ensure_category(categories, category)
        cat["scanned"] += 1
        if _is_protected(fpath, ops_dir, config):
            protected_skipped += 1
            cat["skipped"] += 1
            return
        try:
            st = fpath.stat()
        except OSError:
            return
        age = now_ts - st.st_mtime
        if age > ttl_seconds:
            already_seen.add(key)
            candidates.append(
                {
                    "path": fpath,
                    "category": category,
                    "size_bytes": int(st.st_size),
                    "age_seconds": round(age, 1),
                    "reason": f"{label} (age={age:.0f}s > ttl={ttl_seconds:.0f}s)",
                }
            )

    # 1. Expired *.stale.* / *.stale anywhere under .ops/
    _ensure_category(categories, "stale_artifacts")
    for fpath in _iter_files(ops_dir):
        if _is_stale_name(fpath.name):
            add_candidate(
                fpath,
                "stale_artifacts",
                config.stale_binaries_ttl_seconds,
                "stale_artifact",
            )

    # 2. Stale exorcism/*.json
    _ensure_category(categories, "exorcism")
    exorcism_dir = ops_dir / "exorcism"
    if exorcism_dir.is_dir():
        prune_roots.append(exorcism_dir)
        for fpath in _iter_files(exorcism_dir):
            if fpath.suffix.lower() == ".json":
                add_candidate(
                    fpath,
                    "exorcism",
                    config.exorcism_ttl_seconds,
                    "stale_exorcism_report",
                )

    # 3. Dead bus_inbox/ cursors (*cursor*, *.offset*)
    _ensure_category(categories, "bus_cursors")
    bus_inbox_dir = ops_dir / "bus_inbox"
    if bus_inbox_dir.is_dir():
        prune_roots.append(bus_inbox_dir)
        for fpath in _iter_files(bus_inbox_dir):
            if _is_cursor_name(fpath.name):
                add_candidate(
                    fpath,
                    "bus_cursors",
                    config.cursor_ttl_seconds,
                    "dead_bus_cursor",
                )

    # 4. Old wheel caches (*.whl, wheel_cache/, wheels/, cache/wheels/, .cache/wheels/)
    _ensure_category(categories, "wheel_caches")
    for rel_dir in _WHEEL_CACHE_REL_DIRS:
        wdir = ops_dir / rel_dir
        if wdir.is_dir():
            prune_roots.append(wdir)
            for fpath in _iter_files(wdir):
                add_candidate(
                    fpath,
                    "wheel_caches",
                    config.wheel_cache_ttl_seconds,
                    "expired_wheel_cache",
                )
    for fpath in _iter_files(ops_dir):
        if fpath.suffix.lower() == ".whl":
            add_candidate(
                fpath,
                "wheel_caches",
                config.wheel_cache_ttl_seconds,
                "expired_wheel",
            )

    return candidates, categories, protected_skipped, prune_roots


def run_ops_auto_compact(
    ops_dir: Path | str,
    *,
    config: OpsAutoCompactConfig | None = None,
    receipt_path: Path | str | None = None,
) -> OpsAutoCompactReceipt:
    """Run autonomous ``.ops/`` compaction delegating to :func:`run_ops_bloat_gc`.

    Enforces active-shift immunity (0% deletion) across both the delegated
    ``run_ops_bloat_gc`` call and the extended compaction categories, and
    returns a deterministic SHA-384 receipt.
    """
    cfg = config if config is not None else OpsAutoCompactConfig()
    resolved_ops = Path(ops_dir)
    now_ts = time.time() if cfg.now is None else float(cfg.now)

    merged_protected_names = tuple(dict.fromkeys((*ACTIVE_SHIFT_PROTECTED_NAMES, *cfg.protected_names)))
    merged_protected_globs = tuple(dict.fromkeys((*ACTIVE_SHIFT_PROTECTED_GLOBS, *cfg.protected_globs)))

    bloat_cfg = BloatGcConfig(
        podcasts_ttl_seconds=cfg.podcasts_ttl_seconds,
        tool_spools_ttl_seconds=cfg.tool_spools_ttl_seconds,
        stale_binaries_ttl_seconds=cfg.stale_binaries_ttl_seconds,
        cache_ttl_seconds=cfg.cache_ttl_seconds,
        dry_run=cfg.dry_run,
        protected_names=merged_protected_names,
        protected_globs=merged_protected_globs,
        repo_root=cfg.repo_root,
        now=now_ts,
    )
    bloat_receipt = run_ops_bloat_gc(resolved_ops, config=bloat_cfg)
    bloat_dict = bloat_receipt.to_dict()

    already_seen: set[str] = set()
    for entry in (*bloat_receipt.deleted, *bloat_receipt.candidates):
        raw_path = entry.get("path")
        if raw_path:
            p = Path(str(raw_path))
            already_seen.add(str(p.resolve()) if p.exists() or p.is_symlink() else str(p))

    extra_candidates, extra_categories, protected_skipped, prune_roots = (
        _collect_auto_compact_candidates(resolved_ops, cfg, now_ts, already_seen)
    )

    merged_categories: dict[str, dict[str, int]] = {
        k: dict(v) for k, v in bloat_receipt.categories.items()
    }
    for cat_name, cat_stats in extra_categories.items():
        target = _ensure_category(merged_categories, cat_name)
        for field_name, val in cat_stats.items():
            target[field_name] = target.get(field_name, 0) + val

    receipt = OpsAutoCompactReceipt(
        ok=bloat_receipt.ok,
        dry_run=cfg.dry_run,
        ops_dir=str(resolved_ops),
        timestamp=_utc_timestamp(),
        scanned_count=bloat_receipt.scanned_count + sum(c["scanned"] for c in extra_categories.values()),
        reclaimed_count=bloat_receipt.reclaimed_count,
        bytes_reclaimed=bloat_receipt.bytes_reclaimed,
        skipped_count=bloat_receipt.skipped_count + protected_skipped,
        categories=merged_categories,
        deleted=list(bloat_receipt.deleted),
        candidates=list(bloat_receipt.candidates),
        skipped=list(bloat_receipt.skipped),
        protected_skipped_count=protected_skipped,
        bloat_gc_receipt=bloat_dict,
        receipt_path=str(receipt_path) if receipt_path is not None else None,
    )

    for item in extra_candidates:
        fpath: Path = item["path"]
        cat_name: str = item["category"]
        size_bytes: int = item["size_bytes"]
        entry = {
            "path": str(fpath),
            "category": cat_name,
            "size_bytes": size_bytes,
            "age_seconds": item["age_seconds"],
            "reason": item["reason"],
        }
        cat = _ensure_category(receipt.categories, cat_name)
        if cfg.dry_run:
            receipt.candidates.append(entry)
            receipt.reclaimed_count += 1
            receipt.bytes_reclaimed += size_bytes
            cat["reclaimed"] += 1
            cat["bytes_reclaimed"] += size_bytes
            continue

        try:
            fpath.unlink()
        except (PermissionError, OSError) as exc:
            receipt.skipped.append(
                {
                    "path": str(fpath),
                    "category": cat_name,
                    "reason": "locked_or_in_use",
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            receipt.skipped_count += 1
            cat["skipped"] += 1
        else:
            receipt.deleted.append(entry)
            receipt.reclaimed_count += 1
            receipt.bytes_reclaimed += size_bytes
            cat["reclaimed"] += 1
            cat["bytes_reclaimed"] += size_bytes

    if not cfg.dry_run:
        for root in prune_roots:
            _prune_empty_dirs(root, resolved_ops)

    receipt.sha384 = receipt.compute_sha384()
    if receipt_path is not None:
        atomic_write_json(receipt_path, receipt.to_dict())

    return receipt
