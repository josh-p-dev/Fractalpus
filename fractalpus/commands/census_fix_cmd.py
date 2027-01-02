"""Cellular CLI command: ``fractalpus census-fix``."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.vitals.bom_and_jsonl_compactor import (
    UTF8_BOM,
    _atomic_write_bytes,
    _validate_json_payload,
    strip_utf8_boms,
)
from fractalpus.vitals.live_reality_census import _check_wheel_subpackage_parity


def _collect_already_scanned_paths(repo_root: Path, *, include_top_level: bool) -> set[Path]:
    """Return resolved paths that ``strip_utf8_boms`` scans for ``repo_root``."""
    seen: set[Path] = set()
    ops_dir = repo_root / ".ops"
    if ops_dir.is_dir():
        for dirpath, _dirnames, filenames in os.walk(ops_dir):
            dpath = Path(dirpath)
            for fname in filenames:
                if fname.lower().endswith((".json", ".jsonl")):
                    seen.add((dpath / fname).resolve())
    if include_top_level:
        for top_name in ("plugin.json", "fractalpus.config.json"):
            candidate = repo_root / top_name
            if candidate.is_file():
                seen.add(candidate.resolve())
    return seen


def _scan_extra_targets(
    targets: list[Path],
    *,
    already_scanned: set[Path],
    dry_run: bool,
) -> dict[str, Any]:
    """Validate and atomically strip UTF-8 BOMs from extra ``--target`` files/dirs."""
    files_scanned = 0
    bom_found = 0
    stripped = 0
    skipped = 0
    errors: list[dict[str, str]] = []
    stripped_files: list[str] = []

    candidate_files: list[Path] = []
    for raw_target in targets:
        target = raw_target.resolve()
        if not target.exists():
            errors.append({"path": str(raw_target), "error": "target path not found"})
            skipped += 1
            continue
        if target.is_file():
            candidate_files.append(target)
        elif target.is_dir():
            for dirpath, _dirnames, filenames in os.walk(target):
                dpath = Path(dirpath)
                for fname in filenames:
                    if fname.lower().endswith((".json", ".jsonl")):
                        candidate_files.append((dpath / fname).resolve())

    candidate_files.sort()
    for fpath in candidate_files:
        if fpath in already_scanned:
            continue
        already_scanned.add(fpath)
        files_scanned += 1
        try:
            raw = fpath.read_bytes()
        except OSError as exc:
            errors.append({"path": str(fpath), "error": str(exc)})
            skipped += 1
            continue
        if not raw.startswith(UTF8_BOM):
            continue
        bom_found += 1
        without_bom = raw[len(UTF8_BOM) :]
        try:
            text = without_bom.decode("utf-8")
            _validate_json_payload(fpath, text)
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            skipped += 1
            errors.append({"path": str(fpath), "error": str(exc)})
            continue
        if not dry_run:
            try:
                _atomic_write_bytes(fpath, without_bom)
            except OSError as exc:
                skipped += 1
                errors.append({"path": str(fpath), "error": str(exc)})
                continue
        stripped += 1
        stripped_files.append(str(fpath))

    return {
        "files_scanned": files_scanned,
        "bom_found": bom_found,
        "stripped": stripped,
        "skipped": skipped,
        "errors": errors,
        "stripped_files": stripped_files,
    }


def run_census_fix(
    repo_root: Path,
    *,
    dry_run: bool = False,
    include_top_level: bool = True,
    targets: list[Path] | None = None,
) -> dict[str, Any]:
    """Run BOM auto-stripping and read-only wheel subpackage parity audit."""
    root = repo_root.resolve()
    bom_result = strip_utf8_boms(
        root,
        dry_run=dry_run,
        include_top_level=include_top_level,
    )
    already_scanned = _collect_already_scanned_paths(
        root, include_top_level=include_top_level
    )

    if targets:
        extra = _scan_extra_targets(
            targets,
            already_scanned=already_scanned,
            dry_run=dry_run,
        )
        bom_result["files_scanned"] += extra["files_scanned"]
        bom_result["bom_found"] += extra["bom_found"]
        bom_result["stripped"] += extra["stripped"]
        bom_result["skipped"] += extra["skipped"]
        bom_result["errors"].extend(extra["errors"])
        bom_result["stripped_files"].extend(extra["stripped_files"])

    bom_result["ok"] = len(bom_result["errors"]) == 0

    parity_check = _check_wheel_subpackage_parity(root)
    evidence = parity_check.get("evidence", {})
    parity_status = str(parity_check.get("status", "unobserved"))
    parity_summary = str(parity_check.get("detail", ""))
    parity_report: dict[str, Any] = {
        "status": parity_status,
        "summary": parity_summary,
        "py_dirs_count": evidence.get("py_dirs_count", 0),
        "discovered_count": evidence.get("discovered_count", 0),
        "missing_init": list(evidence.get("missing_init", [])),
        "not_discovered": list(evidence.get("not_discovered", [])),
        "read_only": True,
    }

    parity_ok = parity_status != "fail"
    overall_ok = bom_result["ok"] and parity_ok

    return {
        "ok": overall_ok,
        "dry_run": bool(dry_run),
        "repo_root": str(root),
        "bom": bom_result,
        "subpackage_parity": parity_report,
    }


def format_census_fix_report(report: dict[str, Any]) -> str:
    """Render a plain-English summary of ``run_census_fix`` output."""
    bom = report["bom"]
    parity = report["subpackage_parity"]
    mode = "DRY-RUN" if report["dry_run"] else "APPLY"
    overall = "PASS" if report["ok"] else "FAIL"
    action_label = "would_strip" if report["dry_run"] else "stripped"

    lines = [
        f"Census Fix [{mode}]  overall={overall}",
        f"  repo_root: {report['repo_root']}",
        (
            f"  BOM scan: scanned={bom['files_scanned']} "
            f"bom_found={bom['bom_found']} "
            f"{action_label}={bom['stripped']} "
            f"skipped={bom['skipped']} "
            f"errors={len(bom['errors'])}"
        ),
    ]
    if bom["stripped_files"]:
        verb = "Would strip" if report["dry_run"] else "Stripped"
        for fpath in bom["stripped_files"]:
            lines.append(f"    - {verb}: {fpath}")
    if bom["errors"]:
        for err in bom["errors"]:
            lines.append(f"    ! Error: {err['path']}: {err['error']}")

    lines.append(
        f"  Subpackage parity (read-only): status={parity['status'].upper()} "
        f"py_dirs={parity['py_dirs_count']} discovered={parity['discovered_count']} "
        f"— {parity['summary']}"
    )
    if parity["missing_init"]:
        lines.append(
            f"    - missing __init__.py: {', '.join(parity['missing_init'])}"
        )
    if parity["not_discovered"]:
        lines.append(
            f"    - not discovered: {', '.join(parity['not_discovered'])}"
        )
    return "\n".join(lines)


def cmd_census_fix(args: argparse.Namespace) -> int:
    """Execute the ``fractalpus census-fix`` CLI command."""
    repo_root = Path(getattr(args, "repo_root", Path.cwd()))
    dry_run = bool(getattr(args, "dry_run", False))
    no_top_level = bool(getattr(args, "no_top_level", False))
    raw_targets = getattr(args, "target", None)
    targets = [Path(t) for t in raw_targets] if raw_targets else None
    no_fail = bool(getattr(args, "no_fail", False))

    report = run_census_fix(
        repo_root,
        dry_run=dry_run,
        include_top_level=not no_top_level,
        targets=targets,
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_census_fix_report(report))

    if no_fail:
        return 0
    return 0 if report["ok"] else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``census-fix`` subcommand."""
    p_fix = subparsers.add_parser(
        "census-fix",
        help="Auto-strip UTF-8 BOMs from JSON/JSONL files and run read-only wheel subpackage parity audit.",
    )
    p_fix.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Path to the repository root (default: current working directory).",
    )
    p_fix.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Report what would be stripped without modifying any files.",
    )
    p_fix.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Emit machine-readable JSON report.",
    )
    p_fix.add_argument(
        "--no-top-level",
        action="store_true",
        default=False,
        help="Skip top-level plugin.json and fractalpus.config.json during BOM scan.",
    )
    p_fix.add_argument(
        "--target",
        action="append",
        type=Path,
        default=None,
        help="Extra JSON/JSONL file or directory to scan/strip in addition to --repo-root/.ops.",
    )
    p_fix.add_argument(
        "--no-fail",
        action="store_true",
        default=False,
        help="Exit 0 even when parity issues or unstrippable BOM errors remain.",
    )
    p_fix.set_defaults(func=cmd_census_fix)
    return p_fix


COMMAND_SPEC = CommandSpec(
    name="census-fix",
    help="Auto-strip UTF-8 BOMs from JSON/JSONL files and run read-only wheel subpackage parity audit.",
    register_parser=register_parser,
    handler=cmd_census_fix,
    group="vitals",
)
