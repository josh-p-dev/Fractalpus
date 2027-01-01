"""Plugin refresh, doctor subprocess, and repo migration helpers for Fractalpus upgrade."""

from __future__ import annotations

import datetime as _dt
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.commands.cli_cells._shared import (
    _atomic_write_json,
    _cli_attr,
    _load_script_module,
    _read_json,
    _read_version_from_plugin_json,
    _repo_root,
    get_cli_module,
    get_plugin_version,
)
from fractalpus.plugin_recovery import PLUGIN_STATE_DIR_NAME
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.upgrade_cells.local_main_sync import (
    PLUGIN_COPY_EXCLUDED_DIRS,
    plugin_copy_ignore,
    resolve_clean_staging_dir,
)

_STAGE_COPY_EXCLUDED_DIRS: frozenset[str] = PLUGIN_COPY_EXCLUDED_DIRS | frozenset(
    {PLUGIN_STATE_DIR_NAME}
)
_STAGE_COPY_EXCLUDED_SUFFIXES: tuple[str, ...] = (".pyc", ".pyo", ".pyd", ".tmp", ".egg-info")

MIGRATION_NOTE_V1_2 = (
    "Note (v1.1 -> v1.2+): legacy scripts/org_bus.py & scripts/gh_board.py "
    "were replaced by native 'fractalpus bus' & 'fractalpus board'."
)


def _lazy_install_helper(name: str, default: Any = None) -> Any:
    """Resolve an install/detection helper from the CLI facade or sibling cells lazily."""
    sentinel = object()
    override = _cli_attr(name, sentinel)
    if override is not sentinel:
        return override
    for mod_name in (
        "fractalpus.commands.cli_cells._install_helpers",
        "fractalpus.commands.cli_cells._plugin_detect",
    ):
        try:
            mod = __import__(mod_name, fromlist=[name])
        except ImportError:
            continue
        if hasattr(mod, name):
            return getattr(mod, name)
    return default


def _cli_entrypoint_path() -> Path:
    """Return the path to ``scripts/fractalpus_cli.py`` for clean subprocess runs."""
    mod = get_cli_module()
    mod_file = getattr(mod, "__file__", None) if mod is not None else None
    if mod_file:
        cand = Path(mod_file).resolve()
        if cand.is_file():
            return cand
    return (_repo_root() / "scripts" / "fractalpus_cli.py").resolve()


def _stage_copy_ignore(directory: str, names: list[str]) -> set[str]:
    """``shutil.copytree`` ignore callback for fast plugin copy-staging."""
    ignored = set(plugin_copy_ignore(directory, names))
    for name in names:
        if name == PLUGIN_STATE_DIR_NAME or name.endswith(_STAGE_COPY_EXCLUDED_SUFFIXES):
            ignored.add(name)
    return ignored


def _normalize_staging_path(
    live: Path,
    *,
    prefix: str = "staging",
    token: str | None = None,
) -> Path:
    """Idempotently resolve a single-level staging path under ``.fractalpus-plugin-state``."""
    parent = live.parent.resolve()
    parts = list(parent.parts)
    while parts and parts[-1] == PLUGIN_STATE_DIR_NAME:
        parts.pop()
    base_dir = Path(*parts) if parts else parent
    if base_dir.name.lower() == "plugins":
        base_dir = base_dir.parent
        parts = list(base_dir.parts)
        while parts and parts[-1] == PLUGIN_STATE_DIR_NAME:
            parts.pop()
        base_dir = Path(*parts) if parts else base_dir
    staged = resolve_clean_staging_dir(base_dir, prefix=prefix, nonce=token)
    staged.parent.mkdir(parents=True, exist_ok=True)
    return staged


def _fast_copy_stage_plugin(source: Path, staged: Path) -> tuple[bool, str, str]:
    """Copy ``source`` into ``staged`` using fast exclusions, validate manifest, and stamp hooks."""
    from fractalpus.commands.cli_cells._install_helpers import (
        _validate_staged_plugin_manifest,
        stamp_hooks_manifests_in_root,
    )

    shutil.copytree(source, staged, ignore=_stage_copy_ignore, dirs_exist_ok=True)
    manifest_ok, manifest_err = _validate_staged_plugin_manifest(staged, source)
    if not manifest_ok:
        return False, "error", manifest_err
    if (staged / "hooks.json").is_file() or (staged / ".codex" / "hooks.json").is_file():
        stamp_res = stamp_hooks_manifests_in_root(staged)
        if not stamp_res.get("ok"):
            return False, "error", str(stamp_res.get("error") or "failed to stamp hooks manifests")
    return True, "copy", f"copied {source} -> {staged}"


def _stage_plugin_upgrade(
    plugin_root: Path,
    live: Path,
    mode: str,
    install_target: Callable[..., tuple[bool, str, str]],
    *,
    recycle_stale_mcp: bool = False,
) -> tuple[bool, str, str]:
    """Use the durable installer on a private sibling, never on the live copy."""
    from fractalpus.commands.cli_cells._install_helpers import (
        _install_plugin_target,
        _is_managed_install_target,
        _remove_install_target,
        _rmtree_safe,
    )
    from fractalpus.hook_isolation_canary import run_hook_isolation_canary
    from fractalpus.plugin_recovery import activate_staged_plugin, backup_path, is_link

    # The installer's own overlap check now sees only the staging destination.
    source = plugin_root.resolve()
    backup = backup_path(live)
    if backup.exists() and not _is_managed_install_target(backup):
        raise OSError(f"refusing to replace unmanaged recovery directory: {backup}")
    for slot in (live.resolve(), backup.resolve()):
        if source.is_relative_to(slot) or slot.is_relative_to(source):
            raise OSError(f"plugin source root {source} overlaps install or recovery path {slot}")

    def verify(path: Path) -> bool:
        try:
            return run_hook_isolation_canary(path, isolated=True).get("ok") is True
        except Exception as exc:
            raise OSError(f"isolated hook canary failed at {path}: {type(exc).__name__}") from exc

    staged = _normalize_staging_path(live)
    if staged.exists() or is_link(staged):
        raise FileExistsError(f"refusing to reuse staging path: {staged}")
    try:
        if mode == "copy" and install_target is _install_plugin_target:
            ok, actual_mode, msg = _fast_copy_stage_plugin(source, staged)
        else:
            ok, actual_mode, msg = install_target(source, staged, mode, force=False)
        if not ok:
            return False, actual_mode, msg
        if not verify(staged):
            raise OSError("staged plugin failed isolated hook canary, activation aborted")
        if recycle_stale_mcp:
            try:
                from fractalpus.upgrade_cells.canary_rollback import (
                    recycle_stale_mcp_before_swap,
                )

                recycle_stale_mcp_before_swap(plugins_dir=live.parent)
            except (ImportError, OSError, subprocess.SubprocessError):
                pass
        activate_staged_plugin(staged, live, verify)
        return True, actual_mode, msg.replace(str(staged), str(live))
    finally:
        if is_link(staged):
            _remove_install_target(staged)
        elif staged.is_dir():
            _rmtree_safe(staged)


def _refresh_plugin_install(
    *,
    plugin_root: Path,
    plugins_dir: Path,
    mode: str,
    dry_run: bool,
    recycle_stale_mcp: bool = False,
) -> dict[str, Any]:
    """Refresh `<plugins_dir>/fractalpus` unless already a live link pointing at `plugin_root`."""
    cleanup_fn = _lazy_install_helper("_cleanup_stale_plugin_temp_dirs")
    detect_mode_fn = _lazy_install_helper("_detect_install_mode")
    read_link_fn = _lazy_install_helper("_read_link_target")
    is_managed_fn = _lazy_install_helper("_is_managed_install_target")
    same_path_fn = _lazy_install_helper("_same_path")
    install_target_fn = _lazy_install_helper("_install_plugin_target")
    marker_file = _lazy_install_helper("_INSTALL_MARKER_FILE", ".fractalpus-managed")
    get_ver_fn = _cli_attr("get_plugin_version", get_plugin_version)
    read_ver_fn = _cli_attr("_read_version_from_plugin_json", _read_version_from_plugin_json)

    if not dry_run:
        from fractalpus.plugin_recovery import evict_shadow_plugin_dirs

        evict_shadow_plugin_dirs(plugins_dir)
        if callable(cleanup_fn):
            cleanup_fn(plugins_dir)
    installed_path = plugins_dir / "fractalpus"
    mode_before = detect_mode_fn(installed_path) if callable(detect_mode_fn) else "not_installed"
    target_before = (
        read_link_fn(installed_path)
        if mode_before in ("junction", "symlink") and callable(read_link_fn)
        else None
    )
    upstream_version = get_ver_fn(plugin_root)
    version_before = read_ver_fn(installed_path) if mode_before != "not_installed" else None

    report: dict[str, Any] = {
        "status": "up_to_date",
        "changed": False,
        "dry_run": bool(dry_run),
        "plugin_root": str(plugin_root),
        "installed_path": str(installed_path),
        "requested_mode": mode,
        "install_mode_before": mode_before,
        "install_mode_after": mode_before,
        "install_target_before": target_before,
        "install_target_after": target_before,
        "version_before": version_before,
        "version_after": version_before,
        "reason": "",
    }

    if mode_before == "copy" and callable(is_managed_fn) and not is_managed_fn(installed_path):
        report["status"] = "error"
        report["changed"] = False
        report["reason"] = (
            f"refusing to replace unmanaged target (not a symlink/junction, missing valid "
            f"plugin.json with name='fractalpus', and missing {marker_file}): {installed_path}"
        )
        return report

    if mode_before in ("junction", "symlink") and target_before:
        target_path = Path(target_before)
        if not target_path.is_absolute():
            target_path = installed_path.parent / target_path
        is_same = (
            same_path_fn(target_path, plugin_root)
            if callable(same_path_fn)
            else target_path.resolve() == plugin_root.resolve()
        )
        if is_same and installed_path.exists():
            mode_matches = mode == "link" or mode == mode_before
            if mode_matches:
                report["status"] = "up_to_date"
                report["changed"] = False
                report["version_after"] = upstream_version
                report["reason"] = f"live {mode_before} already points to {plugin_root}"
                return report

    is_missing = mode_before == "not_installed"
    if mode_before == "copy":
        plan_reason = f"refresh copy install at {installed_path} using mode={mode}"
    elif is_missing:
        plan_reason = f"install plugin into {installed_path} using mode={mode}"
    else:
        plan_reason = (
            f"relink {mode_before} pointing to {target_before or '(unknown)'} "
            f"-> {plugin_root} using mode={mode}"
        )

    if dry_run:
        report["status"] = "planned_install" if is_missing else "planned_refresh"
        report["changed"] = True
        report["install_mode_after"] = mode
        report["install_target_after"] = str(plugin_root) if mode in ("link", "symlink", "junction") else None
        report["version_after"] = upstream_version
        report["reason"] = plan_reason
        if (mode_before == "copy" or mode == "copy") and installed_path.is_dir():
            try:
                from fractalpus.upgrade_cells.canary_rollback import prune_legacy_skills

                prune_rep = prune_legacy_skills(installed_path, dry_run=True)
                report["legacy_skills_pruned"] = prune_rep
                if prune_rep.get("pruned"):
                    report["skills_pruned"] = list(prune_rep["pruned"])
            except (ImportError, OSError, ValueError):
                pass
        return report

    if not callable(install_target_fn):
        report["status"] = "error"
        report["changed"] = False
        report["reason"] = "plugin install helper _install_plugin_target is unavailable"
        return report

    from fractalpus.plugin_recovery import plugin_lock

    try:
        plugins_dir.mkdir(parents=True, exist_ok=True)
        with plugin_lock(installed_path):
            if detect_mode_fn(installed_path) != mode_before:
                raise OSError("plugin install mode changed during upgrade; retry")
            if mode_before == "copy" or (is_missing and mode == "copy"):
                if not is_missing and not is_managed_fn(installed_path):
                    raise OSError(f"refusing to replace unmanaged target: {installed_path}")
                if recycle_stale_mcp:
                    try:
                        from fractalpus.upgrade_cells.canary_rollback import (
                            recycle_stale_mcp_before_swap,
                        )

                        report["mcp_recycled"] = recycle_stale_mcp_before_swap(
                            plugins_dir=plugins_dir,
                        )
                    except (ImportError, OSError, subprocess.SubprocessError) as exc:
                        report["mcp_recycled"] = {"ok": False, "error": str(exc)}
                ok, actual_mode, msg = _stage_plugin_upgrade(
                    plugin_root, installed_path, mode, install_target_fn
                )
            else:
                # Retain the installer's no-follow semantics for development links.
                ok, actual_mode, msg = install_target_fn(plugin_root, installed_path, mode, force=True)
    except (OSError, subprocess.SubprocessError) as exc:
        report.update(status="error", reason=f"plugin activation failed: {exc}")
        return report
    if not ok:
        report["status"] = "error"
        report["changed"] = False
        report["reason"] = msg
        return report

    target_after = (
        read_link_fn(installed_path)
        if actual_mode in ("junction", "symlink") and callable(read_link_fn)
        else None
    )
    report["status"] = "installed" if is_missing else "refreshed"
    report["changed"] = True
    report["install_mode_after"] = actual_mode
    report["install_target_after"] = target_after
    report["version_after"] = read_ver_fn(installed_path) or upstream_version
    if mode_before == "copy" and actual_mode == "copy":
        report["reason"] = f"refreshed copy install from {plugin_root}"
    else:
        report["reason"] = msg
    if mode_before == "copy" or actual_mode == "copy":
        try:
            from fractalpus.upgrade_cells.canary_rollback import prune_legacy_skills

            prune_rep = prune_legacy_skills(installed_path, dry_run=False)
            report["legacy_skills_pruned"] = prune_rep
            if prune_rep.get("pruned"):
                report["skills_pruned"] = list(prune_rep["pruned"])
        except (ImportError, OSError, ValueError):
            pass
    return report


def _run_doctor_subprocess(
    repo_dir: Path,
    plugins_dir: Path,
    *,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Run `fractalpus doctor --json` in a fresh Python subprocess so metadata caches are unpolluted."""
    subproc = _cli_attr("subprocess", subprocess)
    cmd = [
        sys.executable,
        str(_cli_entrypoint_path()),
        "doctor",
        "--repo",
        str(repo_dir),
        "--plugins-dir",
        str(plugins_dir),
        "--json",
    ]
    try:
        proc = subproc.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "checks": [{"name": "doctor_subprocess", "status": "fail", "detail": str(exc)}],
        }
    stdout = (proc.stdout or "").strip()
    if not stdout:
        detail = (proc.stderr or "").strip() or f"empty stdout (rc={proc.returncode})"
        return {
            "ok": False,
            "checks": [{"name": "doctor_subprocess", "status": "fail", "detail": detail}],
        }
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "checks": [
                {
                    "name": "doctor_subprocess",
                    "status": "fail",
                    "detail": f"invalid JSON from doctor subprocess (rc={proc.returncode}): {exc}",
                }
            ],
        }
    if not isinstance(payload, dict):
        return {
            "ok": False,
            "checks": [
                {
                    "name": "doctor_subprocess",
                    "status": "fail",
                    "detail": f"unexpected JSON payload type from doctor subprocess: {type(payload).__name__}",
                }
            ],
        }
    return payload


def _resolve_upgrade_mode(
    requested_mode: str | None,
    *,
    plugin_root: Path,
    from_github: bool,
    existing_mode: str | None = None,
) -> str:
    if requested_mode is not None:
        return requested_mode
    if existing_mode == "copy":
        return "copy"
    if from_github and plugin_root.name == "_plugin_root":
        return "copy"
    return "link"


def _migration_report_has_error(mig_report: dict[str, Any] | None) -> bool:
    """Return True if a migrations.run_repo_upgrade report indicates an error."""
    if not isinstance(mig_report, dict):
        return False
    if mig_report.get("status") == "error":
        return True
    cfg_rep = mig_report.get("config")
    if isinstance(cfg_rep, dict) and cfg_rep.get("status") == "error":
        return True
    agents_rep = mig_report.get("agents_md")
    return bool(isinstance(agents_rep, dict) and agents_rep.get("status") == "error")


def _read_repo_schema_version(repo_dir: Path) -> str:
    """Read schema_version from .ops/fractalpus.json (default '1.0')."""
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            data = _read_json(cfg_path)
            sv = str(data.get("schema_version") or "").strip()
            if sv:
                return sv
        except (OSError, ValueError, TypeError):
            return "1.0"


def _sync_repo_lockfile(
    repo_dir: Path,
    plugin_root: Path,
    *,
    extra_fields: dict[str, Any] | None = None,
) -> tuple[Path, bool]:
    """Atomically write/update .ops/fractalpus.lock.json when semantic fields change.

    Returns ``(lock_path, written)``.
    """
    lock_path = repo_dir / ".ops" / "fractalpus.lock.json"
    existing: dict[str, Any] = {}
    existing_valid = False
    if lock_path.is_file():
        try:
            loaded = _read_json(lock_path)
            if isinstance(loaded, dict):
                existing = loaded
                existing_valid = True
        except (OSError, ValueError, TypeError):
            existing = {}
            existing_valid = False
    payload = dict(existing)
    if extra_fields:
        for key, value in extra_fields.items():
            if key != "updated_utc":
                payload[key] = value
    payload["schema_version"] = _read_repo_schema_version(repo_dir)
    installed_version = _cli_attr("get_plugin_version", get_plugin_version)(plugin_root)
    payload["installed_version"] = installed_version
    for legacy_key in ("version", "plugin_version", "fractalpus_version"):
        if legacy_key in payload:
            payload[legacy_key] = installed_version
    if extra_fields:
        if "ref" in extra_fields and str(extra_fields.get("ref") or "").strip():
            payload["ref"] = str(extra_fields["ref"]).strip()
        if "package_spec" in extra_fields and str(extra_fields.get("package_spec") or "").strip():
            payload["package_spec"] = str(extra_fields["package_spec"]).strip()
    if existing_valid:
        semantic_existing = {k: v for k, v in existing.items() if k != "updated_utc"}
        semantic_next = {k: v for k, v in payload.items() if k != "updated_utc"}
        if semantic_existing == semantic_next:
            return lock_path, False
    if extra_fields and "updated_utc" in extra_fields:
        payload["updated_utc"] = extra_fields["updated_utc"]
    else:
        payload["updated_utc"] = (
            _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        )
    _atomic_write_json(lock_path, payload)
    return lock_path, True


def _try_prune_cards() -> dict[str, Any] | None:
    """Invoke org_bus.prune_cards (if available) to backfill retired shift cards."""
    org_bus_mod = _cli_attr("_load_script_module", _load_script_module)("org_bus")
    if org_bus_mod is None:
        return None
    fn = getattr(org_bus_mod, "prune_cards", None)
    if not callable(fn):
        fn = getattr(org_bus_mod, "prune-cards", None)
    if not callable(fn):
        return None
    try:
        res = fn()
        return res if isinstance(res, dict) else {"ok": True, "result": res}
    except (OSError, ValueError, RuntimeError):
        return None


def _collect_modified_files(
    mig_report: dict[str, Any] | None,
    *,
    lockfile_written: bool = False,
) -> list[str]:
    """Return crisp list of repo-relative files modified by upgrade."""
    modified: list[str] = []
    if isinstance(mig_report, dict):
        cfg_rep = mig_report.get("config")
        if isinstance(cfg_rep, dict) and cfg_rep.get("changed"):
            modified.append(".ops/fractalpus.json")
        if lockfile_written:
            modified.append(".ops/fractalpus.lock.json")
        agents_rep = mig_report.get("agents_md")
        if isinstance(agents_rep, dict) and agents_rep.get("changed"):
            modified.append("AGENTS.md")
    elif lockfile_written:
        modified.append(".ops/fractalpus.lock.json")
    return modified


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "MIGRATION_NOTE_V1_2",
    "_refresh_plugin_install",
    "_run_doctor_subprocess",
    "_resolve_upgrade_mode",
    "_migration_report_has_error",
    "_read_repo_schema_version",
    "_sync_repo_lockfile",
    "_try_prune_cards",
    "_collect_modified_files",
)
