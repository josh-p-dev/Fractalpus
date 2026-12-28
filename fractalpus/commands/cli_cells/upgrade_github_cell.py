"""GitHub upgrade command implementation cell for Fractalpus CLI."""

from __future__ import annotations

import argparse
import datetime as _dt
import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _read_json,
    _try_load_migrations_module,
    find_plugin_root,
    get_plugin_version,
)
from fractalpus.commands.cli_cells._upgrade_github_helpers import (
    _DEFAULT_GITHUB_REPO,
    _extract_resolved_commit_sha,
    _format_win_pip_lock_hint,
    _pip_install_from_github,
    _resolve_github_ref,
    _resolve_verified_release_wheel_spec,
)
from fractalpus.commands.cli_cells._upgrade_helpers import (
    MIGRATION_NOTE_V1_2,
    _collect_modified_files,
    _lazy_install_helper,
    _migration_report_has_error,
    _refresh_plugin_install,
    _resolve_upgrade_mode,
    _run_doctor_subprocess,
    _sync_repo_lockfile,
)


def _emit_gh_upgrade_error(
    args: argparse.Namespace,
    *,
    repo_dir: Path,
    auto_upgrade: bool,
    dry_run: bool,
    repo_slug: str,
    ref: str,
    commit_sha: str | None,
    lock_path: Path,
    pip_info: dict[str, Any],
    error_msg: str,
    stderr_msg: str | None = None,
    extra: dict[str, Any] | None = None,
    hint: str = "",
) -> int:
    payload: dict[str, Any] = {
        "repo_dir": str(repo_dir), "from_github": True, "auto_upgrade": auto_upgrade,
        "dry_run": dry_run, "status": "error", "changed": False, "repo": repo_slug,
        "ref": ref, "commit_sha": commit_sha,
    }
    if extra:
        payload.update(extra)
    payload.update({
        "lockfile_path": str(lock_path), "lockfile_written": False, "pip": pip_info,
        "doctor": {"ok": False, "skipped": True, "checks": []}, "error": error_msg,
    })
    if hint:
        payload["hint"] = hint
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(stderr_msg if stderr_msg is not None else f"error: {error_msg}", file=sys.stderr)
        if hint:
            print(hint, file=sys.stderr)
    return 1


def _run_gh_all_repos_upgrade(
    args: argparse.Namespace, *, migrations_mod: Any, plugin_root: Path, plugins_dir: Path,
    plugin_report: dict[str, Any], base_lock_fields: dict[str, Any], repo_slug: str,
    ref: str, commit_sha: str, previous_version: str, installed_version: str,
    package_spec: str, wheel_sha256_verified: bool, install_source: str, auto_upgrade: bool,
) -> int:
    mig_has_err_fn = _cli_attr("_migration_report_has_error", _migration_report_has_error)
    sync_lock_fn = _cli_attr("_sync_repo_lockfile", _sync_repo_lockfile)
    collect_mod_fn = _cli_attr("_collect_modified_files", _collect_modified_files)

    list_fn = getattr(migrations_mod, "list_fleet_repos", None) if migrations_mod is not None else None
    if not callable(list_fn):
        msg = "fleet registry helpers unavailable in scripts/migrations.py"
        if args.json:
            print(json.dumps({"all_repos": True, "from_github": True, "dry_run": False, "error": msg}, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1
    try:
        fleet = list_fn()
    except ValueError as exc:
        if args.json:
            print(json.dumps({
                "all_repos": True, "from_github": True, "dry_run": False,
                "plugin_refresh": plugin_report, "error": str(exc), "repos": [],
                "summary": {"total": 0, "upgraded": 0, "unchanged": 0, "missing": 0, "errors": 1},
            }, indent=2))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1

    repo_results: list[dict[str, Any]] = []
    upgraded_count = unchanged_count = missing_count = error_count = 0

    for entry in fleet.get("repos") or []:
        entry_path_str = str(entry.get("path") or "")
        entry_path = Path(entry_path_str)
        entry_name = str(entry.get("name") or entry_path.name)
        if not entry.get("exists", entry_path.is_dir()):
            repo_results.append({
                "path": entry_path_str, "name": entry_name,
                "status": "missing", "changed": False, "lockfile_written": False,
            })
            missing_count += 1
            continue
        try:
            rep = migrations_mod.run_repo_upgrade(
                repo_dir=entry_path, plugin_root=plugin_root, dry_run=False,
                migrate_legacy=bool(args.migrate_legacy), plugins_dir=plugins_dir,
            )
        except Exception as exc:
            repo_results.append({
                "path": entry_path_str, "name": entry_name, "status": "error",
                "changed": False, "lockfile_written": False, "error": str(exc),
            })
            error_count += 1
            continue

        if mig_has_err_fn(rep):
            repo_results.append({
                "path": entry_path_str, "name": entry_name, "status": "error",
                "changed": bool(rep.get("changed")) if isinstance(rep, dict) else False,
                "lockfile_written": False, "report": rep, "error": "repo migration failed",
            })
            error_count += 1
            continue

        _lock_path, repo_lockfile_written = sync_lock_fn(
            entry_path, plugin_root, extra_fields=base_lock_fields
        )
        repo_changed = bool(rep.get("changed")) if isinstance(rep, dict) else False
        if repo_changed:
            status = "upgraded"
            upgraded_count += 1
        else:
            status = "unchanged"
            unchanged_count += 1
        repo_results.append({
            "path": entry_path_str, "name": entry_name, "status": status,
            "changed": repo_changed, "lockfile_written": repo_lockfile_written,
            "modified_files": collect_mod_fn(rep, lockfile_written=repo_lockfile_written),
            "report": rep,
        })

    payload_all_gh: dict[str, Any] = {
        "all_repos": True, "from_github": True, "auto_upgrade": auto_upgrade, "dry_run": False,
        "repo": repo_slug, "ref": ref, "commit_sha": commit_sha,
        "installed_version": installed_version, "package_spec": package_spec,
        "wheel_sha256_verified": wheel_sha256_verified, "install_source": install_source,
        "registry_path": fleet.get("registry_path"), "plugin_refresh": plugin_report,
        "migration_note": MIGRATION_NOTE_V1_2, "repos": repo_results,
        "summary": {
            "total": len(repo_results), "upgraded": upgraded_count,
            "unchanged": unchanged_count, "missing": missing_count, "errors": error_count,
        },
    }
    if args.json:
        print(json.dumps(payload_all_gh, indent=2))
    else:
        print("Fractalpus Upgrade --from-github --all-repos:")
        print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
        print(f"  version  : {previous_version} -> {installed_version}")
        print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
        for item in repo_results:
            print(f"  - [{item['status']}] {item['name']} ({item['path']})")
        s = payload_all_gh["summary"]
        print(
            f"Summary: total={s['total']}, upgraded={s['upgraded']}, "
            f"unchanged={s['unchanged']}, missing={s['missing']}, errors={s['errors']}"
        )
        if s["missing"] > 0:
            print(
                f"  Hint: prune {s['missing']} missing fleet entry(ies) with "
                "'fractalpus fleet remove <name|path>'"
            )
    return 1 if error_count > 0 else 0


def _cmd_upgrade_from_github(args: argparse.Namespace, *, plugins_dir: Path) -> int:
    resolve_ref_fn = _cli_attr("_resolve_github_ref", _resolve_github_ref)
    resolve_wheel_fn = _cli_attr("_resolve_verified_release_wheel_spec", _resolve_verified_release_wheel_spec)
    pip_install_fn = _cli_attr("_pip_install_from_github", _pip_install_from_github)
    win_hint_fn = _cli_attr("_format_win_pip_lock_hint", _format_win_pip_lock_hint)
    extract_sha_fn = _cli_attr("_extract_resolved_commit_sha", _extract_resolved_commit_sha)
    find_root_fn = _cli_attr("find_plugin_root", find_plugin_root)
    get_ver_fn = _cli_attr("get_plugin_version", get_plugin_version)
    resolve_mode_fn = _cli_attr("_resolve_upgrade_mode", _resolve_upgrade_mode)
    refresh_fn = _cli_attr("_refresh_plugin_install", _refresh_plugin_install)
    run_doctor_fn = _cli_attr("_run_doctor_subprocess", _run_doctor_subprocess)
    mig_has_err_fn = _cli_attr("_migration_report_has_error", _migration_report_has_error)
    sync_lock_fn = _cli_attr("_sync_repo_lockfile", _sync_repo_lockfile)
    collect_mod_fn = _cli_attr("_collect_modified_files", _collect_modified_files)
    load_mig_fn = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)
    detect_mode_fn = _lazy_install_helper("_detect_install_mode")

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    repo_slug = os.environ.get("FRACTALPUS_GITHUB_REPO", "").strip() or _DEFAULT_GITHUB_REPO
    ref = str(getattr(args, "ref", "main") or "main").strip() or "main"
    dry_run = bool(args.dry_run)
    auto_upgrade = bool(getattr(args, "auto_upgrade", False))
    all_repos = bool(getattr(args, "all_repos", False))
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"

    resolved = resolve_ref_fn(repo_slug, ref)
    if not resolved.get("ok"):
        err_msg = str(resolved.get("error") or f"failed to resolve {repo_slug}@{ref}")
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=dry_run,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=None,
            lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": "ref resolution failed"},
            error_msg=err_msg,
            stderr_msg=f"error: failed to resolve {repo_slug}@{ref}: {err_msg}",
        )

    commit_sha = str(resolved["commit_sha"])
    prev_lock: dict[str, Any] = {}
    if lock_path.is_file():
        try:
            prev_lock = _read_json(lock_path)
        except Exception:
            prev_lock = {}
    prev_sha = str(prev_lock.get("commit_sha") or "").strip() or None
    prev_ref = str(prev_lock.get("ref") or "").strip() or None
    previous_version = get_ver_fn()
    wheel_res = resolve_wheel_fn(repo_slug, ref, dry_run=dry_run)
    if not wheel_res.get("ok"):
        err_msg = str(wheel_res.get("error") or f"wheel verification failed for {repo_slug}@{ref}")
        return _emit_gh_upgrade_error(
            args,
            repo_dir=repo_dir,
            auto_upgrade=auto_upgrade,
            dry_run=dry_run,
            repo_slug=repo_slug,
            ref=ref,
            commit_sha=commit_sha,
            lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": "wheel SHA256 verification failed"},
            error_msg=err_msg,
            extra={
                "previous_commit_sha": prev_sha,
                "previous_version": previous_version,
                "installed_version": previous_version,
                "package_spec": wheel_res.get("package_spec", ""),
                "wheel_sha256_verified": False,
                "install_source": "release_wheel",
            },
        )
    package_spec = str(wheel_res["package_spec"])
    wheel_sha256_verified = bool(wheel_res.get("wheel_sha256_verified", False))
    install_source = str(wheel_res.get("install_source") or "git+https")
    wheel_tmp_dir = wheel_res.get("temp_dir")
    force_flag = bool(getattr(args, "force", False))
    changed = (not lock_path.is_file()) or (prev_sha != commit_sha) or (prev_ref != ref)
    need_force_reinstall = bool(changed or force_flag)
    existing_mode = detect_mode_fn(plugins_dir / "fractalpus") if callable(detect_mode_fn) else None
    common_extra: dict[str, Any] = {
        "previous_commit_sha": prev_sha,
        "previous_version": previous_version,
        "installed_version": previous_version,
        "package_spec": package_spec,
        "wheel_sha256_verified": wheel_sha256_verified,
        "install_source": install_source,
    }

    if dry_run:
        plugin_root = find_root_fn().resolve()
        effective_mode = resolve_mode_fn(args.mode, plugin_root=plugin_root, from_github=True, existing_mode=existing_mode)
        plugin_report = refresh_fn(plugin_root=plugin_root, plugins_dir=plugins_dir, mode=effective_mode, dry_run=True)
        payload_dry: dict[str, Any] = {
            "repo_dir": str(repo_dir),
            "from_github": True,
            "auto_upgrade": auto_upgrade,
            "dry_run": True,
            "status": "planned_upgrade" if changed else "up_to_date",
            "changed": changed,
            "repo": repo_slug,
            "ref": ref,
            "commit_sha": commit_sha,
            **common_extra,
            "lockfile_path": str(lock_path),
            "lockfile_written": False,
            "pip": {"ok": True, "skipped": True, "force_reinstall": need_force_reinstall, "detail": "dry-run"},
            "plugin_refresh": plugin_report,
            "migration_note": MIGRATION_NOTE_V1_2,
            "doctor": {"ok": True, "skipped": True, "checks": []},
        }
        if args.json:
            print(json.dumps(payload_dry, indent=2))
        else:
            print("Fractalpus Upgrade --from-github (dry-run):")
            print(f"  status   : {payload_dry['status']}")
            print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
            print(f"  spec     : {package_spec}")
            print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
            print(f"  lockfile : {lock_path} (not written in dry-run)")
            print(f"  {MIGRATION_NOTE_V1_2}")
        return 0

    from fractalpus._paths import load_plugin_script

    _upgrade_lock = load_plugin_script("upgrade_lock")
    UpgradeLockError = _upgrade_lock.UpgradeLockError
    acquire_upgrade_lock = _upgrade_lock.acquire_upgrade_lock
    cleanup_pip_debris = _upgrade_lock.cleanup_pip_debris

    try:
        with acquire_upgrade_lock():
            cleanup_pip_debris()
            if need_force_reinstall:
                try:
                    pip_ok, pip_detail = pip_install_fn(package_spec, force_reinstall=True)
                except TypeError:
                    pip_ok, pip_detail = pip_install_fn(package_spec)
            else:
                pip_ok, pip_detail = pip_install_fn(package_spec)
    except UpgradeLockError as exc:
        if wheel_tmp_dir is not None:
            wheel_tmp_dir.cleanup()
        return _emit_gh_upgrade_error(
            args, repo_dir=repo_dir, auto_upgrade=auto_upgrade, dry_run=False,
            repo_slug=repo_slug, ref=ref, commit_sha=commit_sha, lock_path=lock_path,
            pip_info={"ok": False, "skipped": True, "detail": str(exc)},
            error_msg=str(exc), extra=common_extra,
        )
    finally:
        if wheel_tmp_dir is not None:
            wheel_tmp_dir.cleanup()

    if not pip_ok:
        win_hint = win_hint_fn(pip_detail)
        err_msg = f"pip install failed: {pip_detail}" + (f"\n{win_hint}" if win_hint else "")
        return _emit_gh_upgrade_error(
            args, repo_dir=repo_dir, auto_upgrade=auto_upgrade, dry_run=False,
            repo_slug=repo_slug, ref=ref, commit_sha=commit_sha, lock_path=lock_path,
            pip_info={"ok": False, "skipped": False, "force_reinstall": need_force_reinstall, "detail": pip_detail},
            error_msg=err_msg, stderr_msg=f"error: pip install failed for {package_spec}: {pip_detail}",
            extra=common_extra, hint=win_hint,
        )

    if install_source == "git+https":
        resolved_pip_sha = extract_sha_fn(pip_detail)
        if resolved_pip_sha and resolved_pip_sha != commit_sha:
            commit_sha = resolved_pip_sha
            changed = (not lock_path.is_file()) or (prev_sha != commit_sha) or (prev_ref != ref)

    importlib.invalidate_caches()
    plugin_root = find_root_fn().resolve()
    effective_mode = resolve_mode_fn(args.mode, plugin_root=plugin_root, from_github=True, existing_mode=existing_mode)
    plugin_report = refresh_fn(plugin_root=plugin_root, plugins_dir=plugins_dir, mode=effective_mode, dry_run=False)
    installed_version = get_ver_fn(plugin_root)
    pip_ok_info = {"ok": True, "skipped": False, "force_reinstall": need_force_reinstall, "detail": pip_detail}
    common_extra["installed_version"] = installed_version
    if plugin_report.get("status") == "error":
        return _emit_gh_upgrade_error(
            args, repo_dir=repo_dir, auto_upgrade=auto_upgrade, dry_run=False,
            repo_slug=repo_slug, ref=ref, commit_sha=commit_sha, lock_path=lock_path,
            pip_info=pip_ok_info, error_msg=f"plugin refresh failed: {plugin_report.get('reason', '')}",
            extra={**common_extra, "plugin_refresh": plugin_report},
        )

    migrations_mod = load_mig_fn()
    now_iso = _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    base_lock_fields: dict[str, Any] = {
        "repo": repo_slug, "ref": ref, "commit_sha": commit_sha,
        "previous_version": previous_version, "installed_version": installed_version,
        "package_spec": package_spec, "updated_utc": now_iso,
    }
    if all_repos:
        return _run_gh_all_repos_upgrade(
            args, migrations_mod=migrations_mod, plugin_root=plugin_root, plugins_dir=plugins_dir,
            plugin_report=plugin_report, base_lock_fields=base_lock_fields, repo_slug=repo_slug,
            ref=ref, commit_sha=commit_sha, previous_version=previous_version,
            installed_version=installed_version, package_spec=package_spec,
            wheel_sha256_verified=wheel_sha256_verified, install_source=install_source,
            auto_upgrade=auto_upgrade,
        )

    mig_report: dict[str, Any] | None = None
    if migrations_mod is not None and callable(getattr(migrations_mod, "run_repo_upgrade", None)):
        mig_report = migrations_mod.run_repo_upgrade(
            repo_dir=repo_dir, plugin_root=plugin_root, dry_run=False,
            migrate_legacy=bool(args.migrate_legacy), plugins_dir=plugins_dir,
        )
    if mig_has_err_fn(mig_report):
        return _emit_gh_upgrade_error(
            args, repo_dir=repo_dir, auto_upgrade=auto_upgrade, dry_run=False,
            repo_slug=repo_slug, ref=ref, commit_sha=commit_sha, lock_path=lock_path,
            pip_info=pip_ok_info, error_msg="repo migration failed; lockfile was not written",
            extra={**common_extra, "plugin_refresh": plugin_report, "migrations": mig_report,
                   "changed": bool(mig_report.get("changed")) if isinstance(mig_report, dict) else False},
        )

    _lock_path, lockfile_written = sync_lock_fn(repo_dir, plugin_root, extra_fields=base_lock_fields)
    modified_files = collect_mod_fn(mig_report, lockfile_written=lockfile_written)
    doctor_result = run_doctor_fn(repo_dir=repo_dir, plugins_dir=plugins_dir)
    doctor_ok = bool(doctor_result.get("ok"))
    any_changed = bool(changed or plugin_report.get("changed") or (mig_report and mig_report.get("changed")))
    payload_live: dict[str, Any] = {
        "repo_dir": str(repo_dir), "from_github": True, "auto_upgrade": auto_upgrade, "dry_run": False,
        "status": "upgraded" if any_changed else "up_to_date", "changed": any_changed,
        "repo": repo_slug, "ref": ref, "commit_sha": commit_sha, **common_extra,
        "lockfile_path": str(lock_path), "lockfile_written": lockfile_written,
        "modified_files": modified_files, "pip": pip_ok_info, "plugin_refresh": plugin_report,
        "migrations": mig_report, "migration_note": MIGRATION_NOTE_V1_2,
        "doctor": {"ok": doctor_ok, "skipped": False, "checks": doctor_result.get("checks", [])},
    }
    if args.json:
        print(json.dumps(payload_live, indent=2))
    else:
        print("Fractalpus Upgrade --from-github:")
        print(f"  status   : {payload_live['status']}")
        print(f"  repo     : {repo_slug}@{ref} -> {commit_sha}")
        print(f"  version  : {previous_version} -> {installed_version}")
        print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
        print(f"  lockfile : {'wrote' if lockfile_written else 'up_to_date'} {lock_path}")
        print(f"  doctor   : {'OK' if doctor_ok else 'FAIL'}")
        print(f"Modified files to commit: {', '.join(modified_files) if modified_files else '(none)'}")
        print(f"  {MIGRATION_NOTE_V1_2}")
    return 0 if doctor_ok else 1


def register_parser(subparsers: Any, skip_cmds: set[str] | None = None) -> None:
    """No-op: ``upgrade_cell`` registers the ``upgrade`` subcommand."""


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = ("_cmd_upgrade_from_github",)
