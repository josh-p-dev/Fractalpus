"""Drop-in CLI cell for Living Architecture Map (`arch-map`) and Zero-to-Swarm wizard (`quickstart`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.onboarding.living_arch_map import (
    check_living_architecture_map,
    write_living_architecture_map,
)
from fractalpus.onboarding.zero_to_swarm_wizard import (
    format_quickstart_summary,
    run_zero_to_swarm_wizard,
)

PRIORITY = 100
BACKWARD_COMPAT_EXPORTS = ("cmd_arch_map", "cmd_quickstart", "register_parser")

_PROFILE_CHOICES = ("careful", "balanced", "high", "ultra-aggro")


def cmd_arch_map(args: argparse.Namespace) -> int:
    """Generate or drift-check the repository's Living Architecture Map."""
    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    raw_output = getattr(args, "output", None)
    output_path: Path | None = Path(raw_output).resolve() if raw_output else None
    as_json = bool(getattr(args, "json", False))

    if bool(getattr(args, "check", False)):
        result = check_living_architecture_map(repo_root, output_path=output_path)
        if as_json:
            print(json.dumps(result.to_dict(), indent=2))
        elif result.up_to_date:
            print(f"arch-map up to date: {result.output_path} ({result.expected_fingerprint})")
        else:
            status = "missing" if result.missing else "stale"
            print(
                f"arch-map {status}: {result.output_path} "
                f"(expected={result.expected_fingerprint}, actual={result.actual_fingerprint or 'none'})"
            )
            if result.changed_summary:
                print(result.changed_summary)
        return 0 if result.up_to_date else 1

    write_result = write_living_architecture_map(repo_root, output_path=output_path)
    if as_json:
        print(json.dumps(write_result.to_dict(), indent=2))
    else:
        payload = write_result.to_dict()
        out_path = payload.get("output_path", "")
        fp = payload.get("fingerprint", "")
        print(f"arch-map written: {out_path} ({fp})")
    return 0


def cmd_quickstart(args: argparse.Namespace) -> int:
    """Run the Zero-to-First-Swarm onboarding wizard."""
    repo_root = Path(getattr(args, "repo_root", ".") or ".").resolve()
    user_config_raw = getattr(args, "user_config", None)
    user_config_path: Path | None = Path(user_config_raw).resolve() if user_config_raw else None

    result = run_zero_to_swarm_wizard(
        repo_root,
        non_interactive=bool(getattr(args, "non_interactive", False)),
        profile=str(getattr(args, "profile", "balanced") or "balanced"),
        github_repo=getattr(args, "github_repo", None),
        user_config_path=user_config_path,
        skip_doctor=bool(getattr(args, "skip_doctor", False)),
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(format_quickstart_summary(result))
    return 0 if result.ok else 1


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> None:
    """Register `arch-map` and `quickstart` subcommands."""
    skip = set(skip_cmds) if skip_cmds is not None else set()

    if "arch-map" not in skip:
        p_arch = subparsers.add_parser(
            "arch-map",
            help="Generate or drift-check the repository's Living Architecture Map.",
        )
        p_arch.add_argument(
            "--repo-root",
            default=".",
            help="Repository root directory to scan (default: current directory).",
        )
        mode_group = p_arch.add_mutually_exclusive_group()
        mode_group.add_argument(
            "--write",
            action="store_true",
            help="Write or update the Living Architecture Map (default).",
        )
        mode_group.add_argument(
            "--check",
            action="store_true",
            help="Check whether the Living Architecture Map is up to date (exit 1 if missing/stale).",
        )
        p_arch.add_argument(
            "--output",
            default=None,
            help="Optional explicit output path for the Living Architecture Map.",
        )
        p_arch.add_argument(
            "--json",
            action="store_true",
            help="Emit structured JSON output.",
        )
        p_arch.set_defaults(func=cmd_arch_map)

    if "quickstart" not in skip:
        p_qs = subparsers.add_parser(
            "quickstart",
            help="Run the Zero-to-First-Swarm onboarding wizard.",
        )
        p_qs.add_argument(
            "--repo-root",
            default=".",
            help="Target repository root directory (default: current directory).",
        )
        p_qs.add_argument(
            "--non-interactive",
            action="store_true",
            help="Run without interactive prompts using provided flags/defaults.",
        )
        p_qs.add_argument(
            "--profile",
            choices=_PROFILE_CHOICES,
            default="balanced",
            help="Autonomy profile (default: balanced).",
        )
        p_qs.add_argument(
            "--github-repo",
            default=None,
            help="Explicit GitHub repository binding (owner/repo).",
        )
        p_qs.add_argument(
            "--user-config",
            default=None,
            help="Optional path to user config JSON file.",
        )
        p_qs.add_argument(
            "--skip-doctor",
            action="store_true",
            help="Skip post-onboarding doctor health check.",
        )
        p_qs.add_argument(
            "--json",
            action="store_true",
            help="Emit structured JSON output.",
        )
        p_qs.set_defaults(func=cmd_quickstart)


__all__ = [
    "BACKWARD_COMPAT_EXPORTS",
    "PRIORITY",
    "cmd_arch_map",
    "cmd_quickstart",
    "register_parser",
]
