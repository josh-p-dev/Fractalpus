"""CLI command cell for PowerShell profile fast-guard management."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.env.powershell_profile_guard import (
    apply_profile_guard,
    benchmark_noprofile_vs_profile,
    check_profile,
    revert_profile_guard,
)


def run_fix_profile(
    profile_path: str | Path | None = None,
    backup_dir: str | Path | None = None,
    check_only: bool = False,
    revert: bool = False,
    benchmark: bool = False,
) -> dict[str, Any]:
    """Run profile-guard check, apply, or revert (delegated from ``doctor --fix-profile``)."""
    if revert:
        if profile_path is None:
            info = check_profile(backup_dir=backup_dir)
            target = info["profile_path"]
        else:
            target = profile_path
        result = revert_profile_guard(target, backup_dir=backup_dir)
    elif check_only:
        result = check_profile(profile_path=profile_path, backup_dir=backup_dir)
    else:
        if profile_path is None:
            info = check_profile(backup_dir=backup_dir)
            target = info["profile_path"]
        else:
            target = profile_path
        result = apply_profile_guard(target, backup_dir=backup_dir)

    if benchmark:
        result["benchmark"] = benchmark_noprofile_vs_profile(
            profile_path=result.get("profile_path", profile_path),
        )
    return result


def register_parser(subparsers: Any) -> Any:
    p = subparsers.add_parser(
        "profile-guard",
        help="Check, apply, or revert the opt-in non-interactive PowerShell profile fast-guard",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Inspect profile without modifying it")
    mode.add_argument("--apply", action="store_true", help="Apply non-interactive fast-return guard")
    mode.add_argument("--revert", action="store_true", help="Revert profile from backup or strip guard")
    p.add_argument("--profile-path", default=None, help="Explicit PowerShell profile path")
    p.add_argument("--backup-dir", default=None, help="Directory for checksummed profile backups")
    p.add_argument("--benchmark", action="store_true", help="Benchmark -NoProfile vs profile startup")
    p.add_argument("--json", action="store_true", help="Emit JSON output")
    p.set_defaults(func=cmd_profile_guard)
    return p


def cmd_profile_guard(args: Any) -> int:
    check_only = bool(getattr(args, "check", False))
    apply_flag = bool(getattr(args, "apply", False))
    revert_flag = bool(getattr(args, "revert", False))
    if not (check_only or apply_flag or revert_flag):
        check_only = True

    result = run_fix_profile(
        profile_path=getattr(args, "profile_path", None),
        backup_dir=getattr(args, "backup_dir", None),
        check_only=check_only and not (apply_flag or revert_flag),
        revert=revert_flag,
        benchmark=bool(getattr(args, "benchmark", False)),
    )

    if getattr(args, "json", False):
        print(json.dumps(result, indent=2))
    else:
        print(
            f"profile-guard: path={result.get('profile_path')} "
            f"guarded={result.get('guarded')}"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="profile-guard",
    help="Check, apply, or revert the opt-in non-interactive PowerShell profile fast-guard",
    register_parser=register_parser,
    handler=cmd_profile_guard,
    group="env",
)

__all__ = [
    "COMMAND_SPEC",
    "cmd_profile_guard",
    "register_parser",
    "run_fix_profile",
]
