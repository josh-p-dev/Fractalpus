#!/usr/bin/env python3
"""Safe, reversible Bucket-B SmartScript shelfware exorcism tool.

Defaults to ``--dry-run`` (read-only report, zero files moved).
Requires explicit ``--apply`` (with ``--archive-dormant``) to move verified
zero-caller dormant SmartScripts into ``.ops/exorcism_archive/smartscripts/``
alongside a deterministic ``SHA256SUMS.json`` manifest.

Supports ``--restore`` to verify checksums and move archived files back to
their original repository paths (fail-closed on any checksum mismatch).

Pure Python 3.10+ stdlib. Zero hardcoded host paths. Zero Bucket-A loss.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Ensure direct CLI execution (`python -B scripts/exorcise_smartscript_shelfware.py`)
# imports from this repository checkout instead of failing or hitting site-packages.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if not sys.path or sys.path[0] != _REPO_ROOT:
    sys.path[:] = [_REPO_ROOT, *(p for p in sys.path if p != _REPO_ROOT)]

from fractalpus.vitals.shelfware_and_wiring_gate import (
    ASSET_KIND_REFLEX_DRAFT,
    ASSET_KIND_SMARTSCRIPT,
    CLASSIFICATION_DORMANT_SHELFWARE,
    CLASSIFICATION_LIVE_WIRED,
    classify_inventory,
)

MANIFEST_SCHEMA_VERSION: str = "mm3.exorcism_archive_manifest.v1"
DEFAULT_ARCHIVE_REL: str = ".ops/exorcism_archive/smartscripts"
MANIFEST_FILENAME: str = "SHA256SUMS.json"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_archive_dir(repo_root: Path, archive_dir: str | Path | None) -> Path:
    if archive_dir is None:
        return repo_root / DEFAULT_ARCHIVE_REL
    cand = Path(archive_dir)
    return cand if cand.is_absolute() else (repo_root / cand)


def _classify_smartscript_candidates(
    repo_root: Path,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Partition discovered SmartScripts/reflex drafts into wired, graduation, and archive buckets."""
    report = classify_inventory(repo_root)
    dormant_candidates: list[dict[str, Any]] = []
    graduation_candidates: list[dict[str, Any]] = []
    wired_active: list[dict[str, Any]] = []
    for item in report.assets:
        if item.asset_kind not in {ASSET_KIND_SMARTSCRIPT, ASSET_KIND_REFLEX_DRAFT}:
            continue
        if item.is_internal_plumbing:
            continue
        if item.classification == CLASSIFICATION_LIVE_WIRED:
            wired_active.append(
                {
                    "asset_id": item.asset_id,
                    "asset_kind": item.asset_kind,
                    "rel_path": item.rel_path,
                    "production_caller_count": len(item.production_callers),
                    "live_receipt_count": len(item.live_receipts),
                }
            )
            continue
        if item.classification != CLASSIFICATION_DORMANT_SHELFWARE:
            continue
        src = repo_root / item.rel_path
        if not src.is_file():
            continue
        row = {
            "asset_id": item.asset_id,
            "asset_kind": item.asset_kind,
            "rel_path": item.rel_path,
            "sha256": _sha256_file(src),
            "size_bytes": src.stat().st_size,
            "theater_references": list(item.theater_references),
        }
        if item.asset_kind == ASSET_KIND_REFLEX_DRAFT:
            graduation_candidates.append(row)
        else:
            dormant_candidates.append(row)
    dormant_candidates.sort(key=lambda row: row["rel_path"])
    graduation_candidates.sort(key=lambda row: row["rel_path"])
    wired_active.sort(key=lambda row: row["rel_path"])
    return dormant_candidates, graduation_candidates, wired_active, dict(report.summary)


def _select_dormant_candidates(repo_root: Path) -> list[dict[str, Any]]:
    dormant_candidates, _graduation, _wired, _summary = _classify_smartscript_candidates(repo_root)
    return dormant_candidates


def run_exorcism(
    repo_root: Path | str,
    *,
    apply: bool = False,
    archive_dormant: bool = True,
    archive_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Audit or archive verified zero-caller dormant Bucket-B SmartScripts."""
    root = Path(repo_root).resolve()
    target_archive = _resolve_archive_dir(root, archive_dir)
    if archive_dormant:
        candidates, graduation_candidates, wired_active, inventory_summary = (
            _classify_smartscript_candidates(root)
        )
    else:
        candidates, graduation_candidates, wired_active, inventory_summary = [], [], [], {}

    if not apply:
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "mode": "dry_run",
            "applied": False,
            "repo_root": str(root),
            "archive_dir": str(target_archive),
            "candidate_count": len(candidates),
            "candidates": candidates,
            "wired_active_count": len(wired_active),
            "wired_active": wired_active,
            "graduation_candidate_count": len(graduation_candidates),
            "graduation_candidates": graduation_candidates,
            "inventory_summary": inventory_summary,
            "moved": [],
            "manifest_path": None,
            "created_at": _utc_now_iso(),
        }

    target_archive.mkdir(parents=True, exist_ok=True)
    moved_entries: list[dict[str, Any]] = []

    for row in candidates:
        rel_path = row["rel_path"]
        src = root / rel_path
        dest = target_archive / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dest))
        moved_entries.append(
            {
                "asset_id": row["asset_id"],
                "asset_kind": row["asset_kind"],
                "rel_path": rel_path,
                "archive_rel_path": rel_path,
                "sha256": row["sha256"],
                "size_bytes": row["size_bytes"],
            }
        )

    moved_entries.sort(key=lambda entry: entry["rel_path"])
    manifest_path = target_archive / MANIFEST_FILENAME
    manifest = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "repo_root": str(root),
        "created_at": _utc_now_iso(),
        "entry_count": len(moved_entries),
        "entries": moved_entries,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "mode": "apply",
        "applied": True,
        "repo_root": str(root),
        "archive_dir": str(target_archive),
        "candidate_count": len(candidates),
        "moved_count": len(moved_entries),
        "moved": moved_entries,
        "manifest_path": str(manifest_path),
        "created_at": _utc_now_iso(),
    }


def restore_from_archive(
    repo_root: Path | str,
    *,
    archive_dir: Path | str | None = None,
    only_rel_path: str | None = None,
) -> dict[str, Any]:
    """Verify ``SHA256SUMS.json`` and restore archived SmartScripts fail-closed."""
    root = Path(repo_root).resolve()
    target_archive = _resolve_archive_dir(root, archive_dir)
    manifest_path = target_archive / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "mode": "restore",
            "ok": False,
            "error": f"manifest_not_found: {manifest_path}",
            "restored": [],
            "errors": [f"manifest_not_found: {manifest_path}"],
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "mode": "restore",
            "ok": False,
            "error": f"manifest_invalid: {exc}",
            "restored": [],
            "errors": [f"manifest_invalid: {exc}"],
        }

    entries = manifest.get("entries")
    if not isinstance(entries, list):
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "mode": "restore",
            "ok": False,
            "error": "manifest_invalid_entries",
            "restored": [],
            "errors": ["manifest_invalid_entries"],
        }

    norm_filter = only_rel_path.replace("\\", "/") if only_rel_path else None
    selected = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and (norm_filter is None or str(entry.get("rel_path", "")).replace("\\", "/") == norm_filter)
    ]

    # Fail-closed verification pass BEFORE moving anything back.
    errors: list[str] = []
    for entry in selected:
        arch_rel = str(entry.get("archive_rel_path") or entry.get("rel_path") or "")
        expected_hash = str(entry.get("sha256") or "")
        arch_file = target_archive / arch_rel
        if not arch_file.is_file():
            errors.append(f"missing_archived_file: {arch_rel}")
            continue
        actual_hash = _sha256_file(arch_file)
        if actual_hash != expected_hash:
            errors.append(f"sha256_mismatch: {arch_rel} expected={expected_hash} actual={actual_hash}")

    if errors:
        return {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "mode": "restore",
            "ok": False,
            "error": "verification_failed",
            "restored": [],
            "errors": errors,
        }

    restored: list[str] = []
    for entry in selected:
        rel_path = str(entry["rel_path"])
        arch_rel = str(entry.get("archive_rel_path") or rel_path)
        arch_file = target_archive / arch_rel
        dest = root / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(arch_file), str(dest))
        restored.append(rel_path)

    return {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "mode": "restore",
        "ok": True,
        "restored_count": len(restored),
        "restored": sorted(restored),
        "errors": [],
        "created_at": _utc_now_iso(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Safe reversible Bucket-B SmartScript shelfware exorcism tool"
    )
    parser.add_argument("--repo-root", default=".", help="Repository root path")
    parser.add_argument("--archive-dir", default=None, help="Archive directory (default: .ops/exorcism_archive/smartscripts)")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Report dormant candidates without moving files (default)")
    parser.add_argument("--apply", action="store_true", default=False, help="Move verified dormant Bucket-B SmartScripts to archive")
    parser.add_argument("--archive-dormant", action="store_true", default=True, help="Include dormant SmartScripts in archive run")
    parser.add_argument("--restore", action="store_true", default=False, help="Verify SHA256SUMS.json and restore archived files")
    parser.add_argument("--restore-file", default=None, help="Restore a single relative path from archive")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.restore:
        result = restore_from_archive(
            args.repo_root,
            archive_dir=args.archive_dir,
            only_rel_path=args.restore_file,
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result.get("ok") else 1

    result = run_exorcism(
        args.repo_root,
        apply=bool(args.apply),
        archive_dormant=bool(args.archive_dormant),
        archive_dir=args.archive_dir,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
