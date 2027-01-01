"""Automated operational disk & stale-artifact TTL garbage collector.

Pure stdlib implementation (plus ``fractalpus.fs_atomic.atomic_write_json``)
that safely reclaims expired operational bloat under an ``.ops`` directory:

1. ``podcasts``        — files under ``<ops_dir>/podcasts/`` older than TTL
2. ``tool_spools``     — files under ``<ops_dir>/tool_spools/`` older than TTL
3. ``stale_binaries``  — orphaned ``*.stale.*`` / ``*.stale`` files under
                         ``<ops_dir>/native/`` (and optional ``<repo_root>/native/``)
4. ``duplicate_cache`` — expired files in ``<ops_dir>/cache`` / ``<ops_dir>/.cache``
                         and exact duplicates in ``.cache`` matching ``cache``
"""

from __future__ import annotations

import argparse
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

SECONDS_PER_DAY = 86_400

DEFAULT_PROTECTED_NAMES: frozenset[str] = frozenset(
    {
        "MISSION.json",
        "CURRENT.md",
        "fractalpus.json",
    }
)

DEFAULT_PROTECTED_GLOBS: tuple[str, ...] = (
    "*.lock",
    "*.pid",
    "shifts/*",
    "shifts/**",
)


@dataclass
class BloatGcConfig:
    """Configuration for :func:`run_ops_bloat_gc`."""

    podcasts_ttl_seconds: float = 7 * SECONDS_PER_DAY
    tool_spools_ttl_seconds: float = 3 * SECONDS_PER_DAY
    stale_binaries_ttl_seconds: float = 1 * SECONDS_PER_DAY
    cache_ttl_seconds: float = 7 * SECONDS_PER_DAY
    dry_run: bool = True
    protected_names: tuple[str, ...] = ()
    protected_globs: tuple[str, ...] = ()
    repo_root: Path | None = None
    now: float | None = None


@dataclass
class BloatGcReceipt:
    """Structured receipt emitted by :func:`run_ops_bloat_gc`."""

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
    receipt_path: str | None = None
    bom_and_jsonl_compaction: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "ops_dir": self.ops_dir,
            "timestamp": self.timestamp,
            "scanned_count": self.scanned_count,
            "reclaimed_count": self.reclaimed_count,
            "bytes_reclaimed": self.bytes_reclaimed,
            "skipped_count": self.skipped_count,
            "categories": self.categories,
            "deleted": self.deleted,
            "candidates": self.candidates,
            "skipped": self.skipped,
            "receipt_path": self.receipt_path,
        }
        if self.bom_and_jsonl_compaction is not None:
            payload["bom_and_jsonl_compaction"] = self.bom_and_jsonl_compaction
        return payload


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rel_posix(path: Path, base: Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.name


def _is_protected(path: Path, ops_dir: Path, config: BloatGcConfig) -> bool:
    name = path.name
    protected_names = DEFAULT_PROTECTED_NAMES.union(config.protected_names)
    if name in protected_names:
        return True
    rel = _rel_posix(path, ops_dir)
    if rel.startswith("shifts/"):
        return True
    for pattern in (*DEFAULT_PROTECTED_GLOBS, *config.protected_globs):
        if fnmatch.fnmatch(name, pattern) or fnmatch.fnmatch(rel, pattern):
            return True
    return False


def _is_stale_binary_name(name: str) -> bool:
    return name.endswith(".stale") or ".stale." in name


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
        if rel == "shifts" or rel.startswith("shifts/"):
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


def _collect_candidates(
    ops_dir: Path,
    config: BloatGcConfig,
    now_ts: float,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, int]], list[Path]]:
    candidates: list[dict[str, Any]] = []
    categories: dict[str, dict[str, int]] = {}
    prune_roots: list[Path] = []

    def scan_ttl_dir(directory: Path, category: str, ttl_seconds: float) -> None:
        cat = _ensure_category(categories, category)
        if not directory.is_dir():
            return
        prune_roots.append(directory)
        for fpath in _iter_files(directory):
            cat["scanned"] += 1
            if _is_protected(fpath, ops_dir, config):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            age = now_ts - st.st_mtime
            if age > ttl_seconds:
                candidates.append(
                    {
                        "path": fpath,
                        "category": category,
                        "size_bytes": int(st.st_size),
                        "age_seconds": round(age, 1),
                        "reason": f"expired (age={age:.0f}s > ttl={ttl_seconds:.0f}s)",
                    }
                )

    scan_ttl_dir(ops_dir / "podcasts", "podcasts", config.podcasts_ttl_seconds)
    scan_ttl_dir(ops_dir / "tool_spools", "tool_spools", config.tool_spools_ttl_seconds)

    # stale_binaries: <ops_dir>/native/ and optional <repo_root>/native/
    stale_cat = _ensure_category(categories, "stale_binaries")
    native_dirs: list[Path] = [ops_dir / "native"]
    if config.repo_root is not None:
        repo_native = Path(config.repo_root) / "native"
        if repo_native != native_dirs[0]:
            native_dirs.append(repo_native)
    for ndir in native_dirs:
        if not ndir.is_dir():
            continue
        prune_roots.append(ndir)
        for fpath in _iter_files(ndir):
            if not _is_stale_binary_name(fpath.name):
                continue
            stale_cat["scanned"] += 1
            if _is_protected(fpath, ops_dir, config):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            age = now_ts - st.st_mtime
            if age > config.stale_binaries_ttl_seconds:
                candidates.append(
                    {
                        "path": fpath,
                        "category": "stale_binaries",
                        "size_bytes": int(st.st_size),
                        "age_seconds": round(age, 1),
                        "reason": (
                            f"stale_binary (age={age:.0f}s > "
                            f"ttl={config.stale_binaries_ttl_seconds:.0f}s)"
                        ),
                    }
                )

    # duplicate_cache: <ops_dir>/cache and <ops_dir>/.cache
    cache_cat = _ensure_category(categories, "duplicate_cache")
    primary_cache = ops_dir / "cache"
    secondary_cache = ops_dir / ".cache"
    both_exist = primary_cache.is_dir() and secondary_cache.is_dir()

    for cdir in (primary_cache, secondary_cache):
        if not cdir.is_dir():
            continue
        prune_roots.append(cdir)
        is_secondary = both_exist and cdir == secondary_cache
        for fpath in _iter_files(cdir):
            cache_cat["scanned"] += 1
            if _is_protected(fpath, ops_dir, config):
                continue
            try:
                st = fpath.stat()
            except OSError:
                continue
            age = now_ts - st.st_mtime
            reason: str | None = None
            if is_secondary:
                rel = _rel_posix(fpath, secondary_cache)
                peer = primary_cache / rel
                if peer.is_file():
                    try:
                        peer_st = peer.stat()
                        if peer_st.st_size == st.st_size and _sha256_file(fpath) == _sha256_file(peer):
                            reason = "duplicate_cache_entry"
                    except OSError:
                        pass
            if reason is None and age > config.cache_ttl_seconds:
                reason = f"expired (age={age:.0f}s > ttl={config.cache_ttl_seconds:.0f}s)"
            if reason is not None:
                candidates.append(
                    {
                        "path": fpath,
                        "category": "duplicate_cache",
                        "size_bytes": int(st.st_size),
                        "age_seconds": round(age, 1),
                        "reason": reason,
                    }
                )

    return candidates, categories, prune_roots


def run_ops_bloat_gc(
    ops_dir: Path | str,
    *,
    config: BloatGcConfig | None = None,
    dry_run: bool | None = None,
    receipt_path: Path | str | None = None,
) -> BloatGcReceipt:
    """Scan ``ops_dir`` and reclaim expired operational bloat artifacts.

    Defaults to ``dry_run=True`` so callers must opt into deletion explicitly.
    """
    cfg = config if config is not None else BloatGcConfig()
    effective_dry_run = cfg.dry_run if dry_run is None else bool(dry_run)
    resolved_ops = Path(ops_dir)
    now_ts = time.time() if cfg.now is None else float(cfg.now)

    candidates, categories, prune_roots = _collect_candidates(resolved_ops, cfg, now_ts)
    scanned_count = sum(c["scanned"] for c in categories.values())

    receipt = BloatGcReceipt(
        ok=True,
        dry_run=effective_dry_run,
        ops_dir=str(resolved_ops),
        timestamp=_utc_timestamp(),
        scanned_count=scanned_count,
        categories=categories,
        receipt_path=str(receipt_path) if receipt_path is not None else None,
    )

    for item in candidates:
        fpath: Path = item["path"]
        cat_name: str = item["category"]
        size_bytes: int = item["size_bytes"]
        reason: str = item["reason"]
        entry = {
            "path": str(fpath),
            "category": cat_name,
            "size_bytes": size_bytes,
            "age_seconds": item["age_seconds"],
            "reason": reason,
        }
        cat = _ensure_category(receipt.categories, cat_name)
        if effective_dry_run:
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

    if not effective_dry_run:
        for root in prune_roots:
            _prune_empty_dirs(root, resolved_ops)

    from fractalpus.vitals.bom_and_jsonl_compactor import run_bom_and_jsonl_compaction

    repo_root = cfg.repo_root if cfg.repo_root is not None else resolved_ops.parent
    receipt.bom_and_jsonl_compaction = run_bom_and_jsonl_compaction(
        repo_root,
        dry_run=effective_dry_run,
    )

    if receipt_path is not None:
        atomic_write_json(receipt_path, receipt.to_dict())

    return receipt


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ops_bloat_gc",
        description="TTL garbage collector for operational bloat under .ops.",
    )
    parser.add_argument("--ops-dir", default=".ops", help="Target .ops directory.")
    parser.add_argument("--repo-root", default=None, help="Optional repository root.")
    parser.add_argument(
        "--apply",
        "--no-dry-run",
        dest="apply",
        action="store_true",
        help="Actually delete expired artifacts (default is dry-run).",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=True,
        help="Preview reclaimable artifacts without deleting (default).",
    )
    parser.add_argument("--podcasts-ttl-days", type=float, default=7.0)
    parser.add_argument("--spools-ttl-days", type=float, default=3.0)
    parser.add_argument("--stale-ttl-days", type=float, default=1.0)
    parser.add_argument("--cache-ttl-days", type=float, default=7.0)
    parser.add_argument("--receipt-path", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    cfg = BloatGcConfig(
        podcasts_ttl_seconds=args.podcasts_ttl_days * SECONDS_PER_DAY,
        tool_spools_ttl_seconds=args.spools_ttl_days * SECONDS_PER_DAY,
        stale_binaries_ttl_seconds=args.stale_ttl_days * SECONDS_PER_DAY,
        cache_ttl_seconds=args.cache_ttl_days * SECONDS_PER_DAY,
        dry_run=not args.apply,
        repo_root=Path(args.repo_root) if args.repo_root else None,
    )
    receipt = run_ops_bloat_gc(
        args.ops_dir,
        config=cfg,
        receipt_path=args.receipt_path,
    )
    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
    else:
        mode = "DRY-RUN" if receipt.dry_run else "APPLY"
        print(
            f"ops-gc [{mode}] scanned={receipt.scanned_count} "
            f"reclaimed={receipt.reclaimed_count} bytes={receipt.bytes_reclaimed} "
            f"skipped={receipt.skipped_count}"
        )
    return 0 if receipt.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
