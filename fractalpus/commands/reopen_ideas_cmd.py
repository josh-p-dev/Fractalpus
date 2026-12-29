"""Cellular CLI command: ``fractalpus reopen-ideas``."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
import json
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

from fractalpus.commands import CommandSpec

_TODO_BLOCKED_PREFILTER_RE = re.compile(r"todo\(\s*blocked", re.IGNORECASE)

FAST_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".worktrees",
        ".ops",
        "node_modules",
        "target",
        "dist",
        "build",
        ".venv",
        "venv",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "__pycache__",
        ".git",
        ".hg",
        ".svn",
        ".blood",
        ".next",
        ".turbo",
        ".tox",
        ".nox",
        "htmlcov",
        ".cache",
        "tests",
        "test",
        "__tests__",
        "fixtures",
        "testdata",
    }
)

_SCAN_LOCK = threading.RLock()

_UNIFIED_HELP = """\
usage: fractalpus reopen-ideas <subcommand> [options]

Mine deferred ADRs, TODO(blocked-by:...), and graveyard notes into Reopen Radar.

subcommands:
  scan     Scan repository and idempotently ingest hypotheses into .ops/reopen_radar.jsonl.
  status   Show ingested Reopen Ideas summary from the Reopen Radar store.

Run `fractalpus reopen-ideas <subcommand> --help` for subcommand options.
"""

_COMMAND_HELP = "Mine deferred ADRs, blocked TODOs, and graveyard notes into Reopen Radar."


@contextmanager
def _scoped_fast_ignored_dirs(
    extra_ignored: Iterable[str] = (),
) -> Iterator[frozenset[str]]:
    """Temporarily union ``intake_engine._IGNORED_DIRS`` with ``FAST_IGNORED_DIRS``
    and enable zero-syscall relative path + TODO(blocked prefilter fast paths."""
    from fractalpus.pilots.reopen_ideas import intake_engine

    extras = frozenset(str(d).strip() for d in extra_ignored if str(d).strip())
    with _SCAN_LOCK:
        original_ignored = intake_engine._IGNORED_DIRS
        original_rel_posix = intake_engine._rel_posix
        original_extract_comments = intake_engine._extract_python_comment_lines
        effective = frozenset(original_ignored) | FAST_IGNORED_DIRS | extras

        def _fast_rel_posix(path: Path, repo_root: Path) -> str:
            try:
                return str(path.relative_to(repo_root)).replace("\\", "/")
            except ValueError:
                return original_rel_posix(path, repo_root)

        def _fast_extract_python_comment_lines(text: str) -> list[tuple[int, str]]:
            if not _TODO_BLOCKED_PREFILTER_RE.search(text):
                return []
            return original_extract_comments(text)

        intake_engine._IGNORED_DIRS = effective
        intake_engine._rel_posix = _fast_rel_posix
        intake_engine._extract_python_comment_lines = _fast_extract_python_comment_lines
        try:
            yield effective
        finally:
            intake_engine._IGNORED_DIRS = original_ignored
            intake_engine._rel_posix = original_rel_posix
            intake_engine._extract_python_comment_lines = original_extract_comments


def scan_reopen_ideas_fast(
    repo_root: Path,
    *,
    store_path: str | Path | None = None,
    use_s2: bool = False,
    dry_run: bool = False,
    extra_ignored_dirs: Iterable[str] = (),
) -> dict[str, Any]:
    """Run ``scan_and_ingest`` with ``.worktrees`` and build-cache pruning enforced."""
    from fractalpus.pilots.reopen_ideas import scan_and_ingest

    t0 = time.perf_counter()
    with _scoped_fast_ignored_dirs(extra_ignored_dirs) as effective_ignored:
        report = scan_and_ingest(
            Path(repo_root),
            store_path=store_path,
            use_s2=use_s2,
            dry_run=dry_run,
        )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    payload = report.to_dict()
    payload["elapsed_ms"] = elapsed_ms
    payload["ignored_dirs"] = sorted(effective_ignored)
    payload["worktrees_pruned"] = ".worktrees" in effective_ignored
    return payload


class _ReopenIdeasParser(argparse.ArgumentParser):
    def error(self, message: str) -> Any:  # type: ignore[override]
        usage = self.format_usage()
        sys.stderr.write(f"{usage}{self.prog}: error: {message}\n")
        raise SystemExit(2)


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    from fractalpus.reopen_radar.models import DEFAULT_STORE_REL

    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to scan (default: current directory).",
    )
    parser.add_argument(
        "--store",
        default=DEFAULT_STORE_REL,
        help=f"Path to JSONL store (default: {DEFAULT_STORE_REL}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )


def _handle_scan(argv: list[str]) -> int:
    parser = _ReopenIdeasParser(prog="fractalpus reopen-ideas scan")
    _add_common_args(parser)
    parser.add_argument(
        "--no-s2",
        action="store_true",
        help="Disable optional :floor DeepSeek S2 refinement (S0 deterministic only).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Scan and report without writing to the store.",
    )
    args = parser.parse_args(argv)
    payload = scan_reopen_ideas_fast(
        Path(args.repo_root),
        store_path=args.store,
        use_s2=not args.no_s2,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"reopen-ideas scan: mined={payload.get('mined_count', 0)} "
            f"ingested={payload.get('ingested_count', 0)} "
            f"skipped={payload.get('skipped_existing_count', 0)} "
            f"s2_enabled={payload.get('s2_enabled', False)} "
            f"dry_run={payload.get('dry_run', False)} "
            f"elapsed_ms={payload.get('elapsed_ms', 0.0)}"
        )
        print(f"  store={payload.get('store_path')}")
        print(f"  sources={payload.get('source_counts')}")
    return 0


def _handle_status(argv: list[str]) -> int:
    from fractalpus.pilots.reopen_ideas import status_summary

    parser = _ReopenIdeasParser(prog="fractalpus reopen-ideas status")
    _add_common_args(parser)
    args = parser.parse_args(argv)
    payload = status_summary(Path(args.repo_root), store_path=args.store)
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(
            f"reopen-ideas status: ok={payload.get('ok')} "
            f"total={payload.get('total_count', 0)} "
            f"intake={payload.get('intake_count', 0)} "
            f"dormant={payload.get('dormant_count', 0)} "
            f"reopened={payload.get('reopened_count', 0)}"
        )
        print(f"  store={payload.get('store_path')}")
        print(f"  by_source={payload.get('intake_by_source')}")
    return 0


_SUBCOMMAND_HANDLERS = {
    "scan": _handle_scan,
    "status": _handle_status,
}


def _dispatch_reopen_ideas(forwarded: list[str]) -> int:
    if not forwarded or forwarded[0] in ("-h", "--help", "help"):
        print(_UNIFIED_HELP, end="")
        return 0
    subcmd = forwarded[0]
    handler = _SUBCOMMAND_HANDLERS.get(subcmd)
    if handler is None:
        print(f"Unknown reopen-ideas subcommand: {subcmd!r}", file=sys.stderr)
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
        print(f"reopen-ideas {subcmd} error: {exc}", file=sys.stderr)
        return 2


def cmd_reopen_ideas(args: argparse.Namespace) -> int:
    return _dispatch_reopen_ideas(list(getattr(args, "reopen_ideas_args", []) or []))


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_cmd = subparsers.add_parser(
        "reopen-ideas",
        add_help=False,
        help=_COMMAND_HELP,
    )
    p_cmd.add_argument("reopen_ideas_args", nargs=argparse.REMAINDER)
    p_cmd.set_defaults(func=cmd_reopen_ideas)
    return p_cmd


COMMAND_SPEC = CommandSpec(
    name="reopen-ideas",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_reopen_ideas,
    passthrough=True,
    dispatch=_dispatch_reopen_ideas,
    group="intelligence",
)

__all__ = [
    "COMMAND_SPEC",
    "FAST_IGNORED_DIRS",
    "_scoped_fast_ignored_dirs",
    "cmd_reopen_ideas",
    "register_parser",
    "scan_reopen_ideas_fast",
]
