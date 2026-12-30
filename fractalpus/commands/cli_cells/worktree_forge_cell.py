"""Self-registering CLI cell for ``fractalpus worktree create``."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.worktree_forge import create_worktree

# Register after contrib_ship_cell (default priority 100) so we attach `create`
# onto the existing `worktree` subparser without touching contrib_ship_cell.py.
PRIORITY = 150


def _emit(payload: dict[str, Any], *, as_json: bool, text_line: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(text_line)


def cmd_worktree_create(args: argparse.Namespace) -> int:
    """Create, lock, verify, and junction-wire a linked git worktree."""
    as_json = bool(getattr(args, "json", False))
    try:
        result = create_worktree(
            args.branch,
            path=args.path,
            base=getattr(args, "base", "origin/main") or "origin/main",
            reason=getattr(args, "reason", None),
            repo_root=getattr(args, "repo_root", None),
            junction_dirs=getattr(args, "junction_dirs", None) or None,
            dry_run=bool(getattr(args, "dry_run", False)),
            existing_branch=bool(getattr(args, "existing_branch", False)),
        )
        mode = "plan" if result.get("dry_run") else "created"
        text = (
            f"worktree create {mode}: branch={result.get('branch')} "
            f"path={result.get('worktree_path')} locked={result.get('locked')} "
            f"junctions_created={len(result.get('junctions_created') or [])}"
        )
        _emit(result, as_json=as_json, text_line=text)
        return 0
    except (ValueError, TypeError) as exc:
        err_payload = {
            "ok": False,
            "command": "worktree create",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    except (RuntimeError, OSError) as exc:
        err_payload = {
            "ok": False,
            "command": "worktree create",
            "error_type": type(exc).__name__,
            "error": str(exc),
        }
        if as_json:
            print(json.dumps(err_payload, indent=2, sort_keys=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


def _find_or_create_worktree_subparsers(subparsers: Any) -> Any:
    choices = getattr(subparsers, "choices", None)
    p_worktree = choices.get("worktree") if isinstance(choices, dict) else None
    if p_worktree is None:
        p_worktree = subparsers.add_parser(
            "worktree",
            aliases=["worktrees"],
            help="Worktree management commands.",
        )
    for action in getattr(p_worktree, "_actions", ()):
        if isinstance(action, argparse._SubParsersAction):
            return action
    return p_worktree.add_subparsers(dest="worktree_command", required=True)


def register_parser(subparsers: Any, skip_cmds: set[str] | frozenset[str] | None = None) -> set[str]:
    """Attach ``create`` to the ``fractalpus worktree`` subparser."""
    skip = set(skip_cmds or ())
    if "worktree" in skip or "worktrees" in skip:
        return set()

    worktree_sub = _find_or_create_worktree_subparsers(subparsers)
    sub_choices = getattr(worktree_sub, "choices", None)
    if isinstance(sub_choices, dict) and "create" in sub_choices:
        return set()

    p_create = worktree_sub.add_parser(
        "create",
        help="Create, auto-lock, verify, and junction-wire a linked git worktree.",
    )
    p_create.add_argument("branch", help="Branch name to create (or attach with --existing-branch).")
    p_create.add_argument("--path", required=True, help="Target directory path for the new worktree.")
    p_create.add_argument("--base", default="origin/main", help="Base ref/commit (default: origin/main).")
    p_create.add_argument("--reason", default=None, help="Lock reason for git worktree lock.")
    p_create.add_argument(
        "--repo-root",
        dest="repo_root",
        default=None,
        help="Optional starting path/repo root used to resolve the primary repository.",
    )
    p_create.add_argument(
        "--junction-dir",
        dest="junction_dirs",
        action="append",
        default=[],
        help="Relative directory to share via NTFS junction/symlink (repeatable).",
    )
    p_create.add_argument(
        "--existing-branch",
        dest="existing_branch",
        action="store_true",
        default=False,
        help="Attach an existing local branch instead of creating a new one with -b.",
    )
    p_create.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        default=False,
        help="Print the planned worktree creation without mutating git or disk.",
    )
    p_create.add_argument("--json", action="store_true", help="Emit JSON receipt.")
    p_create.set_defaults(func=cmd_worktree_create)
    return {"worktree"}


BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_worktree_create",
    "register_parser",
)
