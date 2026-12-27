"""Self-registering CLI cell: ``fractalpus ci-watcher``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.supervisor.event_ci_release_watcher import (
    DEFAULT_STATE_FILENAME,
    run_diff_transitions,
    run_self_test,
    scan_recipient_staleness,
)


def _resolve_state_path(state_file: str, repo: str) -> Path:
    if state_file:
        return Path(state_file)
    repo_root = Path(repo).resolve() if repo else Path.cwd().resolve()
    return repo_root / ".ops" / DEFAULT_STATE_FILENAME


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"ok": False, "error": message}, indent=2))
    else:
        print(f"[ci-watcher] error: {message}", file=sys.stderr)
    return 1


def _load_observations(input_file: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    path = Path(input_file)
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw, []
    if isinstance(raw, dict):
        pr_obs = raw.get("pr_observations")
        if pr_obs is None:
            pr_obs = raw.get("prs", [])
        rel_obs = raw.get("release_observations")
        if rel_obs is None:
            rel_obs = raw.get("releases", [])
        if not isinstance(pr_obs, list) or not isinstance(rel_obs, list):
            raise ValueError(
                "Input JSON observation fields must be lists "
                "(pr_observations/prs and release_observations/releases)."
            )
        return pr_obs, rel_obs
    raise ValueError(f"Unsupported input JSON root type: {type(raw).__name__}")


def _handle_scan_staleness(args: argparse.Namespace) -> int:
    repo = getattr(args, "repo", "") or ""
    shifts_dir = getattr(args, "shifts_dir", "") or ""
    state_file = getattr(args, "state_file", "") or ""
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    state_path = _resolve_state_path(state_file, repo)
    result = scan_recipient_staleness(
        repo_root=Path(repo) if repo else None,
        shifts_dir=Path(shifts_dir) if shifts_dir else None,
        state_path=state_path,
        dry_run=dry_run,
    )
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        alerts = result.get("alerts", [])
        print(
            f"[ci-watcher scan-staleness] scanned={result.get('scanned_cards', 0)} "
            f"skipped_terminal={result.get('skipped_terminal', 0)} "
            f"evaluated={result.get('evaluated', 0)} "
            f"alerts={len(alerts)} "
            f"suppressed={result.get('suppressed_count', 0)} "
            f"dry_run={result.get('dry_run', dry_run)}"
        )
    return 0


def _handle_diff_transitions(args: argparse.Namespace) -> int:
    repo = getattr(args, "repo", "") or ""
    state_file = getattr(args, "state_file", "") or ""
    input_file = getattr(args, "input_file", "") or ""
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))

    pr_obs: list[dict[str, Any]] = []
    rel_obs: list[dict[str, Any]] = []
    if input_file:
        try:
            pr_obs, rel_obs = _load_observations(input_file)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return _emit_error(str(exc), as_json=as_json)

    state_path = _resolve_state_path(state_file, repo)
    result = run_diff_transitions(
        pr_observations=pr_obs,
        release_observations=rel_obs,
        state_path=state_path,
        repo_root=Path(repo) if repo else None,
        dry_run=dry_run,
    )
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"[ci-watcher diff-transitions] "
            f"pr_transitions={len(result.get('pr_transitions', []))} "
            f"release_transitions={len(result.get('release_transitions', []))} "
            f"total={len(result.get('transitions', []))} "
            f"dry_run={result.get('dry_run', dry_run)}"
        )
    return 0


def _handle_self_test(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    result = run_self_test()
    ok = bool(result.get("ok", False))
    if as_json:
        print(json.dumps(result, indent=2))
    else:
        checks = result.get("checks", [])
        passed = sum(1 for c in checks if isinstance(c, dict) and c.get("ok"))
        print(
            f"[ci-watcher self-test] ok={ok} "
            f"checks={passed}/{len(checks)}"
        )
    return 0 if ok else 1


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "ci-watcher",
        help="Zero-token event-driven PR CI/release watcher and per-recipient staleness scanner.",
    )
    parser.set_defaults(
        func=cmd_ci_watcher,
        ci_watcher_action="",
        _ci_watcher_parser=parser,
    )

    actions = parser.add_subparsers(dest="ci_watcher_action")

    scan_p = actions.add_parser(
        "scan-staleness",
        help="Scan active shift cards and transcripts for per-recipient staleness zones.",
    )
    scan_p.add_argument("--repo", type=str, default="", help="Repository root path.")
    scan_p.add_argument("--shifts-dir", type=str, default="", help="Directory containing shift cards.")
    scan_p.add_argument("--state-file", type=str, default="", help="Watcher state JSON path.")
    scan_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    scan_p.add_argument("--dry-run", action="store_true", help="Evaluate without persisting state.")
    scan_p.set_defaults(func=cmd_ci_watcher)

    diff_p = actions.add_parser(
        "diff-transitions",
        help="Diff PR CI and release observations against stored watcher state.",
    )
    diff_p.add_argument("--repo", type=str, default="", help="Repository root path.")
    diff_p.add_argument("--state-file", type=str, default="", help="Watcher state JSON path.")
    diff_p.add_argument("--input-file", type=str, default="", help="JSON file of PR/release observations.")
    diff_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    diff_p.add_argument("--dry-run", action="store_true", help="Evaluate without persisting state.")
    diff_p.set_defaults(func=cmd_ci_watcher)

    test_p = actions.add_parser(
        "self-test",
        help="Run deterministic offline self-test for the event CI/release watcher.",
    )
    test_p.add_argument("--json", action="store_true", help="Emit JSON output.")
    test_p.set_defaults(func=cmd_ci_watcher)

    return parser


def cmd_ci_watcher(args: argparse.Namespace) -> int:
    action = getattr(args, "ci_watcher_action", "") or ""
    if action == "scan-staleness":
        return _handle_scan_staleness(args)
    if action == "diff-transitions":
        return _handle_diff_transitions(args)
    if action == "self-test":
        return _handle_self_test(args)

    parser = getattr(args, "_ci_watcher_parser", None)
    if parser is not None:
        parser.print_help()
    return 0


COMMAND_SPEC = CommandSpec(
    name="ci-watcher",
    help="Zero-token event-driven PR CI/release watcher and per-recipient staleness scanner.",
    register_parser=register_parser,
    handler=cmd_ci_watcher,
    group="supervisor",
)
