"""Doctor execution engine, exit-code computation, formatting, and CLI cell.

Pure Python 3.10+ stdlib only (``python -I`` safe, zero external dependencies).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

from ._common import (
    CHECK_IDS,
    COMMAND_NAME,
    SCHEMA_VERSION,
    _RUN_CACHE,
    _make_check,
    _resolve_attr,
)


def _compute_exit_code(
    checks: list[dict[str, Any]],
    *,
    fix: bool,
    yes: bool,
    live_probes: dict[str, Any] | None,
    strict: bool = False,
) -> int:
    has_error = any(c["status"] == "error" for c in checks)
    has_confirm = any(c["status"] == "confirm_required" for c in checks)
    has_warn = any(c["status"] == "warn" for c in checks)

    if live_probes is not None and not live_probes.get("ok", True):
        has_error = True

    if fix and not yes and has_confirm:
        return 3
    if has_error:
        return 2
    if has_confirm:
        return 3
    if has_warn and strict:
        return 1
    return 0


def run_doctor(
    repo_root: Path | str | None = None,
    *,
    fix: bool = False,
    dry_run: bool = False,
    yes: bool = False,
    strict: bool = False,
    check: str | None = None,
    verify_live: bool = False,
    plugins_dir: Path | str | None = None,
    verbose: bool = False,
    native_bin: Path | str | None = None,
    mcp_status: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run Fractalpus diagnostic checks and return a structured report dict."""
    t0 = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    plug_dir = Path(plugins_dir) if plugins_dir is not None else None
    mode = "fix" if fix else "check"
    apply_fix = bool(fix and not dry_run)

    registry = _resolve_attr("_CHECK_REGISTRY", None)
    if registry is None:
        from . import build_check_registry

        registry = build_check_registry()
    check_ids = _resolve_attr("CHECK_IDS", CHECK_IDS)

    if check is not None and check not in registry:
        return {
            "schema_version": SCHEMA_VERSION,
            "command": COMMAND_NAME,
            "mode": mode,
            "dry_run": bool(dry_run),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            "exit_code": 2,
            "summary": {"ok": 0, "warn": 0, "error": 1, "confirm_required": 0, "fixed": 0},
            "checks": [
                _make_check(
                    check,
                    severity="ERROR",
                    status="error",
                    symptom=f"Unknown check ID: {check!r}",
                    root_cause="Check ID is not registered in CHECK_IDS.",
                    evidence={"valid_checks": list(check_ids)},
                    remediation="Run `fractalpus doctor --json` to list all valid check IDs.",
                )
            ],
        }

    selected_ids = (check,) if check is not None else check_ids
    ctx = {
        "apply_fix": apply_fix,
        "yes": bool(yes),
        "plugins_dir": plug_dir,
        "verbose": bool(verbose),
        "native_bin": native_bin,
        "mcp_status": mcp_status,
        "single_check": check is not None,
        "verify_live": bool(verify_live),
        "fast_default_run": (check is None and not verify_live),
    }

    run_cache: dict[str, Any] = {}
    token = _RUN_CACHE.set(run_cache)

    def _run_one(cid: str) -> dict[str, Any]:
        ct0 = time.perf_counter()
        t_tok = _RUN_CACHE.set(run_cache)
        try:
            result = registry[cid](root, ctx)
        finally:
            _RUN_CACHE.reset(t_tok)
        result["duration_ms"] = round((time.perf_counter() - ct0) * 1000.0, 3)
        return result

    per_check_timeout_s = float(os.environ.get("FRACTALPUS_DOCTOR_CHECK_TIMEOUT_S", "2.0"))

    try:
        if not apply_fix and len(selected_ids) > 1:
            executor_cls = _resolve_attr("ThreadPoolExecutor", ThreadPoolExecutor)
            if executor_cls is not ThreadPoolExecutor:
                max_workers = max(1, min(len(selected_ids), max(1, (os.cpu_count() or 4) * 2)))
                pool = executor_cls(max_workers=max_workers)
                timed_out_any = False
                try:
                    futs = [(cid, pool.submit(_run_one, cid)) for cid in selected_ids]
                    checks = []
                    for cid, fut in futs:
                        try:
                            checks.append(fut.result(timeout=per_check_timeout_s))
                        except TimeoutError:
                            timed_out_any = True
                            checks.append(
                                _make_check(
                                    cid,
                                    severity="WARN",
                                    status="warn",
                                    symptom=f"Check {cid} timed out after {per_check_timeout_s:.1f}s.",
                                    root_cause="Diagnostic check exceeded per-check wall-clock timeout.",
                                    evidence={"timeout_s": per_check_timeout_s, "timed_out": True},
                                    remediation=f"Run `fractalpus doctor --check {cid}` to inspect.",
                                )
                            )
                finally:
                    pool.shutdown(wait=not timed_out_any, cancel_futures=timed_out_any)
            else:
                import threading

                results_by_id: dict[str, dict[str, Any]] = {}
                errors_by_id: dict[str, BaseException] = {}
                threads: list[tuple[str, threading.Thread]] = []

                def _thread_target(cid: str) -> None:
                    try:
                        results_by_id[cid] = _run_one(cid)
                    except BaseException as exc:  # noqa: BLE001
                        errors_by_id[cid] = exc

                for cid in selected_ids:
                    t = threading.Thread(target=_thread_target, args=(cid,), daemon=True)
                    t.start()
                    threads.append((cid, t))

                deadline = time.monotonic() + per_check_timeout_s
                for cid, t in threads:
                    rem = max(0.0, deadline - time.monotonic())
                    t.join(timeout=rem)

                checks = []
                for cid, _t in threads:
                    if cid in results_by_id:
                        checks.append(results_by_id[cid])
                    elif cid in errors_by_id:
                        raise errors_by_id[cid]
                    else:
                        checks.append(
                            _make_check(
                                cid,
                                severity="WARN",
                                status="warn",
                                symptom=f"Check {cid} timed out after {per_check_timeout_s:.1f}s.",
                                root_cause="Diagnostic check exceeded per-check wall-clock timeout.",
                                evidence={"timeout_s": per_check_timeout_s, "timed_out": True},
                                remediation=f"Run `fractalpus doctor --check {cid}` to inspect.",
                            )
                        )
        else:
            checks = [_run_one(cid) for cid in selected_ids]
    finally:
        _RUN_CACHE.reset(token)

    live_probes_result: dict[str, Any] | None = None
    if verify_live:
        try:
            from fractalpus import live_probes as _lp  # type: ignore[import-not-found]

            live_probes_result = _lp.run_live_probes(repo_root=root)
            if not isinstance(live_probes_result, dict):
                live_probes_result = {"ok": bool(live_probes_result), "result": live_probes_result}
        except ImportError:
            live_probes_result = {
                "ok": False,
                "available": False,
                "error": "fractalpus.live_probes module is not installed",
            }
        except Exception as exc:
            live_probes_result = {"ok": False, "available": True, "error": str(exc)}

    summary = {"ok": 0, "warn": 0, "error": 0, "confirm_required": 0, "fixed": 0}
    for c in checks:
        st = c["status"]
        if st in summary:
            summary[st] += 1

    compute_exit_code = _resolve_attr("_compute_exit_code", _compute_exit_code)
    exit_code = compute_exit_code(
        checks, fix=fix, yes=yes, live_probes=live_probes_result, strict=strict
    )
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "command": COMMAND_NAME,
        "ok": exit_code == 0,
        "mode": mode,
        "dry_run": bool(dry_run),
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "exit_code": exit_code,
        "summary": summary,
        "checks": checks,
    }
    if verify_live:
        report["live_probes"] = live_probes_result
    for c in checks:
        if c.get("id") == "parity.split_brain" and isinstance(c.get("evidence"), dict):
            report["parity_receipt"] = c["evidence"]
            break
    return report


def _marker(status: str) -> str:
    return {
        "ok": "[OK]",
        "warn": "[WARN]",
        "error": "[ERR]",
        "fixed": "[FIX]",
        "confirm_required": "[CONFIRM]",
    }.get(status, "[INFO]")


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _colorize(text: str, status: str, enabled: bool) -> str:
    if not enabled:
        return text
    codes = {"ok": "32", "fixed": "36", "warn": "33", "confirm_required": "35", "error": "31"}
    code = codes.get(status)
    return f"\033[{code}m{text}\033[0m" if code else text


def format_human(report: dict[str, Any], *, verbose: bool = False) -> str:
    """Format a doctor report dict for human readers."""
    color = _use_color()
    mode = report.get("mode", "check")
    header = f"Fractalpus Doctor ({mode}, dry-run)" if report.get("dry_run") else f"Fractalpus Doctor ({mode})"
    lines: list[str] = [header]
    for c in report.get("checks", []):
        st = str(c.get("status", "ok"))
        tag = _colorize(_marker(st), st, color)
        lines.append(f"{tag} {c['id']}: {c.get('symptom', '')}")
        if st != "ok" and c.get("remediation"):
            lines.append(f"  Fix: {c['remediation']}")
        elif verbose and c.get("root_cause"):
            lines.append(f"  Cause: {c['root_cause']}")
        if verbose:
            ev = c.get("evidence") if isinstance(c.get("evidence"), dict) else {}
            cid = c.get("id")
            if cid == "config.schema_valid" and isinstance(ev.get("topology_parallelism"), dict):
                tp = ev["topology_parallelism"]
                lines.append(f"  Topology Parallelism: {tp['summary']}")
            elif cid == "prereq.toolchains" and isinstance(ev.get("ghost_hands"), dict):
                gh = ev["ghost_hands"]
                lines.append(
                    f"  Ghost Hands: ready={gh['ready']} binaries_available={gh['binaries_available']} headless_ci_safe={gh['headless_ci_safe']}"
                )
            elif cid == "lease.heterarchy_audit" and isinstance(ev.get("crlf_receipts"), dict):
                cr = ev["crlf_receipts"]
                if cr.get("crlf_files"):
                    lines.append(
                        f"  CRLF Receipts: detected={len(cr['crlf_files'])} normalized={len(cr.get('normalized_files', []))}"
                    )

    s = report.get("summary", {})
    lines.append(
        "Summary: "
        f"ok={s.get('ok', 0)} warn={s.get('warn', 0)} error={s.get('error', 0)} "
        f"confirm={s.get('confirm_required', 0)} fixed={s.get('fixed', 0)} "
        f"(exit={report.get('exit_code', 0)}, {report.get('duration_ms', 0.0):.1f}ms)"
    )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus doctor", description="Fractalpus health diagnostics.")
    parser.add_argument("--fix", action="store_true", help="Apply safe, non-destructive repairs.")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without writing to disk.")
    parser.add_argument("--yes", action="store_true", help="Confirm destructive repairs.")
    parser.add_argument("--strict", action="store_true", help="Treat warnings as non-zero exit (exit=1).")
    parser.add_argument("--check", default=None, help="Run a single check ID.")
    parser.add_argument("--verify-live", action="store_true", help="Run optional live probes.")
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    parser.add_argument("--verbose", action="store_true", help="Include additional diagnostic details.")
    parser.add_argument("--repo", default=None, help="Repository root path (default: cwd).")
    parser.add_argument("--plugins-dir", default=None, help="Optional plugins/site-packages directory.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    run_fn = _resolve_attr("run_doctor", run_doctor)
    report = run_fn(
        args.repo,
        fix=args.fix,
        dry_run=args.dry_run,
        yes=args.yes,
        strict=args.strict,
        check=args.check,
        verify_live=args.verify_live,
        plugins_dir=args.plugins_dir,
        verbose=args.verbose,
    )
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        fmt_fn = _resolve_attr("format_human", format_human)
        print(fmt_fn(report, verbose=args.verbose))
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
