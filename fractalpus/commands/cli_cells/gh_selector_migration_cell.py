"""Self-registering CLI cell for ``fractalpus selector-migrations``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.selector_migration.migrator import apply_migration
from fractalpus.ghost_hands.selector_migration.registry import (
    DEFAULT_STORE_DIR,
    SelectorMigrationError,
    list_migrations,
    verify_store,
)
from fractalpus.ghost_hands.selector_migration.rollback import (
    rollback_migration,
    verify_backup_snapshot,
)


def _emit(payload: Any, *, as_json: bool, text_lines: list[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    else:
        for line in text_lines:
            print(line)


def cmd_selector_migrations(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "selector_migrations_command", ""))
    store_dir = Path(str(getattr(args, "store_dir", str(DEFAULT_STORE_DIR))))
    scripts_dir_raw = getattr(args, "scripts_dir", None)
    scripts_dir = Path(str(scripts_dir_raw)) if scripts_dir_raw is not None else None

    try:
        if subcmd == "list":
            app_id = getattr(args, "app_id", None)
            status = getattr(args, "status", None)
            app_version = getattr(args, "app_version", None)
            records = list_migrations(
                store_dir=store_dir,
                app_id=app_id,
                status=status,
                app_version_or_hash=app_version,
            )
            payload = {
                "ok": True,
                "store_dir": str(store_dir),
                "count": len(records),
                "migrations": [r.to_dict() for r in records],
            }
            lines = (
                [
                    f"{r.migration_id}  status={r.status}  app={r.app_id}@{r.app_version_or_hash}  "
                    f"'{r.old_selector}' -> '{r.new_selector}'  conf={r.confidence:.2f}"
                    for r in records
                ]
                if records
                else ["No selector migrations recorded."]
            )
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "apply":
            if scripts_dir is None:
                raise ValueError("--scripts-dir is required for apply.")

            migration_id = getattr(args, "migration_id", None)
            if migration_id:
                result = apply_migration(
                    migration_id=migration_id,
                    scripts_dir=scripts_dir,
                    store_dir=store_dir,
                )
            else:
                result = apply_migration(
                    migration_id=None,
                    scripts_dir=scripts_dir,
                    store_dir=store_dir,
                    app_id=getattr(args, "app_id", None),
                    app_version_or_hash=getattr(args, "app_version", None),
                    old_selector=getattr(args, "old_selector", None),
                    new_selector=getattr(args, "new_selector", None),
                    confidence=getattr(args, "confidence", None),
                    verified_jev_receipt_id=getattr(args, "jev_receipt_id", None),
                    shadow_replay_passed=bool(getattr(args, "shadow_passed", False)),
                )

            payload = {
                "ok": bool(result.applied),
                "result": result.to_dict(),
            }
            lines = [
                (
                    f"{result.migration_id}: {'APPLIED' if result.applied else 'NOT_APPLIED'} "
                    f"status={result.status} replaced={result.replaced_count} files={len(result.affected_files)}"
                ),
            ]
            if result.backup_dir:
                lines.append(f"backup_dir={result.backup_dir}")
            if result.reason:
                lines.append(f"reason={result.reason}")
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if result.applied else 1

        if subcmd == "rollback":
            pos_id = getattr(args, "migration_id", None)
            opt_id = getattr(args, "migration_id_opt", None)
            migration_id = opt_id or pos_id
            if not migration_id:
                raise ValueError("migration_id is required (positional or --migration-id).")

            result = rollback_migration(
                migration_id,
                store_dir=store_dir,
                scripts_dir=scripts_dir,
            )
            payload = {
                "ok": True,
                "result": result.to_dict(),
            }
            lines = [
                (
                    f"{result.migration_id}: ROLLED_BACK status={result.status} "
                    f"restored={len(result.restored_files)} backup_dir={result.backup_dir}"
                ),
            ]
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0

        if subcmd == "verify":
            store_result = verify_store(store_dir=store_dir)
            records = list_migrations(store_dir=store_dir)
            snapshot_results = [
                verify_backup_snapshot(
                    rec.migration_id,
                    store_dir=store_dir,
                    scripts_dir=scripts_dir,
                )
                for rec in records
                if rec.status in ("applied", "rolled_back")
            ]
            all_snapshots_ok = all(bool(sr.get("ok")) for sr in snapshot_results)
            ok = bool(store_result.get("ok")) and all_snapshots_ok
            payload = {
                "ok": ok,
                "store": store_result,
                "snapshots": snapshot_results,
            }
            lines = [
                (
                    f"store: {'OK' if store_result.get('ok') else 'FAIL'} "
                    f"records={store_result.get('record_count', 0)} "
                    f"events={store_result.get('jsonl_event_count', 0)}"
                ),
            ]
            for err in store_result.get("errors", []):
                lines.append(f"  store_error: {err}")
            for sr in snapshot_results:
                mid = sr.get("migration_id", "unknown")
                status_label = "OK" if sr.get("ok") else "FAIL"
                lines.append(
                    f"snapshot {mid}: {status_label} "
                    f"status={sr.get('status', '')} files={sr.get('files_checked', 0)}"
                )
                for err in sr.get("errors", []):
                    lines.append(f"  snapshot_error: {err}")
            _emit(payload, as_json=as_json, text_lines=lines)
            return 0 if ok else 1

        return 2
    except (SelectorMigrationError, ValueError, OSError) as exc:
        err_payload = {
            "ok": False,
            "command": f"selector-migrations {subcmd}".strip(),
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True, ensure_ascii=False))
        else:
            sys.stderr.write(f"error (selector-migrations {subcmd}): {type(exc).__name__}: {exc}\n")
        return 1


def _add_common_flags(parser: argparse.ArgumentParser, *, require_scripts_dir: bool = False) -> None:
    parser.add_argument(
        "--store-dir",
        dest="store_dir",
        default=str(DEFAULT_STORE_DIR),
        help=f"Selector migration store directory (default: {DEFAULT_STORE_DIR}).",
    )
    parser.add_argument(
        "--scripts-dir",
        dest="scripts_dir",
        default=None,
        required=require_scripts_dir,
        help="SmartScripts directory containing JSON scripts.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register ``fractalpus selector-migrations`` subparser."""
    skip = set(skip_cmds or ())
    if "selector-migrations" in skip:
        return

    p_sm = subparsers.add_parser(
        "selector-migrations",
        help="List, apply, roll back, and verify Ghost Hands selector migrations.",
    )
    sm_sub = p_sm.add_subparsers(dest="selector_migrations_command", required=True)

    p_list = sm_sub.add_parser("list", help="List recorded selector migrations.")
    p_list.add_argument("--app-id", dest="app_id", default=None, help="Filter by app ID.")
    p_list.add_argument("--status", dest="status", default=None, help="Filter by migration status.")
    p_list.add_argument("--app-version", dest="app_version", default=None, help="Filter by app version or hash.")
    _add_common_flags(p_list)
    p_list.set_defaults(func=cmd_selector_migrations)

    p_apply = sm_sub.add_parser("apply", help="Apply a verified selector migration to SmartScripts.")
    p_apply.add_argument("--migration-id", dest="migration_id", default=None, help="Existing migration ID to apply.")
    p_apply.add_argument("--app-id", dest="app_id", default=None, help="App ID for a new migration.")
    p_apply.add_argument("--app-version", dest="app_version", default=None, help="App version or hash.")
    p_apply.add_argument("--old-selector", dest="old_selector", default=None, help="Broken selector to replace.")
    p_apply.add_argument("--new-selector", dest="new_selector", default=None, help="Verified replacement selector.")
    p_apply.add_argument("--confidence", dest="confidence", type=float, default=None, help="Recovery confidence [0, 1].")
    p_apply.add_argument("--jev-receipt-id", dest="jev_receipt_id", default=None, help="Verified Jev receipt ID.")
    p_apply.add_argument(
        "--shadow-passed",
        dest="shadow_passed",
        action="store_true",
        help="Mark shadow replay as passed.",
    )
    _add_common_flags(p_apply, require_scripts_dir=True)
    p_apply.set_defaults(func=cmd_selector_migrations)

    p_rollback = sm_sub.add_parser("rollback", help="Roll back an applied selector migration from backup.")
    p_rollback.add_argument("migration_id", nargs="?", default=None, help="Migration ID to roll back.")
    p_rollback.add_argument(
        "--migration-id",
        dest="migration_id_opt",
        default=None,
        help="Migration ID to roll back (alternative to positional argument).",
    )
    _add_common_flags(p_rollback)
    p_rollback.set_defaults(func=cmd_selector_migrations)

    p_verify = sm_sub.add_parser("verify", help="Verify migration store and backup snapshot integrity.")
    _add_common_flags(p_verify)
    p_verify.set_defaults(func=cmd_selector_migrations)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_selector_migrations",
    "register_parser",
)
