"""Cellular CLI command: ``fractalpus doctor``."""

from __future__ import annotations

import argparse
from typing import Any

from fractalpus.commands import CommandSpec


def _get_loaded_cli_module() -> Any:
    from fractalpus.commands.cli_cells._shared import get_cli_module

    return get_cli_module()


def _run_tool_version(*args: Any, **kwargs: Any) -> Any:
    cli = _get_loaded_cli_module()
    if cli is not None and callable(getattr(cli, "_run_tool_version", None)):
        return cli._run_tool_version(*args, **kwargs)
    from fractalpus.commands.cli_cells.doctor_checks_cell import (
        _run_tool_version as _cell_run_tool_version,
    )

    return _cell_run_tool_version(*args, **kwargs)


def _run_doctor_checks(*args: Any, **kwargs: Any) -> Any:
    cli = _get_loaded_cli_module()
    if cli is not None and callable(getattr(cli, "_run_doctor_checks", None)):
        return cli._run_doctor_checks(*args, **kwargs)
    from fractalpus.commands.cli_cells.doctor_checks_cell import (
        _run_doctor_checks as _cell_run_doctor_checks,
    )

    return _cell_run_doctor_checks(*args, **kwargs)


def _default_plugins_dir() -> Any:
    cli = _get_loaded_cli_module()
    if cli is not None and callable(getattr(cli, "_default_plugins_parent_dir", None)):
        return cli._default_plugins_parent_dir()
    from fractalpus.commands.cli_cells._install_helpers import (
        _default_plugins_parent_dir,
    )

    return _default_plugins_parent_dir()


_LEGACY_TO_V2_OVERLAP: dict[str, tuple[str, ...]] = {
    "plugin_conflicts": ("plugin.legacy_conflicts",),
    "hooks_json": ("hooks.registration",),
    "config_contradictions": ("config.banned_models",),
    "repo_toolchains": ("prereq.toolchains",),
    ".ops/MISSION.json": ("ops.state_files",),
    ".ops/CURRENT.md": ("ops.state_files",),
}


def _run_doctor_probes_concurrent(
    probes: list[tuple[str, Any]],
    *,
    sequential: bool = False,
    timeout_s: float | None = None,
) -> tuple[dict[str, Any], dict[str, BaseException], dict[str, float]]:
    """Run independent read-only doctor probes concurrently with deterministic key order.

    Concurrency is governed strictly by the number of independent probes
    (``len(probes)``) with zero invented caps. When ``sequential`` is True,
    probes run in order on the calling thread.
    """
    import time
    from concurrent.futures import ThreadPoolExecutor

    results: dict[str, Any] = {}
    errors: dict[str, BaseException] = {}
    timings: dict[str, float] = {}

    if not probes:
        return results, errors, timings

    if sequential or len(probes) == 1:
        for name, fn in probes:
            t0 = time.perf_counter()
            try:
                results[name] = fn()
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc
            finally:
                timings[name] = round((time.perf_counter() - t0) * 1000.0, 3)
        return results, errors, timings

    def _run_timed(fn: Any) -> tuple[Any, float]:
        t0 = time.perf_counter()
        try:
            return fn(), round((time.perf_counter() - t0) * 1000.0, 3)
        except BaseException as exc:
            elapsed = round((time.perf_counter() - t0) * 1000.0, 3)
            exc._probe_elapsed_ms = elapsed  # type: ignore[attr-defined]
            raise

    pool = ThreadPoolExecutor(max_workers=len(probes))
    timed_out_any = False
    deadline = (time.monotonic() + float(timeout_s)) if timeout_s is not None else None
    try:
        submitted = [(name, pool.submit(_run_timed, fn)) for name, fn in probes]
        for name, fut in submitted:
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            try:
                value, elapsed_ms = fut.result(timeout=remaining)
                results[name] = value
                timings[name] = elapsed_ms
            except TimeoutError:
                timed_out_any = True
            except BaseException as exc:  # noqa: BLE001
                errors[name] = exc
                timings[name] = float(getattr(exc, "_probe_elapsed_ms", 0.0))
    finally:
        pool.shutdown(wait=not timed_out_any, cancel_futures=timed_out_any)

    return results, errors, timings


def cmd_doctor(args: argparse.Namespace) -> int:
    import json
    import time
    from pathlib import Path

    t_start = time.perf_counter()

    from fractalpus import doctor as doctor_mod

    repo_dir = Path(args.repo).expanduser().resolve() if getattr(args, "repo", None) else Path.cwd().resolve()
    plugins_dir = Path(args.plugins_dir).expanduser().resolve() if getattr(args, "plugins_dir", None) else None
    strict_mode = bool(getattr(args, "strict", False))
    fix_mode = bool(getattr(args, "fix", False))
    yes_mode = bool(getattr(args, "yes", False))
    verify_live = bool(getattr(args, "verify_live", False))
    verbose_mode = bool(getattr(args, "verbose", False))
    raw_check = getattr(args, "check", None)
    check_id: str | None = None if raw_check in (None, "__ALL__") else str(raw_check)

    if bool(getattr(args, "fix_worktrees", False)):
        from fractalpus.doctor_cells.worktrees_shifts import reap_stale_worktrees

        report = reap_stale_worktrees(
            repo_dir,
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        out_path = getattr(args, "out", "") or ""
        if getattr(args, "json", False):
            text = json.dumps(report, indent=2)
        else:
            mode = "dry-run" if report["dry_run"] else "apply"
            text = (
                f"Safe worktree reaper ({mode}, base={report['base_ref']}): "
                f"reaped={len(report['reaped'])} skipped={len(report['skipped'])} "
                f"pruned={report['pruned']} errors={len(report['errors'])}"
            )
        if out_path:
            Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
        else:
            print(text, flush=True)
        return 0 if not report["errors"] else 1

    if check_id is not None:
        resolved_plugins_dir = plugins_dir if plugins_dir is not None else _default_plugins_dir()
        report = doctor_mod.run_doctor(
            repo_dir,
            fix=fix_mode,
            dry_run=bool(getattr(args, "dry_run", False)),
            yes=yes_mode,
            strict=strict_mode,
            check=check_id,
            verify_live=verify_live,
            plugins_dir=resolved_plugins_dir,
            verbose=verbose_mode,
        )
        if "elapsed_ms" not in report:
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
            report["elapsed_ms"] = total_ms
            report.setdefault("duration_ms", total_ms)
        out_path = getattr(args, "out", "") or ""
        text = (
            json.dumps(report, indent=2)
            if getattr(args, "json", False)
            else doctor_mod.format_human(report, verbose=verbose_mode)
        )
        if out_path:
            Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
        else:
            print(text, flush=True)
        return int(report.get("exit_code", 0))

    if bool(getattr(args, "dry_run", False)):
        self_repair_receipt: dict[str, Any] | None = None
        if fix_mode:
            from fractalpus.commands.cli_cells.doctor_fix_cell import (
                format_doctor_fix_human,
                run_doctor_fix,
            )

            self_repair_receipt = run_doctor_fix(repo_dir, dry_run=True, yes=yes_mode)
        report = doctor_mod.run_doctor(
            repo_dir,
            fix=fix_mode,
            dry_run=True,
            yes=yes_mode,
            strict=strict_mode,
            verify_live=verify_live,
            plugins_dir=plugins_dir,
            verbose=verbose_mode,
        )
        if self_repair_receipt is not None:
            report["dry_run"] = True
            report["self_repair"] = self_repair_receipt
            report["planned_actions"] = list(self_repair_receipt.get("planned_actions") or [])
        if "elapsed_ms" not in report:
            total_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
            report["elapsed_ms"] = total_ms
            report.setdefault("duration_ms", total_ms)
        out_path = getattr(args, "out", "") or ""
        if getattr(args, "json", False):
            text = json.dumps(report, indent=2)
        else:
            human_parts = [doctor_mod.format_human(report, verbose=verbose_mode)]
            if self_repair_receipt is not None:
                human_parts.append(format_doctor_fix_human(self_repair_receipt))
            text = "\n\n".join(human_parts)
        if out_path:
            Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
        else:
            print(text)
        return int(report.get("exit_code", 0))

    cli = _get_loaded_cli_module()
    resolved_plugins_dir = plugins_dir if plugins_dir is not None else _default_plugins_dir()
    if cli is not None and callable(getattr(cli, "_run_doctor_checks", None)):
        run_legacy_checks = cli._run_doctor_checks
    else:
        from fractalpus.commands.cli_cells.doctor_checks_cell import (
            _run_doctor_checks as _cell_run_doctor_checks,
        )

        run_legacy_checks = _cell_run_doctor_checks
    all_mode = bool(getattr(args, "all", False))
    if not fix_mode:
        import os

        env_total_timeout = os.environ.get("FRACTALPUS_DOCTOR_TOTAL_TIMEOUT_S")
        if all_mode:
            total_timeout_s: float | None = None
        elif env_total_timeout is not None and env_total_timeout.strip():
            total_timeout_s = float(env_total_timeout)
        else:
            # Generous safety ceiling so real v3/legacy checks never get guillotined
            # behind a 1.4s cliff; v3 already enforces per-check isolation.
            total_timeout_s = 40.0

        had_check_timeout = "FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S" in os.environ
        prev_check_timeout = os.environ.get("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S")
        if not had_check_timeout:
            # Keep default check timeout above hooks_canary's 20.0s internal floor
            # so hooks.stripped_path_canary is not prematurely guillotined on cold runs.
            os.environ["FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S"] = "60.0" if all_mode else "25.0"

        had_extra_timeout = "FRACTALPUS_DOCTOR_EXTRA_TIMEOUT_S" in os.environ
        prev_extra_timeout = os.environ.get("FRACTALPUS_DOCTOR_EXTRA_TIMEOUT_S")
        if not had_extra_timeout:
            # Avoid premature 5.0s guillotining of vitals/compiled_code_guards,
            # peer_reviewers, and accelerators on fresh downstream repos while
            # keeping a bounded fail-closed ceiling.
            os.environ["FRACTALPUS_DOCTOR_EXTRA_TIMEOUT_S"] = "30.0" if all_mode else "15.0"

        def _run_v3() -> Any:
            return doctor_mod.run_doctor(
                repo_dir,
                fix=False,
                dry_run=False,
                yes=yes_mode,
                strict=strict_mode,
                verify_live=verify_live,
                plugins_dir=resolved_plugins_dir,
                verbose=verbose_mode,
            )

        def _run_leg() -> Any:
            from contextlib import nullcontext

            from fractalpus.commands.cli_cells._doctor_checks_extra import (
                _prefetch_checks,
            )

            # The two independent probes can overlap Git and capability
            # discovery. --all retains its serial execution contract.
            prefetch = nullcontext({}) if all_mode else _prefetch_checks(repo_dir)
            with prefetch as durations:
                legacy = run_legacy_checks(repo_dir=repo_dir, plugins_dir=resolved_plugins_dir)
                for row in legacy.get("checks", []):
                    if row.get("name") in durations:
                        row["duration_ms"] = durations[row["name"]]
                return legacy

        try:
            # Pre-import config_loader on the main thread before fanning out
            # so v3 and legacy check threads never contend on its import lock.
            try:
                import fractalpus.config_loader  # noqa: F401
            except ImportError:
                pass
            # Run v3 and legacy sequentially in --all mode and on low-core
            # hosts (e.g., 2-vCPU CI runners) to eliminate concurrent cold
            # importlib/GIL starvation and Windows teardown races.
            run_sequential = all_mode or (os.cpu_count() or 2) <= 2
            box, errs, timings = _run_doctor_probes_concurrent(
                [("v3", _run_v3), ("leg", _run_leg)],
                sequential=run_sequential,
                timeout_s=None if all_mode else float(total_timeout_s or 30.0),
            )
        finally:
            if not had_check_timeout:
                os.environ.pop("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", None)
            elif prev_check_timeout is not None:
                os.environ["FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S"] = prev_check_timeout
            if not had_extra_timeout:
                os.environ.pop("FRACTALPUS_DOCTOR_EXTRA_TIMEOUT_S", None)
            elif prev_extra_timeout is not None:
                os.environ["FRACTALPUS_DOCTOR_EXTRA_TIMEOUT_S"] = prev_extra_timeout

        if "v3" in errs:
            raise errs["v3"]
        if "leg" in errs:
            raise errs["leg"]
        v3_elapsed_ms = timings.get("v3", round((time.perf_counter() - t_start) * 1000.0, 3))
        leg_elapsed_ms = timings.get("leg", round((time.perf_counter() - t_start) * 1000.0, 3))
        timeout_label = f"{total_timeout_s:.1f}s" if total_timeout_s is not None else "unknown"
        v3_report = box.get("v3") or {
            "checks": [
                {
                    "id": "doctor.v3_timeout",
                    "status": "error",
                    "symptom": f"v3 doctor timed out after {timeout_label}",
                    "evidence": {"timed_out": True},
                    "duration_ms": v3_elapsed_ms,
                    "elapsed_ms": v3_elapsed_ms,
                }
            ]
        }
        result = box.get("leg") or {
            "ok": False,
            "checks": [
                {
                    "name": "doctor.legacy_timeout",
                    "status": "FAIL",
                    "detail": f"legacy doctor checks timed out after {timeout_label}",
                    "timed_out": True,
                    "duration_ms": leg_elapsed_ms,
                    "elapsed_ms": leg_elapsed_ms,
                }
            ],
        }
    else:
        from fractalpus.commands.cli_cells.doctor_fix_cell import run_doctor_fix

        self_repair_receipt = run_doctor_fix(repo_dir, dry_run=False, yes=yes_mode)
        if resolved_plugins_dir.is_dir():
            from fractalpus.plugin_recovery import evict_shadow_plugin_dirs

            evict_shadow_plugin_dirs(resolved_plugins_dir)
        v3_report = doctor_mod.run_doctor(
            repo_dir,
            fix=True,
            dry_run=False,
            yes=yes_mode,
            strict=strict_mode,
            verify_live=verify_live,
            plugins_dir=resolved_plugins_dir,
            verbose=verbose_mode,
        )
        result = run_legacy_checks(repo_dir=repo_dir, plugins_dir=resolved_plugins_dir)
        result["self_repair"] = self_repair_receipt
        sr_checks = list(result.get("checks") or [])
        sr_checks.append(
            {
                "name": "doctor.self_repair",
                "status": "PASS" if self_repair_receipt.get("healthy") else "FAIL",
                "detail": (
                    f"repaired={len(self_repair_receipt.get('repaired') or [])} "
                    f"skipped_safety={len(self_repair_receipt.get('skipped_safety') or [])} "
                    f"quarantined={len(self_repair_receipt.get('quarantined_paths') or [])} "
                    f"after_faults={self_repair_receipt.get('after_fault_count', 0)}"
                ),
                "duration_ms": float((self_repair_receipt.get("summary") or {}).get("duration_ms", 0.0)),
                "elapsed_ms": float((self_repair_receipt.get("summary") or {}).get("duration_ms", 0.0)),
            }
        )
        result["checks"] = sr_checks
    checks = list(result.get("checks") or [])
    for c in checks:
        if not isinstance(c, dict):
            continue
        c_el = c.get("elapsed_ms")
        c_dur = c.get("duration_ms")
        if c_el is None and c_dur is None:
            c["elapsed_ms"] = 0.0
            c["duration_ms"] = 0.0
        elif c_el is None:
            val = float(c_dur)
            c["duration_ms"] = val
            c["elapsed_ms"] = val
        elif c_dur is None:
            val = float(c_el)
            c["elapsed_ms"] = val
            c["duration_ms"] = val
        else:
            c["elapsed_ms"] = float(c_el)
            c["duration_ms"] = float(c_dur)
    existing_names = {c.get("name") for c in checks if isinstance(c, dict)}
    suppressed_v2: set[str] = set()
    for legacy_name, v2_ids in _LEGACY_TO_V2_OVERLAP.items():
        if legacy_name in existing_names:
            suppressed_v2.update(v2_ids)
    for v3c in v3_report.get("checks") or []:
        cid = str(v3c.get("id") or "")
        if not cid or cid in existing_names:
            continue
        raw_st = str(v3c.get("status") or "ok").lower()
        v3_ev = v3c.get("evidence")
        v3_timed_out = (
            raw_st in ("timed_out", "timeout")
            or bool(v3c.get("timed_out"))
            or (isinstance(v3_ev, dict) and bool(v3_ev.get("timed_out")))
        )
        if cid in suppressed_v2 and not v3_timed_out and raw_st != "error":
            continue
        if v3_timed_out:
            mapped_status = "FAIL"
        else:
            mapped_status = {
                "ok": "PASS",
                "fixed": "PASS",
                "warn": "WARN",
                "error": "FAIL",
                "confirm_required": "WARN",
            }.get(raw_st, "WARN")
        raw_dur = v3c.get("duration_ms")
        raw_el = v3c.get("elapsed_ms")
        if raw_dur is None and raw_el is not None:
            dur_val = float(raw_el)
        elif raw_dur is not None:
            dur_val = float(raw_dur)
        else:
            dur_val = 0.0
        el_val = float(raw_el) if raw_el is not None else dur_val
        entry: dict[str, Any] = {
            "name": cid,
            "status": mapped_status,
            "detail": str(v3c.get("symptom") or v3c.get("message") or ""),
            "duration_ms": dur_val,
            "elapsed_ms": el_val,
        }
        if v3_timed_out:
            entry["timed_out"] = True
        checks.append(entry)
    result["checks"] = checks
    total_ms = round((time.perf_counter() - t_start) * 1000.0, 3)
    result["elapsed_ms"] = total_ms
    result["duration_ms"] = total_ms

    _timeout_names = {"doctor.v3_timeout", "doctor.legacy_timeout"}
    has_timeout = False
    non_timeout_real_checks = 0
    for c in checks:
        if not isinstance(c, dict):
            continue
        cname = str(c.get("name", ""))
        cstatus = str(c.get("status", "")).upper()
        is_to = (
            cname in _timeout_names
            or cstatus in ("TIMED_OUT", "TIMEOUT")
            or bool(c.get("timed_out"))
        )
        if is_to:
            c["timed_out"] = True
            c["status"] = "FAIL"
            has_timeout = True
        else:
            non_timeout_real_checks += 1

    has_fail = any(str(c.get("status", "")).upper() == "FAIL" for c in checks if isinstance(c, dict))
    has_warn = any(str(c.get("status", "")).upper() == "WARN" for c in checks if isinstance(c, dict))
    result["ok"] = (
        (not has_fail)
        and (not has_timeout)
        and (non_timeout_real_checks > 0)
        and (not (strict_mode and has_warn))
    )
    out_path = getattr(args, "out", "") or ""
    if getattr(args, "json", False):
        text = json.dumps(result, indent=2)
    else:
        lines = [
            f"[{str(c.get('status', 'INFO')).upper():4s}] {c.get('name', '')!s:22s} - {c.get('detail', '')!s}"
            for c in checks
            if isinstance(c, dict)
        ]
        lines.append(f"Result: {'OK' if result['ok'] else 'FAIL'}")
        text = "\n".join(lines)
    if out_path:
        Path(out_path).write_text(text + "\n", encoding="utf-8", newline="\n")
    else:
        print(text, flush=True)
    return 0 if result["ok"] else 1


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    )
    p_doctor.add_argument("--repo", help="Repository directory to check.")
    p_doctor.add_argument("--plugins-dir", help="Plugins parent directory (defaults to ~/.gemini/config/plugins).")
    p_doctor.add_argument("--fix", action="store_true", help="Auto-fix lockfile version drift and orphaned staging dirs.")
    p_doctor.add_argument(
        "--fix-worktrees",
        action="store_true",
        help="Safely reap clean, merged, unlocked linked git worktrees.",
    )
    p_doctor.add_argument("--dry-run", action="store_true", help="Preview --fix actions without writing to disk.")
    p_doctor.add_argument("--yes", action="store_true", help="Confirm destructive repairs.")
    p_doctor.add_argument("--strict", action="store_true", help="Treat warnings as non-zero exit (exit=1).")
    p_doctor.add_argument(
        "--check",
        nargs="?",
        const="__ALL__",
        default=None,
        help="Run read-only check mode, or a single v3 check ID when provided (e.g. --check organ.runtime_activation).",
    )
    p_doctor.add_argument("--verify-live", action="store_true", help="Run optional live probes.")
    p_doctor.add_argument("--verbose", action="store_true", help="Include additional diagnostic details.")
    p_doctor.add_argument(
        "--all",
        action="store_true",
        help="Run all diagnostic checks to completion without outer suite timeout truncation.",
    )
    p_doctor.add_argument("--json", action="store_true", help="Output JSON.")
    p_doctor.add_argument("--out", default="", help="Optional output file path (written as UTF-8 without BOM).")
    p_doctor.set_defaults(func=cmd_doctor)
    return p_doctor


COMMAND_SPEC = CommandSpec(
    name="doctor",
    help="Validate config, git, gh CLI, hooks, repo state, and advisory vitals.",
    register_parser=register_parser,
    handler=cmd_doctor,
    group="core",
)
