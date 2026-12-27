"""Cellular CLI command: ``fractalpus headless-audit``."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _resolve_include_dirs(repo_root: Path, include_tests: bool) -> tuple[str, ...] | None:
    if not include_tests:
        return None
    return (".", "tests")


def _format_scan_human(report: dict[str, Any]) -> str:
    lines = [
        f"Headless Console Popup Audit: {'PASS' if report.get('passed') else 'FAIL'}",
        f"  repo_root     : {report.get('repo_root', '')}",
        f"  scanned_files : {report.get('scanned_files', 0)}",
        f"  findings_count: {report.get('findings_count', 0)}",
    ]
    findings = report.get("findings") or []
    for item in findings:
        if not isinstance(item, dict):
            continue
        lines.append(
            f"  - [{item.get('severity', 'error')}] {item.get('code', 'UNKNOWN')} "
            f"{item.get('file', '?')}:{item.get('line', 0)}:{item.get('col', 0)} "
            f"({item.get('call', '')}): {item.get('message', '')}"
        )
    return "\n".join(lines)


def _format_self_test_human(result: dict[str, Any]) -> str:
    status = "PASS" if result.get("passed") else "FAIL"
    lines = [
        f"Headless Spawn Self-Test: {status} (platform={result.get('platform', sys.platform)})",
    ]
    for check in result.get("checks") or []:
        if not isinstance(check, dict):
            continue
        c_status = "PASS" if check.get("passed") else "FAIL"
        lines.append(f"  - [{c_status}] {check.get('name', 'unknown')}: {check.get('detail', '')}")
    return "\n".join(lines)


def cmd_scan(args: argparse.Namespace) -> int:
    """Scan a repository for unguarded Windows console popup subprocess calls."""
    from fractalpus.infra.win_headless_spawn import audit_windows_console_popups

    repo_root = (
        Path(args.repo_root).expanduser().resolve()
        if getattr(args, "repo_root", None)
        else Path.cwd().resolve()
    )
    include_tests = bool(getattr(args, "include_tests", False))
    strict = bool(getattr(args, "strict", False))
    as_json = bool(getattr(args, "json", False))

    report = audit_windows_console_popups(
        repo_root=repo_root,
        include_dirs=_resolve_include_dirs(repo_root, include_tests),
    )

    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(_format_scan_human(report))

    findings_count = int(report.get("findings_count", 0))
    if strict and findings_count > 0:
        return 1
    return 0


def cmd_self_test(args: argparse.Namespace) -> int:
    """Run live and cross-platform verification of headless subprocess helpers."""
    from fractalpus.infra.win_headless_spawn import (
        WIN32_CREATE_NEW_CONSOLE,
        WIN32_CREATE_NO_WINDOW,
        WIN32_DETACHED_PROCESS,
        headless_popen_kwargs,
        popen_headless_daemon,
        run_headless,
    )

    as_json = bool(getattr(args, "json", False))
    checks: list[dict[str, Any]] = []

    # 1. Real headless subprocess spawn on current OS.
    try:
        proc = run_headless([sys.executable, "-c", "print('headless-ok')"], timeout=15)
        ok = proc.returncode == 0 and (proc.stdout or "").strip() == "headless-ok"
        checks.append(
            {
                "name": "run_headless_live",
                "passed": ok,
                "detail": f"returncode={proc.returncode}, stdout={(proc.stdout or '').strip()!r}",
            }
        )
    except Exception as exc:
        checks.append(
            {
                "name": "run_headless_live",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        )

    # 2. Real background daemon spawn on current OS.
    try:
        with tempfile.TemporaryDirectory(prefix="fractalpus_headless_selftest_") as tmp_dir:
            marker = Path(tmp_dir) / "daemon_marker.txt"
            code = (
                "from pathlib import Path; "
                f"Path({str(marker)!r}).write_text('daemon-ok', encoding='utf-8')"
            )
            daemon_proc = popen_headless_daemon([sys.executable, "-c", code])
            try:
                rc = daemon_proc.wait(timeout=15)
            finally:
                if daemon_proc.poll() is None:
                    daemon_proc.kill()
                    daemon_proc.wait(timeout=5)
            content = marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""
            ok = rc == 0 and content == "daemon-ok"
            checks.append(
                {
                    "name": "popen_headless_daemon_live",
                    "passed": ok,
                    "detail": f"returncode={rc}, marker={content!r}",
                }
            )
    except Exception as exc:
        checks.append(
            {
                "name": "popen_headless_daemon_live",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        )

    # 3. Simulated win32 kwargs verification.
    try:
        win_kw = headless_popen_kwargs(
            creationflags=WIN32_CREATE_NEW_CONSOLE | WIN32_DETACHED_PROCESS,
            platform="win32",
        )
        flags = int(win_kw.get("creationflags", 0))
        has_no_window = bool(flags & WIN32_CREATE_NO_WINDOW)
        stripped_console = not bool(flags & WIN32_CREATE_NEW_CONSOLE)
        stripped_detached = not bool(flags & WIN32_DETACHED_PROCESS)
        ok = has_no_window and stripped_console and stripped_detached
        checks.append(
            {
                "name": "win32_kwargs_policy",
                "passed": ok,
                "detail": f"creationflags=0x{flags:08x}",
            }
        )
    except Exception as exc:
        checks.append(
            {
                "name": "win32_kwargs_policy",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        )

    # 4. Simulated linux daemon kwargs verification.
    try:
        linux_kw = headless_popen_kwargs(platform="linux", daemon=True)
        ok = (
            linux_kw.get("start_new_session") is True
            and "creationflags" not in linux_kw
            and "startupinfo" not in linux_kw
        )
        checks.append(
            {
                "name": "linux_daemon_kwargs_policy",
                "passed": ok,
                "detail": f"keys={sorted(linux_kw.keys())}",
            }
        )
    except Exception as exc:
        checks.append(
            {
                "name": "linux_daemon_kwargs_policy",
                "passed": False,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        )

    all_passed = all(bool(c.get("passed")) for c in checks)
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "platform": sys.platform,
        "passed": all_passed,
        "checks": checks,
    }

    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(_format_self_test_human(payload))

    return 0 if all_passed else 1


def cmd_headless_audit(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus headless-audit`` subcommands."""
    subcmd = getattr(args, "headless_audit_subcmd", None)
    if subcmd == "scan":
        return cmd_scan(args)
    if subcmd == "self-test":
        return cmd_self_test(args)
    parser = getattr(args, "_headless_audit_parser", None)
    if parser is not None:
        parser.print_help()
    return 0


def register_parser(subparsers: Any) -> Any:
    """Register the ``headless-audit`` command and its subcommands."""
    p = subparsers.add_parser(
        "headless-audit",
        help="Audit and self-test zero-console-popup Windows headless subprocess spawning",
    )
    p.set_defaults(func=cmd_headless_audit, _headless_audit_parser=p)

    sub = p.add_subparsers(dest="headless_audit_subcmd")

    p_scan = sub.add_parser(
        "scan",
        help="Scan Python files for unguarded Windows console popup subprocess calls",
    )
    p_scan.add_argument(
        "--repo-root",
        default=None,
        help="Repository root directory to scan (defaults to current working directory)",
    )
    p_scan.add_argument(
        "--include-tests",
        action="store_true",
        help="Include tests/ directory in the scan",
    )
    p_scan.add_argument(
        "--strict",
        action="store_true",
        help="Exit with code 1 when any findings are reported",
    )
    p_scan.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    p_scan.set_defaults(func=cmd_scan)

    p_self = sub.add_parser(
        "self-test",
        help="Verify headless subprocess execution and cross-platform kwargs policy",
    )
    p_self.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    p_self.set_defaults(func=cmd_self_test)

    return p


COMMAND_SPEC = CommandSpec(
    name="headless-audit",
    help="Audit and self-test zero-console-popup Windows headless subprocess spawning",
    register_parser=register_parser,
    handler=cmd_headless_audit,
    group="infra",
)
