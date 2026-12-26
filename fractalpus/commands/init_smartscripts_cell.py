"""Cellular CLI hook for Default-ON SmartScripts seeding on ``init`` and ``upgrade``."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any, Callable

from fractalpus.commands import CommandSpec, upgrade_cmd
from fractalpus.commands.cli_cells import init_cell
from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _try_load_migrations_module,
)

_NO_SMARTSCRIPTS_HELP = "Skip Default-ON universal + stack SmartScript seeding."
_DAY0_BUDGET_SECONDS = 3.0


def _format_stacks(summary: dict[str, Any]) -> str:
    return ", ".join(summary.get("detected_stacks") or []) or "none"


def _seed_repos_for_upgrade(
    args: argparse.Namespace,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Seed Default-ON SmartScripts for single-repo or ``--all-repos`` upgrades (fail-soft)."""
    if getattr(args, "all_repos", False):
        repo_dirs: list[Path] = []
        seen: set[Path] = set()

        def _add_candidate(raw_path: Any) -> None:
            if not raw_path:
                return
            try:
                resolved = Path(str(raw_path)).expanduser().resolve()
            except Exception:
                return
            if resolved.is_dir() and resolved not in seen:
                seen.add(resolved)
                repo_dirs.append(resolved)

        entries = payload.get("repos") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            mig = _try_load_migrations_module()
            list_fn = getattr(mig, "list_fleet_repos", None) if mig is not None else None
            try:
                fleet = list_fn() if callable(list_fn) else []
            except Exception:
                fleet = []
            entries = fleet.get("repos", []) if isinstance(fleet, dict) else fleet

        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                if entry.get("status") == "missing" or entry.get("exists") is False:
                    continue
                _add_candidate(entry.get("repo") or entry.get("path"))
            elif isinstance(entry, (str, Path)):
                _add_candidate(entry)

        repos_result: dict[str, Any] = {}
        seeded_count = 0
        for repo_dir in repo_dirs:
            try:
                from fractalpus.smartscripts.fleet_starter_pack import (
                    seed_default_smartscripts,
                )

                summary = seed_default_smartscripts(repo_dir)
                repos_result[str(repo_dir)] = summary
                if isinstance(summary, dict) and summary.get("ok", True):
                    seeded_count += 1
            except Exception as exc:
                repos_result[str(repo_dir)] = {"ok": False, "warning": str(exc)}

        return {
            "all_repos": True,
            "repos": repos_result,
            "total_repos_seeded": seeded_count,
        }

    repo_arg = getattr(args, "repo", None)
    repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
    try:
        from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts

        return seed_default_smartscripts(repo_dir)
    except Exception as exc:
        return {"ok": False, "warning": str(exc)}


def cmd_init_with_smartscripts(args: argparse.Namespace) -> int:
    """Run ``fractalpus init`` and seed Default-ON SmartScripts unless disabled."""
    base_init = _cli_attr("cmd_init", init_cell.cmd_init)
    rc = int(base_init(args))
    if rc == 0 and not getattr(args, "no_smartscripts", False):
        repo_dir = Path(getattr(args, "repo_dir", ".")).expanduser().resolve()
        try:
            from fractalpus.smartscripts.fleet_starter_pack import (
                seed_default_smartscripts,
            )

            summary = seed_default_smartscripts(repo_dir)
        except Exception as exc:
            print(f"[WARN] smartscripts default seeding skipped: {exc}", file=sys.stderr)
        else:
            total = summary.get("total_seeded", 0)
            univ_len = len(summary.get("universal_seeded") or [])
            stacks_str = _format_stacks(summary)
            print(
                f"[SmartScripts] seeded {total} universal+stack script(s) "
                f"(universal={univ_len}, stacks={stacks_str})"
            )
        try:
            from fractalpus.octopus_bootstrap import awaken_repo_day0

            day0_result = awaken_repo_day0(repo_dir, budget_seconds=_DAY0_BUDGET_SECONDS)
        except Exception as exc:
            print(f"[WARN] Day-0 awakening skipped: {exc}", file=sys.stderr)
        else:
            stacks = ", ".join(
                str(s.get("stack_id", "")) for s in day0_result.detected_stacks if s.get("stack_id")
            ) or "none"
            print(
                f"[Day-0] awakened in {day0_result.elapsed_seconds:.2f}s "
                f"(stacks={stacks}, report={day0_result.awakening_report_path})"
            )
    return int(rc)


def cmd_upgrade_with_smartscripts(
    args: argparse.Namespace,
    *,
    base_handler: Callable[[argparse.Namespace], int] | None = None,
) -> int:
    """Run ``fractalpus upgrade``, seed Default-ON SmartScripts, then run Day-0 awakening."""
    handler = base_handler or upgrade_cmd.cmd_upgrade
    if (
        getattr(args, "dry_run", False)
        or getattr(args, "check", False)
        or getattr(args, "no_smartscripts", False)
    ):
        return int(handler(args))

    if getattr(args, "json", False):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), upgrade_cmd.defer_day0_awakening():
            rc = int(handler(args))
        raw_out = buf.getvalue()
        if rc != 0:
            sys.stdout.write(raw_out)
            return rc
        try:
            payload = json.loads(raw_out)
        except Exception:
            sys.stdout.write(raw_out)
            return rc
        if not isinstance(payload, dict):
            sys.stdout.write(raw_out)
            return rc

        seed_summary = _seed_repos_for_upgrade(args, payload=payload)
        payload["smartscripts_seed"] = seed_summary
        payload["day0_awakening"] = upgrade_cmd._run_day0_awakening(args=args, payload=payload)
        print(json.dumps(payload, indent=2))
        return rc

    with upgrade_cmd.defer_day0_awakening():
        rc = int(handler(args))
    if rc == 0:
        seed_summary = _seed_repos_for_upgrade(args, payload=None)
        if getattr(args, "all_repos", False):
            total_repos = seed_summary.get("total_repos_seeded", 0)
            print(f"  smartscripts  : [seeded] {total_repos} repo(s)")
        elif seed_summary.get("ok") is True:
            total = seed_summary.get("total_seeded", 0)
            univ_len = len(seed_summary.get("universal_seeded") or [])
            stacks_str = _format_stacks(seed_summary)
            print(
                f"  smartscripts  : [seeded] {total} script(s) "
                f"(universal={univ_len}, stacks={stacks_str})"
            )
        else:
            warning = seed_summary.get("warning") or "seeding failed"
            print(f"  smartscripts  : [warn] {warning}")
        day0_info = upgrade_cmd._run_day0_awakening(args=args, payload=None)
        print(upgrade_cmd._format_day0_line(day0_info))
    return rc


def _make_upgrade_wrapper(
    orig_upgrade_fn: Callable[[argparse.Namespace], int] | None,
) -> Callable[[argparse.Namespace], int]:
    """Wrap an upgrade handler once to attach Default-ON SmartScripts seeding."""
    base_fn = orig_upgrade_fn or upgrade_cmd.cmd_upgrade
    if getattr(base_fn, "_smartscripts_wrapped", False):
        return base_fn

    def _wrapped_upgrade(args: argparse.Namespace) -> int:
        return cmd_upgrade_with_smartscripts(args, base_handler=base_fn)

    setattr(_wrapped_upgrade, "_smartscripts_wrapped", True)
    return _wrapped_upgrade


def register_parser(subparsers: Any) -> Any:
    """Register ``init`` parser with ``--no-smartscripts`` and hook ``upgrade``."""
    init_cell.register_parser(subparsers, skip_cmds=None)

    p_init = subparsers.choices.get("init")
    if p_init is not None:
        if "--no-smartscripts" not in p_init._option_string_actions:
            p_init.add_argument(
                "--no-smartscripts",
                action="store_true",
                default=False,
                dest="no_smartscripts",
                help=_NO_SMARTSCRIPTS_HELP,
            )
        p_init.set_defaults(func=cmd_init_with_smartscripts)

    p_upgrade = subparsers.choices.get("upgrade")
    if p_upgrade is not None:
        if "--no-smartscripts" not in p_upgrade._option_string_actions:
            p_upgrade.add_argument(
                "--no-smartscripts",
                action="store_true",
                default=False,
                dest="no_smartscripts",
                help=_NO_SMARTSCRIPTS_HELP,
            )
        orig_upgrade_fn = p_upgrade.get_default("func")
        p_upgrade.set_defaults(func=_make_upgrade_wrapper(orig_upgrade_fn))

    return p_init


COMMAND_SPEC = CommandSpec(
    name="init",
    help="Adapt a repository with .ops/, AGENTS.md, Default-ON SmartScripts, and optional .codex/ hooks.",
    register_parser=register_parser,
    handler=cmd_init_with_smartscripts,
    group="core",
    priority=150,
)
