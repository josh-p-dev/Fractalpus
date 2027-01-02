"""Recovery policy cell: hook healing watchdog, self re-exec, self-upgrade, and restart reviver.

Extracted from ``fractalpus.autopilot.daemon_supervisor`` (SING-37A, #9931).
All patchable collaborators are resolved dynamically via ``get_facade()``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.autopilot.supervisor_cells import get_facade


def check_and_heal_plugin_hooks(
    sup: Any,
    installed_plugin_dir: Path | str | None = None,
    *,
    lock_timeout_s: float = 0.0,
) -> dict[str, Any]:
    """Restore a verified copy only on an explicit denial of a benign tool call."""
    ds = get_facade()
    event: dict[str, Any] = {"ts_utc": ds._utc_iso(sup._clock()), "pid": ds.os.getpid()}
    try:
        live = (
            Path(installed_plugin_dir).expanduser()
            if installed_plugin_dir is not None
            else Path.home() / ".gemini" / "config" / "plugins" / "fractalpus"
        )
        if not live.is_dir() or ds.is_link(live):
            result_skipped = {"status": "skipped"}
            sup._last_hook_watchdog_event = dict(result_skipped)
            return result_skipped
        event["plugin"] = str(live)

        state_dir = ds.plugin_state_dir(live.parent)
        lock_name = (
            "activation.lock"
            if live.name.lower() == "fractalpus"
            else f"{live.name}.activation.lock"
        )
        lock_path = state_dir / lock_name
        if lock_path.is_file():
            try:
                with lock_path.open("r+b") as probe_fh:
                    probe_fd = probe_fh.fileno()
                    if ds.os.name == "nt":
                        import msvcrt

                        probe_fh.seek(0)
                        msvcrt.locking(probe_fd, msvcrt.LK_NBLCK, 1)
                        probe_fh.seek(0)
                        msvcrt.locking(probe_fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        fcntl.flock(probe_fd, fcntl.LOCK_UN)
            except OSError:
                meta_path = state_dir / f"{lock_name}.meta"
                holder = "unknown"
                try:
                    if meta_path.is_file():
                        holder = (
                            meta_path.read_text(encoding="utf-8", errors="replace").strip()
                            or "unknown"
                        )
                except OSError:
                    pass
                detail = (
                    f"plugin activation lock unavailable for {live} (held by {holder}), retry later"
                )
                event.update(
                    status="yielded_to_upgrade_lock",
                    reason="plugin_activation_lock_held",
                    lock_holder_detail=detail,
                )
                sup._last_hook_watchdog_event = dict(event)
                return event

        result = ds.run_hook_isolation_canary(live, isolated=True)
        if result["ok"]:
            result_healthy = {"status": "healthy"}
            sup._last_hook_watchdog_event = dict(result_healthy)
            return result_healthy
        failed = [p for p in result["probes"] if not p["ok"]]
        event["failed_probes"] = [p["name"] for p in failed]
        event["blocked_benign"] = [
            p["name"]
            for p in failed
            if p["name"] in ("benign_command", "benign_edit") and p["blocked"] is True
        ]
        backup = ds.backup_path(live)
        if not event["blocked_benign"]:
            event["status"] = "not_bricked"
        elif not backup.is_dir() or ds.is_link(backup):
            event["status"] = "no_backup"
        else:
            guard_key = str(live.resolve())
            acquired_guard = False
            with ds._HOOK_HEAL_IN_PROGRESS_LOCK:
                if guard_key not in ds._HOOK_HEAL_IN_PROGRESS:
                    ds._HOOK_HEAL_IN_PROGRESS.add(guard_key)
                    acquired_guard = True
            if not acquired_guard:
                event.update(
                    status="yielded_to_upgrade_lock",
                    reason="same_process_reentrant_guard",
                )
                sup._last_hook_watchdog_event = dict(event)
                return event
            try:
                bounded_timeout = min(max(0.0, float(lock_timeout_s)), 5.0)
                with ds.plugin_lock(
                    live,
                    timeout_s=bounded_timeout,
                    holder_caller="daemon_supervisor:check_and_heal_plugin_hooks",
                ):
                    if not live.is_dir() or ds.is_link(live):
                        result_skipped = {"status": "skipped"}
                        sup._last_hook_watchdog_event = dict(result_skipped)
                        return result_skipped
                    recheck = ds.run_hook_isolation_canary(live, isolated=True)
                    if recheck["ok"]:
                        result_healthy = {"status": "healthy"}
                        sup._last_hook_watchdog_event = dict(result_healthy)
                        return result_healthy
                    if not backup.is_dir() or ds.is_link(backup):
                        event["status"] = "no_backup"
                    else:
                        event["backup"] = str(backup)
                        checked = ds.run_hook_isolation_canary(backup, isolated=True)
                        event["backup_verified"] = checked["ok"] is True
                        if event["backup_verified"]:
                            event["quarantine"] = str(ds.quarantine_and_restore(live, backup))
                            event["status"] = "rolled_back"
                        else:
                            event["status"] = "backup_failed"
            finally:
                with ds._HOOK_HEAL_IN_PROGRESS_LOCK:
                    ds._HOOK_HEAL_IN_PROGRESS.discard(guard_key)
    except OSError as exc:
        if "plugin activation lock unavailable" in str(exc).lower():
            event.update(
                status="yielded_to_upgrade_lock",
                reason="plugin_activation_lock_held",
                lock_holder_detail=str(exc),
            )
            sup._last_hook_watchdog_event = dict(event)
            return event
        event.update(status="error", error=f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 - fail-open watchdog boundary
        event.update(status="error", error=f"{type(exc).__name__}: {exc}")

    sup._last_hook_watchdog_event = dict(event)
    path = sup.repo_dir / ".ops" / "hook_watchdog_events.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError as exc:
        event["receipt_error"] = str(exc)
        logging.getLogger(__name__).warning("Hook watchdog receipt failed: %s", event)
    return event


def schedule_hook_watchdog(sup: Any, now_ts: float) -> None:
    """Keep isolated subprocesses off the tick path and never queue overlapping probes."""
    if now_ts < sup._next_hook_check or (sup._hook_watchdog and sup._hook_watchdog.is_alive()):
        return
    sup._next_hook_check = now_ts + 60.0
    sup._hook_watchdog = threading.Thread(
        target=sup.check_and_heal_plugin_hooks, name="hook-watchdog", daemon=False
    )
    try:
        sup._hook_watchdog.start()
    except RuntimeError:
        logging.getLogger(__name__).exception("Could not start hook watchdog")


def ack_serving_generation(
    sup: Any,
    *,
    loaded_generation: int | str | None = None,
    loaded_generation_sha256: str = "",
    commit_sha: str = "",
    native_binary_sha256: str = "",
    wheel_sha256: str = "",
    version: str = "",
    serving_pid: int | None = None,
    resolve_git_sha: bool = True,
) -> dict[str, Any]:
    """Stamp this serving daemon's PID and loaded generation into live_state."""
    ds = get_facade()
    epoch_data = ds.read_upgrade_epoch(sup.repo_dir) or {}
    live_data = ds.read_mcp_server_live(sup.repo_dir) or {}
    gen = (
        loaded_generation
        if loaded_generation is not None
        else (
            epoch_data.get("upgrade_epoch")
            or live_data.get("pending_generation")
            or live_data.get("upgrade_epoch")
            or 1
        )
    )
    resolved_commit = (
        str(commit_sha or "").strip()
        or str(epoch_data.get("commit_sha") or "").strip()
        or (
            ds.resolve_head_commit_sha(sup.repo_dir)
            if resolve_git_sha and (sup.repo_dir / ".git").exists()
            else ""
        )
    )
    resolved_version = (
        str(version or "").strip()
        or sup._resolve_current_package_version()
        or str(epoch_data.get("version") or "").strip()
    )
    digest = (
        str(loaded_generation_sha256 or "").strip().lower()
        or str(epoch_data.get("upgrade_epoch_sha256") or "").strip().lower()
        or str(live_data.get("pending_upgrade_epoch_sha256") or "").strip().lower()
        or str(live_data.get("upgrade_epoch_sha256") or "").strip().lower()
    )
    if not digest:
        fallback_src = f"{gen}|{resolved_commit}|{resolved_version}".encode()
        digest = hashlib.sha256(fallback_src).hexdigest().lower()

    prior_digest = str(epoch_data.get("prior_generation_digest") or "").strip().lower()
    if not prior_digest:
        existing_active = (
            str(live_data.get("loaded_generation_digest") or "").strip().lower()
            or str(live_data.get("upgrade_epoch_sha256") or "").strip().lower()
        )
        if existing_active and existing_active != digest:
            prior_digest = existing_active
        else:
            prior_digest = str(live_data.get("prior_generation_digest") or "").strip().lower()

    receipt = ds.ack_serving_process_generation(
        sup.repo_dir,
        loaded_generation=gen,
        loaded_generation_sha256=digest,
        prior_generation_digest=prior_digest,
        commit_sha=resolved_commit,
        native_binary_sha256=str(
            native_binary_sha256 or epoch_data.get("native_binary_sha256") or ""
        ),
        wheel_sha256=str(wheel_sha256 or epoch_data.get("wheel_sha256") or ""),
        version=resolved_version,
        serving_pid=serving_pid if serving_pid is not None else ds.os.getpid(),
    )
    sup._last_serving_generation_ack = dict(receipt)
    if resolved_commit:
        with sup._upgrade_sha_lock:
            sup._last_activated_artifact_sha = resolved_commit
    return receipt


def trigger_self_re_exec(
    sup: Any,
    *,
    upgrade_result: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    spawn_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Spawn a clean detached replacement daemon and request graceful shutdown."""
    ds = get_facade()
    cmd = [
        ds.windows_pythonw_executable(ds.sys.executable),
        "-m",
        "fractalpus",
        "autopilot",
        "start",
        "--foreground",
        "--repo",
        str(sup.repo_dir),
        "--interval",
        str(sup.interval_seconds),
        "--shifts-dir",
        str(sup.shifts_dir),
    ]
    if sup.active_subsystems != sup._all_subsystem_names:
        cmd.extend(["--subsystems", ",".join(sup.active_subsystems)])
    if sup.force_merge_train:
        cmd.append("--force-merge-train")
    if dry_run:
        return {
            "ok": True,
            "re_exec_triggered": False,
            "dry_run": True,
            "status": "dry_run_re_exec_skipped",
            "old_pid": ds.os.getpid(),
            "cmd": cmd,
        }
    spawner = spawn_fn or sup._re_exec_spawn_fn or ds.subprocess.Popen
    spawn_kwargs: dict[str, Any] = {
        "cwd": str(sup.repo_dir),
        "stdin": ds.subprocess.DEVNULL,
        "stdout": ds.subprocess.DEVNULL,
        "stderr": ds.subprocess.DEVNULL,
        "close_fds": True,
        **ds.windows_silent_subprocess_kwargs(),
    }
    if ds.os.name != "nt":
        spawn_kwargs["start_new_session"] = True
    proc = spawner(cmd, **spawn_kwargs)
    sup._stop_requested = True
    return {
        "ok": True,
        "re_exec_triggered": True,
        "status": "re_exec_spawned",
        "old_pid": ds.os.getpid(),
        "new_pid": getattr(proc, "pid", None),
        "cmd": cmd,
        "upgrade_epoch": (upgrade_result or {}).get("new_epoch")
        or (upgrade_result or {}).get("upgrade_epoch"),
    }


def run_local_self_upgrade(
    sup: Any,
    *,
    dry_run: bool,
    defer_if_active: bool = False,
) -> dict[str, Any]:
    ds = get_facade()
    if dry_run:
        return {"dry_run": True, "status": "dry_run_fast_path"}
    now_ts = sup._clock()
    last_merge = sup._latest_merge_event_ts()
    if (
        sup.local_upgrade_debounce_seconds > 0.0
        and last_merge is not None
        and (now_ts - last_merge) < sup.local_upgrade_debounce_seconds
    ):
        remaining = round(sup.local_upgrade_debounce_seconds - (now_ts - last_merge), 2)
        return {
            "status": "debounced",
            "reason": "merge_burst_debounce",
            "debounce_remaining_s": remaining,
        }
    if not (sup.repo_dir / ".git").exists():
        return {
            "status": "skipped",
            "reason": "not_a_git_repository",
        }
    if defer_if_active or bool(getattr(sup, "defer_upgrade_if_active", True)):
        try:
            from fractalpus.local_self_upgrade import (
                check_active_shifts_for_upgrade,
            )

            shift_state = check_active_shifts_for_upgrade(
                sup.repo_dir,
                shifts_dirs=(sup.shifts_dir,) if sup.shifts_dir is not None else None,
            )
            active_count = int(shift_state.get("active_shifts") or 0)
            if active_count > 0:
                return {
                    "ok": True,
                    "deferred": True,
                    "status": "deferred_active_shifts",
                    "reason": "active_shifts_running",
                    "active_shifts": active_count,
                    "active_shift_ids": list(shift_state.get("active_shift_ids") or ()),
                }
        except Exception as exc:  # noqa: BLE001 - fail-closed shift probe
            return {
                "ok": True,
                "deferred": True,
                "status": "deferred_active_shift_probe_error",
                "reason": "active_shift_probe_error_fail_closed",
                "error": str(exc),
            }

    current_sha = ""
    with sup._upgrade_sha_lock:
        current_sha = ds.resolve_head_commit_sha(sup.repo_dir)
        epoch_data = ds.read_upgrade_epoch(sup.repo_dir) or {}
        live_data = ds.read_mcp_server_live(sup.repo_dir) or {}
        last_sha = (
            str(sup._last_activated_artifact_sha or "").strip()
            or str(epoch_data.get("commit_sha") or "").strip()
            or str(live_data.get("commit_sha") or "").strip()
        )
        pending_reload = bool(live_data.get("reload_required")) or (
            str(live_data.get("generation_state") or "").strip().lower() == "pending"
        )
        if current_sha and last_sha and current_sha == last_sha and not pending_reload:
            return {
                "ok": True,
                "status": "skipped_unchanged_artifact",
                "reason": "artifact_sha_unchanged",
                "artifact_sha": current_sha,
            }
        if pending_reload and current_sha and last_sha and current_sha == last_sha:
            try:
                sup.ack_serving_generation(commit_sha=current_sha, resolve_git_sha=False)
            except Exception as exc:  # noqa: BLE001 - fail-open convergence ack
                logging.getLogger(__name__).debug(
                    "serving generation convergence ack skipped: %s", exc
                )

    state = getattr(ds._CURRENT_IN_FLIGHT_STATE, "state", None)
    if isinstance(state, dict):
        out = sup._run_killable_subprocess(
            [
                ds._resolve_windowless_executable(ds.sys.executable),
                "-c",
                ds._LOCAL_SELF_UPGRADE_WORKER_CODE,
                str(sup.repo_dir),
            ],
            cwd=sup.repo_dir,
        )
    else:
        try:
            import importlib

            mod = importlib.import_module("fractalpus.local_self_upgrade")
        except ImportError:
            return {
                "status": "unavailable",
                "reason": "fractalpus.local_self_upgrade_not_installed",
            }
        fn = (
            getattr(mod, "run_local_self_upgrade", None)
            or getattr(mod, "upgrade_local_main", None)
            or getattr(mod, "run_upgrade", None)
        )
        if not callable(fn):
            return {
                "status": "unavailable",
                "reason": "local_self_upgrade_entrypoint_missing",
            }
        try:
            res = fn(repo_root=sup.repo_dir, dry_run=False)
        except TypeError:
            res = fn(sup.repo_dir)
        out = res if isinstance(res, dict) else {"status": "ok", "result": res}

    out_status = str(out.get("status") or "").strip().lower()
    upgrade_ok = out.get("ok") is not False and out_status not in {
        "error",
        "failed",
        "skipped",
        "skipped_unchanged_artifact",
        "debounced",
        "unavailable",
        "deferred_active_shifts",
        "deferred_active_shift_probe_error",
    }
    if upgrade_ok:
        activated_sha = str(out.get("commit_sha") or current_sha or "").strip()
        if activated_sha:
            with sup._upgrade_sha_lock:
                sup._last_activated_artifact_sha = activated_sha
        needs_re_exec = bool(
            out.get("reload_required")
            or out.get("generation_changed")
            or out.get("new_epoch") is not None
            or out.get("artifact_digest_changed")
        )
        if needs_re_exec:
            out["self_re_exec"] = sup.trigger_self_re_exec(
                upgrade_result=out,
                dry_run=dry_run,
            )
        else:
            try:
                sup.ack_serving_generation(
                    commit_sha=activated_sha,
                    resolve_git_sha=True,
                )
            except Exception as exc:  # noqa: BLE001 - fail-open post-upgrade ack
                logging.getLogger(__name__).debug(
                    "serving generation post-upgrade ack skipped: %s", exc
                )
    return out


def run_restart_reviver(sup: Any, *, dry_run: bool) -> dict[str, Any]:
    try:
        from fractalpus.autopilot.restart_reviver import RestartReviver
    except ImportError as exc:
        return {
            "schema_version": "DecisionEffectV1",
            "organ": "restart_reviver",
            "invoked": 0,
            "status": "unavailable",
            "reason": f"import_error:{exc}",
            "dry_run": dry_run,
        }
    try:
        reviver = RestartReviver(sup.repo_dir / ".ops")
        revival_receipt = reviver.revive(
            shifts_dir=sup.shifts_dir,
            dry_run=dry_run,
        )
        return {
            "schema_version": "DecisionEffectV1",
            "organ": "restart_reviver",
            "invoked": 1,
            "dry_run": dry_run,
            "status": "ok" if not revival_receipt.errors else "degraded",
            "scanned_shifts": revival_receipt.scanned_shifts,
            "revived_count": len(revival_receipt.revived_slots),
            "retired_count": len(revival_receipt.retired_slots),
            "pending_inbox": revival_receipt.inbox_delivery.pending_remaining,
            "receipt": revival_receipt.to_dict(),
        }
    except Exception as exc:  # noqa: BLE001 - fail-open subsystem boundary
        return {
            "schema_version": "DecisionEffectV1",
            "organ": "restart_reviver",
            "invoked": 1,
            "dry_run": dry_run,
            "status": "degraded",
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_chaos_suite(
    sup: Any,
    *,
    dry_run: bool = False,
    scenarios: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Run or preview the Axis D live bus chaos fault-injection suite."""
    _ = sup
    from fractalpus.chaos.live_bus_fault_suite import SCENARIO_IDS, BusChaosSuite

    selected = (
        list(SCENARIO_IDS)
        if scenarios is None
        else [str(s).strip() for s in scenarios if str(s).strip()]
    )
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "scenarios": selected,
            "total_scenarios": len(selected),
        }
    with tempfile.TemporaryDirectory(prefix="fractalpus_chaos_") as tmp_sandbox:
        report = BusChaosSuite().run_all(tmp_sandbox, scenarios=selected)
    payload = report.to_dict()
    payload["ok"] = bool(report.passed)
    payload["dry_run"] = False
    return payload
