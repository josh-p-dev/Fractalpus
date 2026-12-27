"""Cellular CLI command: ``fractalpus autopilot-verify`` (read-only parity verifier)."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.supervisor.autopilot_rpc_verifier import (
    DEFAULT_STATE_MAX_AGE_S,
    NUDGE_THRESHOLD_S,
    PARENT_ALERT_THRESHOLD_S,
    format_verification_summary,
    verify_locks_only,
    verify_workspace_parity,
)


def _resolve_repo(repo_arg: str | None) -> tuple[Path | None, str | None]:
    try:
        raw = Path(repo_arg).expanduser() if repo_arg else Path.cwd()
        resolved = raw.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        return None, f"Invalid --repo path {repo_arg!r}: {exc}"
    if not resolved.exists():
        return None, f"Repository path does not exist: {resolved}"
    if not resolved.is_dir():
        return None, f"Repository path is not a directory: {resolved}"
    return resolved, None


def _emit_error(subcommand: str, message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"[autopilot-verify {subcommand}] error: {message}")
    return 2


def _validate_numeric_args(args: argparse.Namespace) -> str | None:
    positive_fields = (
        ("--max-state-age-s", args.max_state_age_s),
        ("--nudge-sec", args.nudge_sec),
        ("--parent-alert-sec", args.parent_alert_sec),
    )
    for flag, value in positive_fields:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return f"{flag} must be a finite positive number."
        if not math.isfinite(float(value)) or float(value) <= 0.0:
            return f"{flag} must be a finite positive number (got {value!r})."

    if float(args.nudge_sec) >= float(args.parent_alert_sec):
        return (
            f"--nudge-sec ({args.nudge_sec}) must be strictly less than "
            f"--parent-alert-sec ({args.parent_alert_sec})."
        )

    if args.now_s is not None:
        if not isinstance(args.now_s, (int, float)) or isinstance(args.now_s, bool):
            return "--now-s must be a finite non-negative number."
        if not math.isfinite(float(args.now_s)) or float(args.now_s) < 0.0:
            return f"--now-s must be a finite non-negative number (got {args.now_s!r})."

    return None


def _run_parity_verification(repo_dir: Path, args: argparse.Namespace) -> dict[str, Any]:
    return verify_workspace_parity(
        repo_dir,
        shifts_dir=args.shifts_dir,
        autopilot_pid_path=args.pid_path,
        autopilot_status_path=args.status_path,
        heartbeat_state_path=args.heartbeat_state_path,
        native_binary=args.native_bin,
        plugin_root=args.plugin_root,
        expected_sha256=args.expected_sha256,
        now_s=float(args.now_s) if args.now_s is not None else None,
        max_state_age_s=float(args.max_state_age_s),
        nudge_threshold_s=float(args.nudge_sec),
        parent_alert_threshold_s=float(args.parent_alert_sec),
        strict=bool(args.strict),
        run_selftest=not bool(args.skip_selftest),
        run_canary=not bool(args.skip_canary),
    )


def _add_common_parity_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--repo", default=None, help="Target repository directory.")
    parser.add_argument("--shifts-dir", default=None, help="Override shifts directory path.")
    parser.add_argument("--pid-path", default=None, help="Override autopilot PID lock path.")
    parser.add_argument("--status-path", default=None, help="Override autopilot state JSON path.")
    parser.add_argument(
        "--heartbeat-state-path",
        default=None,
        help="Override heartbeat state JSON path.",
    )
    parser.add_argument("--native-bin", default=None, help="Override fractalpus-native binary path.")
    parser.add_argument("--plugin-root", default=None, help="Override plugin root for canary checks.")
    parser.add_argument(
        "--expected-sha256",
        default=None,
        help="Expected SHA-256 digest for fractalpus-native.",
    )
    parser.add_argument(
        "--skip-selftest",
        action="store_true",
        default=False,
        help="Skip executing fractalpus-native self-test.",
    )
    parser.add_argument(
        "--skip-canary",
        action="store_true",
        default=False,
        help="Skip hook isolation canary and pure-stdlib audit.",
    )
    parser.add_argument(
        "--max-state-age-s",
        type=float,
        default=DEFAULT_STATE_MAX_AGE_S,
        help=f"Max age in seconds for running autopilot state (default: {DEFAULT_STATE_MAX_AGE_S}).",
    )
    parser.add_argument(
        "--nudge-sec",
        type=float,
        default=NUDGE_THRESHOLD_S,
        help=f"Child silence threshold in seconds for nudge (default: {NUDGE_THRESHOLD_S}).",
    )
    parser.add_argument(
        "--parent-alert-sec",
        type=float,
        default=PARENT_ALERT_THRESHOLD_S,
        help=(
            "Child silence threshold in seconds for parent alert "
            f"(default: {PARENT_ALERT_THRESHOLD_S})."
        ),
    )
    parser.add_argument(
        "--now-s",
        type=float,
        default=None,
        help="Override current epoch timestamp in seconds for deterministic evaluation.",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Treat warnings as verification failures.",
    )
    parser.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")


def cmd_autopilot_verify_check(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    repo_dir, repo_error = _resolve_repo(args.repo)
    if repo_error is not None or repo_dir is None:
        return _emit_error("check", repo_error or "Invalid --repo path.", as_json=as_json)

    num_error = _validate_numeric_args(args)
    if num_error is not None:
        return _emit_error("check", num_error, as_json=as_json)

    report = _run_parity_verification(repo_dir, args)
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_verification_summary(report))
    return 0 if bool(report.get("ok")) else 1


def cmd_autopilot_verify_locks(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    repo_dir, repo_error = _resolve_repo(args.repo)
    if repo_error is not None or repo_dir is None:
        return _emit_error("locks", repo_error or "Invalid --repo path.", as_json=as_json)

    strict = bool(args.strict)
    report = verify_locks_only(repo_dir, autopilot_pid_path=args.pid_path)
    warnings = list(report.get("warnings") or [])
    ok = bool(report.get("ok")) and (not strict or not warnings)
    if strict and report.get("ok") and not ok:
        report = {**report, "ok": False, "strict": True}
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        lock = report.get("lock")
        lock_info = lock if isinstance(lock, dict) else {}
        print(
            f"[autopilot-verify locks] status={report.get('status')} "
            f"pid={lock_info.get('pid')} alive={lock_info.get('alive')} "
            f"path={lock_info.get('path')}"
        )
    return 0 if ok else 1


def cmd_autopilot_verify_summary(args: argparse.Namespace) -> int:
    as_json = bool(args.json)
    repo_dir, repo_error = _resolve_repo(args.repo)
    if repo_error is not None or repo_dir is None:
        return _emit_error("summary", repo_error or "Invalid --repo path.", as_json=as_json)

    num_error = _validate_numeric_args(args)
    if num_error is not None:
        return _emit_error("summary", num_error, as_json=as_json)

    report = _run_parity_verification(repo_dir, args)
    summary_text = format_verification_summary(report)
    if as_json:
        checks_raw = report.get("checks")
        check_statuses: dict[str, Any] = {}
        if isinstance(checks_raw, dict):
            for name, detail in checks_raw.items():
                if isinstance(detail, dict):
                    check_statuses[str(name)] = detail.get("status")
                else:
                    check_statuses[str(name)] = str(detail)

        issues = list(report.get("issues") or [])
        warnings = list(report.get("warnings") or [])
        payload: dict[str, Any] = {
            "schema_version": report.get("schema_version"),
            "read_only": bool(report.get("read_only", True)),
            "repo_root": report.get("repo_root"),
            "ok": bool(report.get("ok")),
            "status": report.get("status"),
            "strict": bool(report.get("strict", False)),
            "check_statuses": check_statuses,
            "issue_count": len(issues),
            "warning_count": len(warnings),
            "issues": issues,
            "warnings": warnings,
            "summary_text": summary_text,
            "decision_contract": report.get("decision_contract"),
            "decision_effect": report.get("decision_effect"),
        }
        print(json.dumps(payload, indent=2))
    else:
        print(summary_text)
    return 0 if bool(report.get("ok")) else 1


def cmd_autopilot_verify(args: argparse.Namespace) -> int:
    sub_handler = getattr(args, "autopilot_verify_func", None)
    if callable(sub_handler):
        return int(sub_handler(args))
    print("Usage: fractalpus autopilot-verify {check,locks,summary} [options]")
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_verify = subparsers.add_parser(
        "autopilot-verify",
        help="Read-only autopilot RPC/CLI health bridge and workspace parity verifier.",
    )
    verify_sub = p_verify.add_subparsers(dest="autopilot_verify_command")

    p_check = verify_sub.add_parser(
        "check",
        help="Run all read-only workspace parity checks.",
    )
    _add_common_parity_flags(p_check)
    p_check.set_defaults(autopilot_verify_func=cmd_autopilot_verify_check)

    p_locks = verify_sub.add_parser(
        "locks",
        help="Inspect autopilot PID lock liveness strictly read-only.",
    )
    p_locks.add_argument("--repo", default=None, help="Target repository directory.")
    p_locks.add_argument("--pid-path", default=None, help="Override autopilot PID lock path.")
    p_locks.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Treat warnings as verification failures.",
    )
    p_locks.add_argument("--json", action="store_true", default=False, help="Emit JSON output.")
    p_locks.set_defaults(autopilot_verify_func=cmd_autopilot_verify_locks)

    p_summary = verify_sub.add_parser(
        "summary",
        help="Run parity verification and emit a concise summary.",
    )
    _add_common_parity_flags(p_summary)
    p_summary.set_defaults(autopilot_verify_func=cmd_autopilot_verify_summary)

    p_verify.set_defaults(func=cmd_autopilot_verify)
    return p_verify


COMMAND_SPEC = CommandSpec(
    name="autopilot-verify",
    help="Read-only autopilot RPC/CLI health bridge and workspace parity verifier.",
    register_parser=register_parser,
    handler=cmd_autopilot_verify,
    group="autopilot",
)
