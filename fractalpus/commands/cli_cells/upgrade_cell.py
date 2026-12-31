"""CLI cell for `fractalpus upgrade` command and argument parser."""
# wiring-exempt: reason=CLI cell consumed as upgrade_runner=upgrade_cell.cmd_upgrade in upgrade_cmd.py and registered via cli_cells.__init__.py expiry=2027-06-30

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _try_load_migrations_module,
    find_plugin_root,
    get_plugin_version,
)
from fractalpus.commands.cli_cells._upgrade_github_helpers import (
    _fetch_latest_github_release,
    _is_auto_upgrade_hook_enabled,
    _parse_semver_tuple,
)
from fractalpus.commands.cli_cells._upgrade_helpers import (
    MIGRATION_NOTE_V1_2,
    _collect_modified_files,
    _lazy_install_helper,
    _migration_report_has_error,
    _refresh_plugin_install,
    _resolve_upgrade_mode,
    _sync_repo_lockfile,
    _try_prune_cards,
)
from fractalpus.commands.cli_cells.upgrade_github_cell import _cmd_upgrade_from_github
from fractalpus.fs_atomic import atomic_replace_with_retry


def cmd_upgrade(args: argparse.Namespace) -> int:
    if getattr(args, "local_main", False):
        if getattr(args, "check", False):
            msg = "--local-main cannot be combined with --check."
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": msg}, indent=2))
            else:
                print(f"[local-upgrade] ERROR: {msg}", file=sys.stderr)
            return 2
        from fractalpus.local_self_upgrade import run_local_self_upgrade_cli

        return int(run_local_self_upgrade_cli(args))

    default_plugins_fn = _lazy_install_helper(
        "_default_plugins_parent_dir",
        lambda: Path.home() / ".gemini" / "config" / "plugins",
    )
    detect_mode_fn = _lazy_install_helper("_detect_install_mode")
    filter_legacy_fn = _lazy_install_helper("_filter_legacy_plugins", lambda items: items)

    find_root_fn = _cli_attr("find_plugin_root", find_plugin_root)
    get_ver_fn = _cli_attr("get_plugin_version", get_plugin_version)
    fetch_rel_fn = _cli_attr("_fetch_latest_github_release", _fetch_latest_github_release)
    parse_ver_fn = _cli_attr("_parse_semver_tuple", _parse_semver_tuple)
    auto_hook_fn = _cli_attr("_is_auto_upgrade_hook_enabled", _is_auto_upgrade_hook_enabled)
    gh_upgrade_fn = _cli_attr("_cmd_upgrade_from_github", _cmd_upgrade_from_github)
    resolve_mode_fn = _cli_attr("_resolve_upgrade_mode", _resolve_upgrade_mode)
    refresh_fn = _cli_attr("_refresh_plugin_install", _refresh_plugin_install)
    mig_has_err_fn = _cli_attr("_migration_report_has_error", _migration_report_has_error)
    sync_lock_fn = _cli_attr("_sync_repo_lockfile", _sync_repo_lockfile)
    prune_cards_fn = _cli_attr("_try_prune_cards", _try_prune_cards)
    collect_mod_fn = _cli_attr("_collect_modified_files", _collect_modified_files)
    load_mig_fn = _cli_attr("_try_load_migrations_module", _try_load_migrations_module)

    plugins_dir = Path(args.plugins_dir).expanduser().resolve() if args.plugins_dir else default_plugins_fn()
    if getattr(args, "check", False):
        installed_version = get_ver_fn(find_root_fn().resolve())
        try:
            release = fetch_rel_fn()
            latest_tag = str(release.get("tag_name") or "").strip()
            release_url = str(release.get("html_url") or "")
            update_available = bool(
                latest_tag and parse_ver_fn(latest_tag) > parse_ver_fn(installed_version)
            )
            payload = {
                "installed_version": installed_version,
                "latest_release": latest_tag,
                "update_available": update_available,
                "upgrade_command": "fractalpus upgrade --latest",
                "auto_upgrade_hook_enabled": auto_hook_fn(),
                "release_url": release_url,
            }
            if getattr(args, "json", False):
                print(json.dumps(payload, indent=2))
            else:
                print(
                    f"installed={installed_version} latest={latest_tag} "
                    f"update_available={update_available} cmd={payload['upgrade_command']}"
                )
            return 0
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc), "installed_version": installed_version}, indent=2))
            else:
                print(f"error: failed to check latest release: {exc}", file=sys.stderr)
            return 1

    if getattr(args, "latest", False):
        installed_version = get_ver_fn(find_root_fn().resolve())
        try:
            release = fetch_rel_fn()
            latest_tag = str(release.get("tag_name") or "").strip()
            if not latest_tag:
                raise RuntimeError("GitHub latest release response missing tag_name")
            installed_ver = parse_ver_fn(installed_version)
            latest_ver = parse_ver_fn(latest_tag)
            if installed_ver and latest_ver and latest_ver < installed_ver:
                if not getattr(args, "allow_downgrade", False):
                    msg = (
                        f"refusing to downgrade from installed {installed_version} to {latest_tag} "
                        "(pass --allow-downgrade to override)"
                    )
                    if getattr(args, "json", False):
                        print(json.dumps({
                            "ok": False, "error": msg, "installed_version": installed_version,
                            "latest_release": latest_tag, "downgrade_refused": True,
                        }, indent=2))
                    else:
                        print(f"error: {msg}", file=sys.stderr)
                    return 1
            elif installed_ver and latest_ver and latest_ver == installed_ver:
                if getattr(args, "json", False):
                    print(json.dumps({
                        "ok": True, "up_to_date": True,
                        "installed_version": installed_version, "latest_release": latest_tag,
                    }, indent=2))
                else:
                    print(f"already up to date (installed={installed_version} latest={latest_tag})")
                return 0
            args.ref = latest_tag
            args.from_github = True
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            else:
                print(f"error: failed to resolve latest release: {exc}", file=sys.stderr)
            return 1

    if getattr(args, "from_github", False) or getattr(args, "auto_upgrade", False):
        return gh_upgrade_fn(args, plugins_dir=plugins_dir)

    plugin_root = find_root_fn().resolve()
    existing_mode = detect_mode_fn(plugins_dir / "fractalpus") if callable(detect_mode_fn) else None
    effective_mode = resolve_mode_fn(
        args.mode,
        plugin_root=plugin_root,
        from_github=False,
        existing_mode=existing_mode,
    )

    migrations_mod = load_mig_fn()
    if migrations_mod is None or not callable(getattr(migrations_mod, "run_repo_upgrade", None)):
        print("error: scripts/migrations.py is unavailable", file=sys.stderr)
        return 1

    repo_dir_gate = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    force_while_active = bool(getattr(args, "force_while_active", False))
    recycle_stale_mcp = bool(getattr(args, "recycle_stale_mcp", False))
    active_shift_gate: dict[str, Any] | None = None
    if not args.dry_run:
        try:
            from fractalpus.upgrade_cells.canary_rollback import (
                evaluate_active_shift_gate,
            )

            active_shift_gate = evaluate_active_shift_gate(
                repo_dir_gate,
                force_while_active=force_while_active,
            )
        except (ImportError, OSError, ValueError, RuntimeError):
            active_shift_gate = None
        if (
            isinstance(active_shift_gate, dict)
            and active_shift_gate.get("status") == "deferred_active_shifts"
            and not force_while_active
        ):
            deferred_payload: dict[str, Any] = {
                "ok": True,
                "changed": False,
                "status": "deferred_active_shifts",
                "deferred": True,
                "dry_run": False,
                "active_shift_gate": active_shift_gate,
                "active_shifts": active_shift_gate.get("active_shifts", 0),
                "active_shift_ids": active_shift_gate.get("active_shift_ids", []),
                "hint": "Re-run with --force-while-active to proceed despite active bus shifts.",
            }
            if args.json:
                print(json.dumps(deferred_payload, indent=2))
            else:
                print(
                    f"deferred: {deferred_payload['active_shifts']} active bus shift(s) detected. "
                    "Use --force-while-active to override."
                )
            return 0

    refresh_kwargs: dict[str, Any] = {
        "plugin_root": plugin_root,
        "plugins_dir": plugins_dir,
        "mode": effective_mode,
        "dry_run": bool(args.dry_run),
    }
    if recycle_stale_mcp:
        refresh_kwargs["recycle_stale_mcp"] = True
    plugin_report = refresh_fn(**refresh_kwargs)
    # Windows WinError 5/32/33 fallback: when directory rename during staged activation
    # is blocked by sibling sessions, fall back to bounded-retry in-place atomic overlay.
    if (
        not args.dry_run
        and plugin_report.get("status") == "error"
        and effective_mode == "copy"
        and any(
            tok in str(plugin_report.get("reason") or "").lower()
            for tok in ("winerror 5", "winerror 32", "winerror 33", "access is denied", "permissionerror")
        )
    ):
        from fractalpus.commands.cli_cells._install_helpers import (
            _install_plugin_target,
            _is_junction,
            _is_managed_install_target,
        )

        installed_target = plugins_dir / "fractalpus"
        if (
            installed_target.is_dir()
            and not installed_target.is_symlink()
            and not _is_junction(installed_target)
            and _is_managed_install_target(installed_target)
        ):
            from fractalpus.upgrade_cells.dirty_install_healer import (
                sweep_stale_tilde_temp_dirs,
            )

            pre_tilde_cleanup = sweep_stale_tilde_temp_dirs(installed_target)
            ok_fb, mode_fb, msg_fb = _install_plugin_target(
                plugin_root, installed_target, "copy", force=True
            )
            post_tilde_cleanup = sweep_stale_tilde_temp_dirs(installed_target)
            if ok_fb:
                plugin_report = dict(plugin_report)
                plugin_report["status"] = "refreshed"
                plugin_report["changed"] = True
                plugin_report["install_mode_after"] = mode_fb
                plugin_report["version_after"] = get_ver_fn(installed_target) or get_ver_fn(plugin_root)
                plugin_report["reason"] = msg_fb
                plugin_report["win_lock_fallback"] = True
                plugin_report["tilde_cleanup"] = {
                    "pre_removed_count": pre_tilde_cleanup["removed_count"],
                    "post_removed_count": post_tilde_cleanup["removed_count"],
                    "failed_count": post_tilde_cleanup["failed_count"],
                    "ok": post_tilde_cleanup["ok"],
                }

    # Ensure installed copy manifests (both Antigravity hooks.json and .codex/hooks.json)
    # are stamped with the absolute resolved Python executable so stripped_path_canary passes.
    if not args.dry_run and plugin_report.get("status") != "error":
        from fractalpus.commands.cli_cells._install_helpers import _is_junction

        installed_target = plugins_dir / "fractalpus"
        if (
            plugin_report.get("install_mode_after") == "copy"
            and installed_target.is_dir()
            and not installed_target.is_symlink()
            and not _is_junction(installed_target)
        ):
            from fractalpus.commands.cli_cells._install_helpers import (
                stamp_hooks_manifests_in_root,
            )

            stamp_rep = stamp_hooks_manifests_in_root(
                installed_target,
                python_exe=sys.executable,
                require_antigravity_hooks=False,
            )
            plugin_report = dict(plugin_report)
            plugin_report["hooks_stamped"] = stamp_rep
            if not stamp_rep.get("ok"):
                plugin_report["status"] = "error"
                plugin_report["changed"] = False
                plugin_report["reason"] = str(
                    stamp_rep.get("error") or "failed to stamp installed hooks manifests"
                )
            elif stamp_rep.get("stamped_count", 0) > 0:
                plugin_report["changed"] = True

    # Keep migrations and lockfiles at the previous version on failed activation.
    if plugin_report.get("status") == "error":
        msg = f"plugin refresh failed: {plugin_report['reason']}"
        if args.json:
            print(json.dumps({
                "ok": False, "changed": False, "error": msg, "plugin_refresh": plugin_report,
                "dry_run": bool(args.dry_run), "all_repos": bool(getattr(args, "all_repos", False)),
            }, indent=2))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1

    if getattr(args, "all_repos", False):
        list_fn = getattr(migrations_mod, "list_fleet_repos", None)
        if not callable(list_fn):
            msg = "fleet registry helpers unavailable in scripts/migrations.py"
            if args.json:
                print(json.dumps({"all_repos": True, "dry_run": bool(args.dry_run), "error": msg}, indent=2))
            else:
                print(f"error: {msg}", file=sys.stderr)
            return 1
        try:
            fleet = list_fn()
        except ValueError as exc:
            if args.json:
                print(json.dumps({
                    "all_repos": True, "dry_run": bool(args.dry_run),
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
                    "path": entry_path_str, "name": entry_name, "status": "missing", "changed": False,
                })
                missing_count += 1
                continue
            try:
                rep = migrations_mod.run_repo_upgrade(
                    repo_dir=entry_path, plugin_root=plugin_root, dry_run=bool(args.dry_run),
                    migrate_legacy=bool(args.migrate_legacy), plugins_dir=plugins_dir,
                )
            except Exception as exc:
                repo_results.append({
                    "path": entry_path_str, "name": entry_name,
                    "status": "error", "changed": False, "error": str(exc),
                })
                error_count += 1
                continue

            repo_has_error = (
                rep.get("config", {}).get("status") == "error"
                or rep.get("agents_md", {}).get("status") == "error"
            )
            repo_changed = bool(rep.get("changed"))
            if repo_has_error:
                status = "error"
                error_count += 1
            elif repo_changed:
                status = "upgraded"
                upgraded_count += 1
            else:
                status = "unchanged"
                unchanged_count += 1

            repo_results.append({
                "path": entry_path_str, "name": entry_name,
                "status": status, "changed": repo_changed, "report": rep,
            })

        payload_all: dict[str, Any] = {
            "all_repos": True, "dry_run": bool(args.dry_run),
            "registry_path": fleet.get("registry_path"), "plugin_refresh": plugin_report,
            "migration_note": MIGRATION_NOTE_V1_2, "repos": repo_results,
            "summary": {
                "total": len(repo_results), "upgraded": upgraded_count,
                "unchanged": unchanged_count, "missing": missing_count, "errors": error_count,
            },
        }
        has_all_error = error_count > 0
        if args.json:
            print(json.dumps(payload_all, indent=2))
            return 1 if has_all_error else 0

        mode_label = "Fractalpus Upgrade --all-repos (dry-run):" if args.dry_run else "Fractalpus Upgrade --all-repos:"
        print(mode_label)
        print(f"  plugin   : [{plugin_report['status']}] {plugin_report['reason']}")
        print(f"  registry : {payload_all['registry_path']}")
        print(f"Repos ({len(repo_results)}):")
        if not repo_results:
            print("  (no repositories registered)")
        for item in repo_results:
            print(f"  - [{item['status']}] {item['name']} ({item['path']})")
            if item.get("error"):
                print(f"      ! {item['error']}")
        s = payload_all["summary"]
        print(
            f"Summary: total={s['total']}, upgraded={s['upgraded']}, "
            f"unchanged={s['unchanged']}, missing={s['missing']}, errors={s['errors']}"
        )
        if s["missing"] > 0:
            print(
                f"  Hint: prune {s['missing']} missing fleet entry(ies) with "
                "'fractalpus fleet remove <name|path>'"
            )
        print(f"  {MIGRATION_NOTE_V1_2}")
        planned_changes = bool(plugin_report.get("changed") or upgraded_count > 0)
        print("Result:", "ERROR" if has_all_error else ("CHANGES PLANNED" if (args.dry_run and planned_changes) else "OK"))
        return 1 if has_all_error else 0

    repo_dir = Path(args.repo).expanduser().resolve() if args.repo else Path.cwd().resolve()
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    cfg_existed = cfg_path.is_file()
    cfg_orig_bytes: bytes | None = None
    if not args.dry_run and cfg_existed:
        try:
            cfg_orig_bytes = cfg_path.read_bytes()
        except OSError:
            cfg_orig_bytes = None

    mig_report = migrations_mod.run_repo_upgrade(
        repo_dir=repo_dir,
        plugin_root=plugin_root,
        dry_run=bool(args.dry_run),
        migrate_legacy=bool(args.migrate_legacy),
        plugins_dir=plugins_dir,
    )

    lockfile_written = False
    lockfile_error: str | None = None
    if not args.dry_run and not mig_has_err_fn(mig_report):
        try:
            _lock_path, lockfile_written = sync_lock_fn(repo_dir, plugin_root)
        except Exception as exc:
            lockfile_error = str(exc)
            # Roll back .ops/fractalpus.json so config & lockfile never drift apart.
            try:
                if cfg_orig_bytes is not None:
                    tmp_rb = cfg_path.with_suffix(".json.rollback.tmp")
                    tmp_rb.write_bytes(cfg_orig_bytes)
                    atomic_replace_with_retry(tmp_rb, cfg_path)
                elif not cfg_existed and cfg_path.is_file():
                    cfg_path.unlink()
            except OSError:
                pass

    if not args.dry_run and lockfile_error is None:
        prune_cards_fn()

    if not args.dry_run and repo_dir.is_dir():
        reg_fn = getattr(migrations_mod, "register_fleet_repo", None)
        if callable(reg_fn):
            try:
                reg_fn(repo_dir, auto=True)
            except Exception:
                pass

    # Non-destructive capability migration: activate newly available profile capabilities
    # parked behind legacy config snapshots while honoring explicit user opt-outs.
    capability_migration_result: dict[str, Any] | None = None
    if not mig_has_err_fn(mig_report) and lockfile_error is None:
        try:
            from fractalpus.onboarding_cells.profile_activation import (
                run_non_destructive_capability_migration,
            )

            capability_migration_result = run_non_destructive_capability_migration(
                repo_dir,
                dry_run=bool(args.dry_run),
            )
        except Exception:
            capability_migration_result = None

    # Seam 2: Sync .ops/CAPABILITY_PLAYBOOK.md & run incremental consent onboarding for unasked organs
    consent_seam_result: dict[str, Any] | None = None
    if not args.dry_run and not mig_has_err_fn(mig_report) and lockfile_error is None:
        try:
            from fractalpus.onboarding_cells.auto_consent_flow import run_auto_consent_seam

            prev_ver = str(plugin_report.get("version_before") or "")
            new_ver = str(
                plugin_report.get("version_after")
                or get_ver_fn(plugin_root)
                or ""
            )
            non_inter = bool(
                getattr(args, "yes", False)
                or getattr(args, "non_interactive", False)
                or getattr(args, "json", False)
            )
            no_consent = bool(getattr(args, "no_consent", False))
            consent_seam_result = run_auto_consent_seam(
                repo_dir,
                seam="upgrade",
                non_interactive=non_inter,
                no_consent=no_consent,
                previous_version=prev_ver,
                installed_version=new_ver,
                print_fn=print,
            )
        except Exception:
            consent_seam_result = None

    prefix = "[dry-run] " if args.dry_run else ""
    actions: list[str] = []
    if plugin_report.get("changed"):
        actions.append(f"{prefix}plugin: {plugin_report['reason']}")
    actions.extend(mig_report.get("actions") or [])

    warnings: list[str] = []
    if lockfile_error is not None:
        warnings.append(f"lockfile update failed (rolled back config): {lockfile_error}")
    warnings.extend(mig_report.get("warnings") or [])

    legacy_filtered = filter_legacy_fn(list(mig_report.get("legacy_plugins") or []))
    modified_files = collect_mod_fn(mig_report, lockfile_written=lockfile_written)
    if lockfile_written:
        actions.append(f"{prefix}lockfile: updated .ops/fractalpus.lock.json")

    config_payload = dict(mig_report.get("config") or {})
    config_payload["lockfile_written"] = lockfile_written
    config_payload["modified_files"] = modified_files

    payload: dict[str, Any] = {
        "repo_dir": mig_report.get("repo_dir", str(repo_dir)),
        "dry_run": bool(args.dry_run),
        "changed": bool(plugin_report.get("changed") or mig_report.get("changed") or lockfile_written),
        "plugin_refresh": plugin_report,
        "config": config_payload,
        "agents_md": mig_report.get("agents_md", {}),
        "legacy_plugins": legacy_filtered,
        "migration_note": MIGRATION_NOTE_V1_2,
        "actions": actions,
        "warnings": warnings,
    }
    if isinstance(active_shift_gate, dict) and active_shift_gate.get("forced_while_active"):
        payload["forced_while_active"] = True
        payload["active_shifts"] = active_shift_gate.get("active_shifts", 0)
        payload["active_shift_ids"] = active_shift_gate.get("active_shift_ids", [])
    if "legacy_skills_pruned" in plugin_report:
        payload["legacy_skills_pruned"] = plugin_report["legacy_skills_pruned"]
    if "skills_pruned" in plugin_report:
        payload["skills_pruned"] = plugin_report["skills_pruned"]
    if "mcp_recycled" in plugin_report:
        payload["mcp_recycled"] = plugin_report["mcp_recycled"]
    if lockfile_error is not None:
        payload["error"] = f"lockfile update failed: {lockfile_error}"
    if consent_seam_result is not None:
        payload["consent_onboarding"] = consent_seam_result
    if capability_migration_result is not None:
        payload["capability_migration"] = capability_migration_result

    has_error = lockfile_error is not None or mig_has_err_fn(mig_report)

    if args.json:
        print(json.dumps(payload, indent=2))
        return 1 if has_error else 0

    mode_label = "Fractalpus Upgrade (dry-run):" if args.dry_run else "Fractalpus Upgrade:"
    print(mode_label)
    print(f"  plugin        : [{plugin_report['status']}] {plugin_report['reason']}")
    cfg = payload["config"]
    print(
        f"  config        : [{cfg.get('status', 'unknown')}] {cfg.get('config_path', '')}"
        + (f" ({len(cfg.get('changes', []))} change(s))" if cfg.get("changes") else "")
    )
    agents = payload["agents_md"]
    print(f"  AGENTS.md     : [{agents.get('status', 'unknown')}] {agents.get('reason', '')}")
    if actions:
        print("Actions:")
        for act in actions:
            print(f"  - {act}")
    legacy = payload["legacy_plugins"]
    if legacy:
        print(f"Legacy / Conflicting Plugins ({len(legacy)}):")
        for item in legacy:
            print(f"  - {item.get('name')} ({item.get('kind', 'unknown')}) at {item.get('path')}: {item.get('reason')}")
            for step in item.get("cutover_steps") or []:
                print(f"      * {step}")
    if warnings:
        print("Warnings:")
        for w in warnings:
            print(f"  ! {w}")
    print(f"Modified files to commit: {', '.join(modified_files) if modified_files else '(none)'}")
    if capability_migration_result and capability_migration_result.get("summary"):
        print(capability_migration_result["summary"])
    print(f"  {MIGRATION_NOTE_V1_2}")
    print("Result:", "ERROR" if has_error else ("CHANGES PLANNED" if (args.dry_run and payload["changed"]) else "OK"))
    return 1 if has_error else 0


def register_parser(subparsers: Any, skip_cmds: set[str] | None = None) -> None:
    """Register the ``upgrade`` subcommand parser."""
    if skip_cmds and "upgrade" in skip_cmds:
        return
    p_upgrade = subparsers.add_parser(
        "upgrade",
        help="Refresh plugin install and run idempotent .ops/ and AGENTS.md migrations.",
    )
    p_upgrade.add_argument("--repo", help="Repository directory to upgrade (defaults to cwd).")
    p_upgrade.add_argument("--all-repos", action="store_true", help="Upgrade all repositories registered in the fleet registry.")
    p_upgrade.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files or plugin install.")
    p_upgrade.add_argument("--migrate-legacy", action="store_true", help="Merge missing keys from .ops/ORG_CONFIG.json and archive it.")
    p_upgrade.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_upgrade.add_argument(
        "--from-github",
        action="store_true",
        help="Fetch and install the latest wheel/source from GitHub, refresh plugin install, write lockfile, and run doctor.",
    )
    p_upgrade.add_argument(
        "--auto-upgrade",
        action="store_true",
        help="Non-interactive downstream pull alias for --from-github.",
    )
    p_upgrade.add_argument(
        "--ref",
        default="main",
        help="Git branch, tag, or commit SHA to install with --from-github (default: main).",
    )
    p_upgrade.add_argument(
        "--mode",
        choices=("link", "junction", "symlink", "copy"),
        default=None,
        help="Plugin install mode when installing/refreshing (default: link, or copy for wheel _plugin_root).",
    )
    p_upgrade.add_argument(
        "--force",
        action="store_true",
        help="Force pip reinstall (--force-reinstall --no-deps) during --from-github even if commit SHA is unchanged.",
    )
    p_upgrade.add_argument(
        "--check",
        action="store_true",
        help="Read-only check comparing installed version against the latest GitHub Release.",
    )
    p_upgrade.add_argument(
        "--latest",
        action="store_true",
        help="Resolve the latest GitHub Release tag dynamically and upgrade to it (refuses silent downgrades unless --allow-downgrade is passed).",
    )
    p_upgrade.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="Allow `upgrade --latest` to install a release older than the currently installed version.",
    )
    p_upgrade.add_argument(
        "--local-main",
        action="store_true",
        help="Run canary-shielded local self-upgrade directly from a verified local main checkout.",
    )
    p_upgrade.add_argument(
        "--repo-root",
        default=None,
        help="Local repository checkout root for --local-main (defaults to --repo or cwd).",
    )
    p_upgrade.add_argument(
        "--skip-native",
        action="store_true",
        help="Skip rebuilding/staging unified native Blood binary during --local-main.",
    )
    p_upgrade.add_argument(
        "--rebuild-native",
        action="store_true",
        help="Force rebuilding and staging unified native Blood binary during --local-main.",
    )
    p_upgrade.add_argument(
        "--force-while-active",
        action="store_true",
        help="Proceed with upgrade even when active bus shifts are detected (logs forced_while_active receipt).",
    )
    p_upgrade.add_argument(
        "--recycle-stale-mcp",
        action="store_true",
        help="Recycle stale fractalpus mcp serve processes by exact PID before plugin swap.",
    )
    p_upgrade.add_argument("-y", "--yes", action="store_true", default=False, help="Non-interactive mode: never block on stdin; defer consent onboarding marker for first live session.")
    p_upgrade.add_argument("--non-interactive", dest="non_interactive", action="store_true", default=False, help="Run non-interactively without prompting for consent; write pending marker instead.")
    p_upgrade.add_argument("--no-consent", dest="no_consent", action="store_true", default=False, help="Skip interactive consent switchboard prompt during upgrade.")
    p_upgrade.add_argument("--json", action="store_true", help="Output JSON.")
    p_upgrade.set_defaults(func=cmd_upgrade)


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = ("cmd_upgrade",)
