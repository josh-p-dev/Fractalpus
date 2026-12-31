"""Cellular CLI command: ``fractalpus release-train``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_UNIFIED_HELP = """\
usage: fractalpus release-train <subcommand> [options]

Autonomic continuous micro-release train control plane.

subcommands:
  status     Show release-train config, unreleased commits, next version, and last receipt.
  plan       Plan the next micro-release and optionally run parity checks.
  changelog  Generate structured or Markdown changelog for unreleased commits.
  run        Evaluate and optionally execute a micro-release (dry-run by default).
  tick       Evaluate release triggers and optionally cut a micro-release.
  enable         Enable continuous micro-releases in .ops/fractalpus.json.
  disable        Disable continuous micro-releases in .ops/fractalpus.json.
  rollback-plan  Build a deterministic non-destructive forward-revert hotfix plan.

Run `fractalpus release-train <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = "Manage the autonomic continuous micro-release train."


class _ReleaseTrainParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    if "action_taken" in payload:
        print(
            f"release-train tick: status={payload.get('status')} "
            f"action={payload.get('action_taken')} "
            f"trigger={payload.get('trigger_reason')} "
            f"skip={payload.get('skip_reason')} "
            f"next_tag={payload.get('next_tag')}"
        )
    elif "config" in payload:
        cfg = payload.get("config") or {}
        print(
            f"release-train status: enabled={cfg.get('enabled')} "
            f"latest_tag={payload.get('latest_tag')} "
            f"unreleased={payload.get('unreleased_commits')} "
            f"next_tag={payload.get('next_tag')}"
        )
    else:
        print(f"release-train: {payload}")


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory (default: current directory).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def _handle_status(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train status")
    _add_common_args(parser)
    parser.add_argument(
        "--branch",
        default=None,
        help="Optional branch override for release-train status.",
    )
    args = parser.parse_args(argv)
    if args.branch is not None:
        from fractalpus.release_train.runner import get_status

        payload = get_status(Path(args.repo_root), branch=args.branch)
    else:
        from fractalpus.autopilot.subsystems.release_train import (
            get_release_train_status,
        )

        payload = get_release_train_status(Path(args.repo_root))
    _emit(payload, args.json)
    return 0


def _handle_plan(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train plan")
    _add_common_args(parser)
    parser.add_argument(
        "--branch",
        default=None,
        help="Optional branch override.",
    )
    parser.add_argument(
        "--check-parity",
        dest="check_parity",
        action="store_true",
        help="Run version parity check.",
    )
    args = parser.parse_args(argv)
    from fractalpus.release_train.runner import plan_release

    payload = plan_release(
        Path(args.repo_root),
        branch=args.branch,
        run_parity=args.check_parity,
    )
    _emit(payload, args.json)
    return 0


def _handle_changelog(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train changelog")
    _add_common_args(parser)
    parser.add_argument(
        "--branch",
        default=None,
        help="Optional branch override.",
    )
    parser.add_argument(
        "--markdown",
        action="store_true",
        help="Emit Markdown formatted changelog.",
    )
    args = parser.parse_args(argv)
    from fractalpus.release_train.runner import generate_changelog

    payload = generate_changelog(Path(args.repo_root), branch=args.branch)
    if args.json:
        _emit(payload, True)
    else:
        print(payload["markdown"])
    return 0


def _handle_run(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train run")
    _add_common_args(parser)
    parser.add_argument(
        "--branch",
        default=None,
        help="Optional branch override.",
    )
    parser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Dry-run mode (default; overrides --execute).",
    )
    parser.add_argument(
        "--execute",
        "--apply",
        dest="execute",
        action="store_true",
        help="Execute the release (otherwise dry-run).",
    )
    parser.add_argument(
        "--skip-parity",
        dest="skip_parity",
        action="store_true",
        help="Skip version parity check.",
    )
    parser.add_argument(
        "--push-tag",
        dest="push_tag",
        action="store_true",
        help="Push created release tag.",
    )
    args = parser.parse_args(argv)
    execute = bool(args.execute and not args.dry_run)
    from fractalpus.release_train.runner import run_release

    payload = run_release(
        Path(args.repo_root),
        branch=args.branch,
        execute=execute,
        run_parity=not args.skip_parity,
        push_tag=args.push_tag,
    )
    _emit(payload, args.json)
    if execute and (not payload.get("ready") or payload.get("tag_error")):
        return 1
    return 0


def _handle_tick(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train tick")
    _add_common_args(parser)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate triggers and write receipt without cutting a release.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass enabled/cooldown/threshold gates (still fails closed on dirty tree and CI).",
    )
    args = parser.parse_args(argv)
    from fractalpus.autopilot.subsystems.release_train import (
        run_release_train_tick,
    )

    payload = run_release_train_tick(
        Path(args.repo_root),
        dry_run=args.dry_run,
        force=args.force,
    )
    _emit(payload, args.json)
    return 1 if payload.get("status") == "error" else 0


def _handle_enable(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train enable")
    _add_common_args(parser)
    parser.add_argument(
        "--min-commits",
        type=int,
        default=3,
        help="Minimum unreleased commits before cutting immediately (default: 3).",
    )
    parser.add_argument(
        "--max-interval-minutes",
        type=int,
        default=15,
        help="Max wait minutes for >=1 user-facing commit (default: 15).",
    )
    parser.add_argument(
        "--cooldown-minutes",
        type=int,
        default=10,
        help="Cooldown minutes between cuts to prevent tag storms (default: 10).",
    )
    args = parser.parse_args(argv)
    from fractalpus.autopilot.subsystems.release_train import (
        save_release_train_config,
    )

    cfg = save_release_train_config(
        Path(args.repo_root),
        {
            "enabled": True,
            "min_commits": max(1, args.min_commits),
            "max_interval_minutes": max(0, args.max_interval_minutes),
            "cooldown_minutes": max(0, args.cooldown_minutes),
        },
    )
    payload = {"ok": True, "action": "enable", "config": cfg}
    _emit(payload, args.json)
    return 0


def _handle_disable(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train disable")
    _add_common_args(parser)
    args = parser.parse_args(argv)
    from fractalpus.autopilot.subsystems.release_train import (
        save_release_train_config,
    )

    cfg = save_release_train_config(Path(args.repo_root), {"enabled": False})
    payload = {"ok": True, "action": "disable", "config": cfg}
    _emit(payload, args.json)
    return 0


def _handle_rollback_plan(argv: list[str]) -> int:
    parser = _ReleaseTrainParser(prog="fractalpus release-train rollback-plan")
    _add_common_args(parser)
    parser.add_argument(
        "--bad-sha",
        dest="bad_shas",
        action="append",
        required=True,
        help="Bad commit SHA to forward-revert (repeatable).",
    )
    parser.add_argument(
        "--release-tag",
        default=None,
        help="Optional degraded release tag (e.g. v3.12.4).",
    )
    parser.add_argument(
        "--changed-file",
        dest="changed_files",
        action="append",
        default=[],
        help="Explicitly declare an affected file path (repeatable).",
    )
    parser.add_argument(
        "--workspace",
        dest="workspaces",
        action="append",
        default=[],
        help="Downstream enrolled workspace path to include in upgrade steps (repeatable).",
    )
    parser.add_argument(
        "--inspect-git",
        action="store_true",
        help="Inspect changed files for each --bad-sha via git diff-tree.",
    )
    args = parser.parse_args(argv)
    from fractalpus.release_train.rollback_planner import (
        build_rollback_plan,
        render_rollback_checklist,
        validate_non_destructive_plan,
    )

    plan = build_rollback_plan(
        args.bad_shas,
        release_tag=args.release_tag,
        changed_files=args.changed_files,
        downstream_workspaces=args.workspaces,
        inspect_git=args.inspect_git,
        repo_root=Path(args.repo_root),
    )
    validate_non_destructive_plan(plan)
    if args.json:
        _emit(plan.to_dict(), True)
    else:
        print(render_rollback_checklist(plan), end="")
    return 0


_SUBCOMMAND_HANDLERS = {
    "status": _handle_status,
    "plan": _handle_plan,
    "changelog": _handle_changelog,
    "run": _handle_run,
    "tick": _handle_tick,
    "enable": _handle_enable,
    "disable": _handle_disable,
    "rollback-plan": _handle_rollback_plan,
}


def _dispatch_release_train(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown release-train subcommand: {subcmd!r}", file=sys.stderr)
        print(_UNIFIED_HELP, end="")
        return 2
    try:
        return int(handler(forwarded[1:]))
    except SystemExit as exc:
        if exc.code is None:
            return 0
        if isinstance(exc.code, int):
            return exc.code
        print(str(exc.code), file=sys.stderr)
        return 2
    except (ValueError, KeyError, OSError, json.JSONDecodeError, TypeError) as exc:
        print(f"release-train {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_release_train(args: argparse.Namespace) -> int:
    return _dispatch_release_train(list(getattr(args, "release_train_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "release-train",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("release_train_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_release_train)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="release-train",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_release_train,
    passthrough=True,
    dispatch=_dispatch_release_train,
    group="ops",
)

__all__ = ["COMMAND_SPEC", "cmd_release_train", "register_parser"]
