"""Receipt & post-heal verification orchestration cell for ``dirty_install_healer`` (#9938).

Handles:
- ``heal_dirty_install`` end-to-end orchestration with structured receipts and doctor checks.
- ``run_zero_touch_convergence_cycle`` idempotent eviction & sweep pass.
- ``verify_dirty_install_heal_parity`` delegation with SHA-384 receipt generation.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.healer_cells import get_facade


def _ok_interpreter_exes(probe: Any) -> set[str]:
    ok_set: set[str] = set()
    if isinstance(probe, dict):
        for exe_key, entry in probe.items():
            if not isinstance(entry, dict) or not entry.get("ok"):
                continue
            exe = str(entry.get("python") or entry.get("executable") or exe_key or "").strip()
            if exe:
                ok_set.add(exe)
    elif isinstance(probe, list):
        for entry in probe:
            if not isinstance(entry, dict) or not entry.get("ok"):
                continue
            exe = str(entry.get("python") or entry.get("executable") or "").strip()
            if exe:
                ok_set.add(exe)
    return ok_set


def _extract_interpreter_versions(probe: Any) -> dict[str, str]:
    interpreter_versions: dict[str, str] = {}
    if isinstance(probe, dict):
        for exe_key, entry in probe.items():
            if not isinstance(entry, dict):
                continue
            exe = str(entry.get("python") or entry.get("executable") or exe_key or "").strip()
            ver = str(entry.get("version") or "").strip()
            if exe and ver:
                interpreter_versions[exe] = ver
    elif isinstance(probe, list):
        for entry in probe:
            if not isinstance(entry, dict):
                continue
            exe = str(entry.get("python") or entry.get("executable") or "").strip()
            ver = str(entry.get("version") or "").strip()
            if exe and ver:
                interpreter_versions[exe] = ver
    return interpreter_versions


def _locked_busy_result(
    *,
    dry_run: bool,
    resolved_repo: Path,
    resolved_plugins: Path,
    errors: list[str],
    mcp_result: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ok": False,
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "errors": errors,
        "dirty_states": {
            "before": {
                "ok": False,
                "broken_wheels": [],
                "editable_shadows": [],
                "stale_binaries": [],
                "issues": [],
            },
            "after": {
                "ok": False,
                "broken_wheels": [],
                "editable_shadows": [],
                "stale_binaries": [],
                "issues": [],
            },
            "repaired": [],
        },
        "split_brain": {
            "ok": False,
            "dry_run": bool(dry_run),
            "pythons": [],
            "site_packages_dirs": [],
            "authoritative_version": "",
            "conflicts": [],
            "debris": [],
            "removed": [],
            "skipped_missing": [],
            "failures": [],
        },
        "mcp_processes": mcp_result,
        "lockfile": {"ok": True, "present": False, "drifted": False, "updated": False},
        "hooks": {"ok": True, "present": False, "needs_repair": False, "repaired": False},
        "shadow_eviction": {
            "ok": True,
            "degraded": False,
            "dry_run": bool(dry_run),
            "evicted": [],
            "planned": [],
            "skipped_missing": [],
            "deferred": [],
        },
        "stale_egg_info": {
            "ok": True,
            "degraded": False,
            "dry_run": bool(dry_run),
            "repo_root": str(resolved_repo),
            "planned": [],
            "evicted": [],
            "skipped_tracked": [],
            "skipped_symlinks": [],
            "skipped_outside": [],
            "skipped_unverified": [],
            "skipped_missing": [],
            "failed": [],
        },
        "hollow_namespaces": {
            "ok": True,
            "healed": False,
            "dry_run": bool(dry_run),
            "probed": [],
            "hollow_detected": [],
            "quarantined": [],
            "skipped_real": [],
            "errors": [],
        },
        "doctor": None,
    }


def _run_post_heal_doctor(
    *,
    resolved_repo: Path,
    resolved_plugins: Path,
    dry_run: bool,
    errors: list[str],
) -> dict[str, Any]:
    if dry_run:
        return {
            "ok": True,
            "status": "skipped",
            "skipped": "dry_run_skip_executable_hooks",
            "exit_code": 0,
            "summary": {},
            "counts": None,
            "checks_count": 0,
        }
    try:
        from fractalpus.doctor import run_doctor

        doc = run_doctor(
            repo_root=resolved_repo,
            plugins_dir=resolved_plugins,
            fix=False,
        )
        checks = doc.get("checks") if isinstance(doc, dict) else []
        return {
            "ok": bool(doc.get("ok", False)) if isinstance(doc, dict) else False,
            "status": str(doc.get("status", "")) if isinstance(doc, dict) else "",
            "exit_code": doc.get("exit_code") if isinstance(doc, dict) else None,
            "summary": doc.get("summary") if isinstance(doc, dict) else None,
            "counts": doc.get("counts") if isinstance(doc, dict) else None,
            "checks_count": len(checks) if isinstance(checks, list) else 0,
        }
    except Exception as exc:  # noqa: BLE001 - doctor verification must record any failure in receipt
        summary = str(exc) or type(exc).__name__
        errors.append(f"doctor_check_failed:{summary}")
        return {
            "ok": False,
            "status": "error",
            "exit_code": 1,
            "summary": summary,
            "counts": None,
            "checks_count": 0,
        }


def heal_dirty_install(
    *,
    repo_root: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    home_dir: Path | str | None = None,
    dry_run: bool = False,
    site_packages_dirs: list[Path | str] | None = None,
    bin_dirs: list[Path | str] | None = None,
    receipt_path: Path | str | None = None,
    python_prober: Callable[[str | Path], dict[str, Any]] | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    process_killer: Callable[[int], bool] | None = None,
    run_doctor_check: bool = True,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    auto_recycle_mcp_on_lock: bool = True,
    hook_canary_runner: Callable[[Path], dict[str, Any]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Run all self-healing steps for a dirty Fractalpus install."""
    facade = get_facade()
    resolved_home = Path(home_dir).expanduser().resolve() if home_dir else Path.home()
    resolved_repo = Path(repo_root).expanduser().resolve() if repo_root else Path.cwd().resolve()
    resolved_plugins = (
        Path(plugins_dir).expanduser().resolve()
        if plugins_dir
        else (resolved_home / ".gemini" / "config" / "plugins")
    )
    errors: list[str] = []

    # 1. MCP stale PID detection (before site-packages removal so lock callback can recycle)
    receipt_for_mcp: dict[str, Any] | None = None
    try:
        receipt_for_mcp = facade.read_activation_receipt(
            repo_root=resolved_repo,
            plugins_dir=resolved_plugins,
        )
    except (OSError, ValueError, TypeError, RuntimeError):
        receipt_for_mcp = None
    activated_utc = (
        str(receipt_for_mcp.get("activated_utc") or "").strip()
        if isinstance(receipt_for_mcp, dict)
        else ""
    )

    discovered_sp_dirs = facade._discover_site_packages_dirs(
        site_packages_dirs,
        plugins_dir=resolved_plugins,
        home_dir=resolved_home if home_dir is not None else None,
        repo_root=resolved_repo,
    )
    stale_mcp_entries, mcp_list_error = facade._list_stale_mcp_daemon_pids(
        process_lister=process_lister,
        activated_utc=activated_utc,
        repo_root=resolved_repo,
        plugins_dir=resolved_plugins,
        site_packages_dirs=discovered_sp_dirs,
    )
    candidate_pids = [entry["pid"] for entry in stale_mcp_entries]
    mcp_result: dict[str, Any] = {
        "ok": mcp_list_error is None,
        "dry_run": bool(dry_run),
        "candidate_pids": candidate_pids,
        "recycled_pids": [],
        "failed_pids": [],
    }
    if mcp_list_error is not None:
        mcp_result["error"] = mcp_list_error
        errors.append(f"mcp_list_failed:{mcp_list_error}")
    recycled_for_lock = False

    def _recycle_once(_exc: BaseException) -> None:
        nonlocal recycled_for_lock, mcp_result
        if dry_run or not auto_recycle_mcp_on_lock or recycled_for_lock or not stale_mcp_entries:
            return
        recycled_for_lock = True
        mcp_result = facade.recycle_mcp_pids(
            stale_mcp_entries,
            dry_run=False,
            process_killer=process_killer,
            process_lister=process_lister,
        )

    lock_cm: contextlib.AbstractContextManager[tuple[bool, Path | None, str | None]]
    if dry_run:
        lock_cm = contextlib.nullcontext((True, None, None))
    else:
        lock_cm = facade._healer_upgrade_lock()

    with lock_cm as (lock_acquired, _lock_path, lock_error):
        if not lock_acquired:
            errors.append(lock_error or "upgrade_lock_busy")
            return _locked_busy_result(
                dry_run=dry_run,
                resolved_repo=resolved_repo,
                resolved_plugins=resolved_plugins,
                errors=errors,
                mcp_result=mcp_result,
            )

        # 2. Split-brain multi-Python & site-packages conflict/debris scan + repair
        pythons_probe = facade.probe_all_local_pythons(
            repo_root=resolved_repo,
            prober=python_prober,
        )
        baseline_ok_exes = _ok_interpreter_exes(pythons_probe)
        auth_version = facade._read_authoritative_version(resolved_repo)
        effective_sp_dirs = facade._discover_site_packages_dirs(
            site_packages_dirs,
            plugins_dir=resolved_plugins,
            home_dir=resolved_home if home_dir is not None else None,
            repo_root=resolved_repo,
        )
        dirty_states_before = facade.detect_dirty_install_states(
            site_packages_dirs=effective_sp_dirs,
            bin_dirs=bin_dirs,
            plugins_dir=resolved_plugins,
        )
        repaired_dirty_states: list[dict[str, Any]] = []
        if not dry_run:
            dirty_targets = (
                list(dirty_states_before["broken_wheels"])
                + list(dirty_states_before["editable_shadows"])
                + list(dirty_states_before["stale_binaries"])
            )
            for item in dirty_targets:
                res = facade.remove_path_resilient(
                    item["path"],
                    max_retries=max_retries,
                    retry_delay_s=retry_delay_s,
                    remove_fn=remove_fn,
                )
                repaired_dirty_states.append(res)
                if not res.get("ok"):
                    errors.append(
                        f"dirty_state_remove_failed:{item['path']}:{res.get('error', '')}"
                    )
            dirty_states_after = facade.detect_dirty_install_states(
                site_packages_dirs=effective_sp_dirs,
                bin_dirs=bin_dirs,
                plugins_dir=resolved_plugins,
            )
        else:
            dirty_states_after = dirty_states_before

        sp_scan = facade.scan_site_packages_conflicts(
            site_packages_dirs=effective_sp_dirs,
            authoritative_version=auth_version,
            plugins_dir=resolved_plugins,
        )
        removed: list[dict[str, Any]] = []
        skipped_missing: list[dict[str, Any]] = []
        remove_failures: list[dict[str, Any]] = []

        if not dry_run:
            targets = list(sp_scan["conflicts"]) + list(sp_scan["debris"])
            for item in targets:
                res = facade.remove_path_resilient(
                    item["path"],
                    max_retries=max_retries,
                    retry_delay_s=retry_delay_s,
                    remove_fn=remove_fn,
                    on_lock_callback=_recycle_once if auto_recycle_mcp_on_lock else None,
                )
                if res.get("already_missing"):
                    skipped_missing.append(res)
                elif res.get("removed"):
                    removed.append(res)
                elif not res.get("ok"):
                    remove_failures.append(res)
                    errors.append(
                        f"site_packages_remove_failed:{item['path']}:{res.get('error', '')}"
                    )

        regressed_exes: list[str] = []
        if not dry_run and removed:
            pythons_probe = facade.probe_all_local_pythons(
                repo_root=resolved_repo,
                prober=python_prober,
            )
            post_ok_exes = _ok_interpreter_exes(pythons_probe)
            regressed_exes = sorted(baseline_ok_exes - post_ok_exes)
            for reg_exe in regressed_exes:
                errors.append(f"interpreter_regressed:{reg_exe}")

        interpreter_versions = _extract_interpreter_versions(pythons_probe)
        distinct_versions = sorted(set(interpreter_versions.values()))
        version_mismatch = len(distinct_versions) > 1
        if version_mismatch:
            errors.append(f"python_version_mismatch:{','.join(distinct_versions)}")

        split_brain_result: dict[str, Any] = {
            "ok": len(remove_failures) == 0 and not version_mismatch and not regressed_exes,
            "dry_run": bool(dry_run),
            "pythons": pythons_probe,
            "interpreter_versions": interpreter_versions,
            "version_mismatch": version_mismatch,
            "regressed_interpreters": regressed_exes,
            "site_packages_dirs": sp_scan["site_packages_dirs"],
            "authoritative_version": auth_version,
            "conflicts": sp_scan["conflicts"],
            "debris": sp_scan["debris"],
            "removed": removed,
            "skipped_missing": skipped_missing,
            "failures": remove_failures,
        }

        # If not dry_run and we still have stale MCP PIDs that weren't recycled during a lock event,
        # recycle them now.
        if not dry_run and stale_mcp_entries and not recycled_for_lock:
            mcp_result = facade.recycle_mcp_pids(
                stale_mcp_entries,
                dry_run=False,
                process_killer=process_killer,
                process_lister=process_lister,
            )
        if not mcp_result.get("ok", True) and mcp_list_error is None:
            errors.append(f"mcp_recycle_failed:{mcp_result.get('failed_pids')}")

        # 3. Reconcile .ops/fractalpus.lock.json
        lockfile_result = facade.reconcile_ops_lockfile(
            resolved_repo,
            dry_run=dry_run,
            plugins_dir=resolved_plugins,
        )
        if not lockfile_result.get("ok", True):
            errors.append(f"lockfile_reconcile_failed:{lockfile_result.get('error', '')}")

        # 4. Repair hooks.json bare python/python3 commands
        hooks_result = facade.repair_hooks_json(
            resolved_plugins,
            dry_run=dry_run,
            hook_canary_runner=hook_canary_runner,
        )
        if not hooks_result.get("ok", True):
            errors.append(f"hooks_repair_failed:{hooks_result.get('error', '')}")

        # 5. Resilient shadow plugin eviction
        shadow_result = facade.evict_shadow_plugin_dirs_resilient(
            resolved_plugins,
            dry_run=dry_run,
            max_attempts=max_retries,
            retry_delay_s=retry_delay_s,
            move_fn=move_fn,
        )
        if not shadow_result.get("ok", True):
            errors.append(f"shadow_eviction_failed:{shadow_result.get('error', '')}")

        # 5b. Stale untracked *.egg-info directory eviction (UD-3)
        egg_info_result = facade.evict_stale_untracked_egg_info_dirs(
            resolved_repo,
            dry_run=dry_run,
            max_retries=max_retries,
            retry_delay_s=retry_delay_s,
            remove_fn=remove_fn,
        )
        if not egg_info_result.get("ok", True):
            errors.append(f"stale_egg_info_eviction_failed:{len(egg_info_result.get('failed', []))}")

        # 5c. Hollow PEP-420 namespace detection & safe quarantine (#8499)
        hollow_ns_result = facade.heal_hollow_namespaces(
            site_packages_dirs=effective_sp_dirs if site_packages_dirs is not None else None,
            plugins_dir=resolved_plugins,
            dry_run=dry_run,
            move_fn=move_fn,
        )
        if not hollow_ns_result.get("ok", True):
            errors.append(
                f"hollow_namespace_heal_failed:{len(hollow_ns_result.get('errors', []))}"
            )

    # 6. Post-heal doctor verification (skipped in dry-run to avoid running executable hooks).
    doctor_summary: dict[str, Any] | None = None
    if run_doctor_check:
        doctor_summary = _run_post_heal_doctor(
            resolved_repo=resolved_repo,
            resolved_plugins=resolved_plugins,
            dry_run=dry_run,
            errors=errors,
        )

    ok = (
        len(errors) == 0
        and split_brain_result["ok"]
        and mcp_result["ok"]
        and lockfile_result["ok"]
        and hooks_result["ok"]
        and shadow_result["ok"]
        and egg_info_result["ok"]
        and hollow_ns_result["ok"]
        and (True if doctor_summary is None else doctor_summary["ok"])
    )

    result: dict[str, Any] = {
        "ok": bool(ok),
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "errors": errors,
        "dirty_states": {
            "before": dirty_states_before,
            "after": dirty_states_after,
            "repaired": repaired_dirty_states,
        },
        "split_brain": split_brain_result,
        "mcp_processes": mcp_result,
        "lockfile": lockfile_result,
        "hooks": hooks_result,
        "shadow_eviction": shadow_result,
        "stale_egg_info": egg_info_result,
        "hollow_namespaces": hollow_ns_result,
        "doctor": doctor_summary,
    }
    if receipt_path is not None:
        from fractalpus.upgrade_cells.canary_rollback import write_upgrade_receipt

        receipt = write_upgrade_receipt(
            receipt_path,
            {
                "event": "dirty_install_heal",
                "timestamp_utc": facade._utc_now_iso(),
                "ok": bool(ok),
                "dry_run": bool(dry_run),
                "repo_root": str(resolved_repo),
                "plugins_dir": str(resolved_plugins),
                "errors": list(errors),
                "dirty_states_before_ok": bool(dirty_states_before["ok"]),
                "dirty_states_after_ok": bool(dirty_states_after["ok"]),
            },
        )
        result["receipt"] = receipt
    return result


def run_zero_touch_convergence_cycle(
    repo_root: Path | str,
    plugins_dir: Path | str,
    *,
    dry_run: bool = False,
    max_retries: int = 3,
    retry_delay_s: float = 0.05,
    move_fn: Callable[[Path, Path], Any] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Run a deterministic, idempotent zero-touch eviction & sweep convergence pass.

    Combines shadow plugin eviction, stale untracked ``*.egg-info`` eviction,
    and stale ``~*`` temp directory sweeping without modifying unrelated files
    or requiring interactive input.
    """
    facade = get_facade()
    resolved_repo = Path(repo_root)
    resolved_plugins = Path(plugins_dir)
    errors: list[str] = []

    shadow_res = facade.evict_shadow_plugin_dirs_resilient(
        resolved_plugins,
        dry_run=dry_run,
        max_attempts=max_retries,
        retry_delay_s=retry_delay_s,
        move_fn=move_fn,
    )
    if not shadow_res.get("ok", True):
        errors.append(f"shadow_eviction_failed:{shadow_res.get('error', '')}")

    egg_res = facade.evict_stale_untracked_egg_info_dirs(
        resolved_repo,
        dry_run=dry_run,
        max_retries=max_retries,
        retry_delay_s=retry_delay_s,
        remove_fn=remove_fn,
    )
    if not egg_res.get("ok", True):
        errors.append(f"stale_egg_info_eviction_failed:{len(egg_res.get('failed', []))}")

    live_plugin = resolved_plugins / "fractalpus"
    tilde_res = facade.sweep_stale_tilde_temp_dirs(
        live_plugin,
        dry_run=dry_run,
        max_retries=max_retries,
        retry_delay_s=retry_delay_s,
        remove_fn=remove_fn,
    )
    if not tilde_res.get("ok", True):
        errors.append(f"tilde_sweep_failed:{tilde_res.get('failed_count', 0)}")

    ok = (
        len(errors) == 0
        and bool(shadow_res.get("ok", False))
        and bool(egg_res.get("ok", False))
        and bool(tilde_res.get("ok", False))
    )
    converged = (
        ok
        and not bool(shadow_res.get("deferred"))
        and not bool(egg_res.get("failed"))
        and not bool(tilde_res.get("failed"))
    )
    return {
        "ok": ok,
        "converged": converged,
        "dry_run": bool(dry_run),
        "repo_root": str(resolved_repo),
        "plugins_dir": str(resolved_plugins),
        "shadow_eviction": shadow_res,
        "stale_egg_info": egg_res,
        "tilde_sweep": tilde_res,
        "errors": errors,
    }


def verify_dirty_install_heal_parity(
    *,
    repo_root: Path | str,
    site_packages_dirs: list[Path | str],
    plugins_dir: Path | str | None = None,
    authoritative_version: str = "",
    run_doctor_check: bool = False,
    receipt_path: Path | str | None = None,
    timestamp_utc: str | None = None,
    process_lister: Callable[[], list[dict[str, Any]]] | None = None,
    remove_fn: Callable[[Path], Any] | None = None,
    move_fn: Callable[[Path, Path], Any] | None = None,
) -> dict[str, Any]:
    """Run ``heal_dirty_install`` and verify parity with a SHA-384 receipt."""
    from fractalpus.upgrade_cells.dirty_install_heal_parity_verifier import (
        run_and_verify_dirty_install_heal,
    )

    return run_and_verify_dirty_install_heal(
        repo_root=repo_root,
        site_packages_dirs=site_packages_dirs,
        plugins_dir=plugins_dir,
        authoritative_version=authoritative_version,
        run_doctor_check=run_doctor_check,
        receipt_path=receipt_path,
        timestamp_utc=timestamp_utc,
        process_lister=process_lister,
        remove_fn=remove_fn,
        move_fn=move_fn,
    )


__all__ = [
    "heal_dirty_install",
    "run_zero_touch_convergence_cycle",
    "verify_dirty_install_heal_parity",
]
