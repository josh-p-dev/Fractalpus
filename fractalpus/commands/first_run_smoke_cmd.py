"""Drop-in CLI command cell for ``fractalpus smoke-check``.

Provides a fast, strictly read-only 5-point post-setup readiness check:
1. ``git`` — git repository health (read-only ``.git``/``HEAD`` check)
2. ``python`` — Python runtime version check (>= 3.10)
3. ``config`` — ``.ops/fractalpus.json`` presence and JSON object validity
4. ``bus`` — bus directory / shifts readiness availability (read-only)
5. ``smartscripts`` — SmartScript catalog readability (read-only)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_MIN_PYTHON = (3, 10)
_HELP = "Run a fast, read-only 5-point post-setup readiness smoke check."


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"invalid JSON constant: {token}")


def _make_check(
    name: str,
    ok: bool,
    detail: str,
    fix_hint: str = "",
) -> dict[str, Any]:
    return {
        "name": name,
        "ok": bool(ok),
        "detail": detail,
        "fix_hint": "" if ok else fix_hint,
    }


def _find_git_dir(repo_path: Path) -> tuple[Path | None, str | None]:
    """Locate a repo's git metadata dir read-only without spawning a subprocess.

    Supports both normal repositories (``.git/`` directory) and linked
    worktrees/submodules (``.git`` file containing ``gitdir: <path>``).
    Returns ``(git_dir, error_reason)``.
    """
    for candidate_root in (repo_path, *repo_path.parents):
        marker = candidate_root / ".git"
        if not marker.exists():
            continue
        if marker.is_dir():
            return marker, None
        if marker.is_file():
            try:
                content = marker.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError) as exc:
                return None, f"unreadable .git pointer file: {exc}"
            if not content.startswith("gitdir:"):
                return None, "invalid .git pointer file (missing gitdir: prefix)"
            raw_target = content.split(":", 1)[1].strip()
            if not raw_target:
                return None, "invalid .git pointer file (empty gitdir target)"
            target = Path(raw_target)
            if not target.is_absolute():
                target = (candidate_root / target).resolve()
            if not target.is_dir():
                return None, f"gitdir target is missing: {target.name}"
            return target, None
        return None, ".git entry is neither a file nor a directory"
    return None, None


def _check_git(repo_path: Path) -> dict[str, Any]:
    if not repo_path.exists() or not repo_path.is_dir():
        return _make_check(
            "git",
            False,
            f"repo path is not an existing directory: {repo_path.name}",
            "Pass an existing directory with --repo <path>.",
        )
    git_dir, err = _find_git_dir(repo_path)
    if err is not None:
        return _make_check(
            "git",
            False,
            f"git metadata invalid: {err}",
            "Repair the repository with `git status` or re-initialize via `git init`.",
        )
    if git_dir is None:
        return _make_check(
            "git",
            False,
            "not a git repository (.git not found)",
            "Initialize a git repository here with `git init`.",
        )
    head_file = git_dir / "HEAD"
    if not head_file.is_file():
        return _make_check(
            "git",
            False,
            "git metadata missing HEAD file",
            "Repair the git repository or re-initialize with `git init`.",
        )
    try:
        head_text = head_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        return _make_check(
            "git",
            False,
            f"git HEAD unreadable: {exc}",
            "Check read permissions on .git/HEAD.",
        )
    if not head_text:
        return _make_check(
            "git",
            False,
            "git HEAD is empty",
            "Repair .git/HEAD or check `git status`.",
        )
    detail = (
        f"git work tree is healthy ({head_text.removeprefix('ref: ')})"
        if head_text.startswith("ref: ")
        else f"git work tree is healthy (HEAD {head_text[:8]})"
    )
    return _make_check("git", True, detail)


def _check_python() -> dict[str, Any]:
    ver = sys.version_info
    version_str = f"{ver.major}.{ver.minor}.{ver.micro}"
    if (ver.major, ver.minor) >= _MIN_PYTHON:
        return _make_check("python", True, f"Python {version_str}")
    return _make_check(
        "python",
        False,
        f"Python {version_str} is older than required 3.10+",
        "Install Python 3.10 or newer and re-run setup.",
    )


def _check_config(repo_path: Path) -> dict[str, Any]:
    config_path = repo_path / ".ops" / "fractalpus.json"
    if not config_path.exists():
        return _make_check(
            "config",
            False,
            ".ops/fractalpus.json is missing",
            "Run `fractalpus setup` to create .ops/fractalpus.json.",
        )
    if not config_path.is_file():
        return _make_check(
            "config",
            False,
            ".ops/fractalpus.json is not a regular file",
            "Replace .ops/fractalpus.json with a valid JSON config file via `fractalpus setup`.",
        )
    try:
        raw = config_path.read_text(encoding="utf-8")
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return _make_check(
            "config",
            False,
            f".ops/fractalpus.json is invalid: {exc}",
            "Fix invalid JSON in .ops/fractalpus.json or regenerate it with `fractalpus setup`.",
        )
    if not isinstance(data, dict):
        return _make_check(
            "config",
            False,
            f".ops/fractalpus.json must be a JSON object (got {type(data).__name__})",
            "Update .ops/fractalpus.json so its root value is a JSON object `{...}`.",
        )
    return _make_check(
        "config",
        True,
        f".ops/fractalpus.json is valid ({len(data)} keys)",
    )


def _count_dir_entries(path: Path) -> int:
    with os.scandir(path) as it:
        return sum(1 for _ in it)


def _check_bus(repo_path: Path) -> dict[str, Any]:
    candidates = [
        repo_path / ".ops" / "shifts",
        repo_path / ".ops" / "bus",
        Path.home() / ".fractalpus" / "shifts",
    ]
    for candidate in candidates:
        if not candidate.exists():
            continue
        if not candidate.is_dir():
            return _make_check(
                "bus",
                False,
                f"bus path is not a directory: {candidate.name}",
                "Remove the conflicting file or run `fractalpus bus status`.",
            )
        try:
            count = _count_dir_entries(candidate)
        except OSError as exc:
            return _make_check(
                "bus",
                False,
                f"bus directory unreadable ({candidate.name}): {exc}",
                "Check read permissions on the bus/shifts directory.",
            )
        return _make_check(
            "bus",
            True,
            f"bus directory readable ({candidate.name}, {count} entries)",
        )

    bus_module_path = Path(__file__).resolve().parents[1] / "bus" / "directory.py"
    if bus_module_path.is_file():
        return _make_check(
            "bus",
            True,
            "bus module ready (no local shifts directory yet)",
        )

    return _make_check(
        "bus",
        False,
        "bus module and shifts directory are unavailable",
        "Reinstall Fractalpus or run `fractalpus doctor`.",
    )


def _check_smartscripts(repo_path: Path) -> dict[str, Any]:
    pkg_root = Path(__file__).resolve().parents[2]
    candidates = [
        repo_path / "smartscripts",
        repo_path / ".ops" / "smartscripts",
        pkg_root / "smartscripts",
    ]
    seen: set[Path] = set()
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if not candidate.exists():
            continue
        if not candidate.is_dir():
            return _make_check(
                "smartscripts",
                False,
                f"smartscripts catalog path is not a directory: {candidate.name}",
                "Restore the smartscripts catalog directory and re-run `fractalpus smoke-check`.",
            )
        try:
            count = _count_dir_entries(candidate)
        except OSError as exc:
            return _make_check(
                "smartscripts",
                False,
                f"smartscripts catalog unreadable: {exc}",
                "Check read permissions on the smartscripts catalog directory.",
            )
        return _make_check(
            "smartscripts",
            True,
            f"smartscripts catalog readable ({count} entries)",
        )

    return _make_check(
        "smartscripts",
        False,
        "smartscripts catalog directory not found",
        "Verify the Fractalpus smartscripts catalog is installed.",
    )


def run_smoke_check(repo: str | Path = ".") -> dict[str, Any]:
    """Execute the 5-point read-only smoke check and return a JSON-safe receipt."""
    start = time.perf_counter()
    repo_path = Path(repo).resolve()
    checks = [
        _check_git(repo_path),
        _check_python(),
        _check_config(repo_path),
        _check_bus(repo_path),
        _check_smartscripts(repo_path),
    ]
    passed_count = sum(1 for item in checks if item["ok"])
    failed_count = len(checks) - passed_count
    elapsed_ms = round((time.perf_counter() - start) * 1000.0, 2)
    return {
        "ok": failed_count == 0,
        "elapsed_ms": elapsed_ms,
        "checks": checks,
        "passed_count": passed_count,
        "failed_count": failed_count,
    }


def _format_human_report(receipt: dict[str, Any]) -> str:
    status = "PASS" if receipt["ok"] else "FAIL"
    lines = [
        (
            f"Fractalpus smoke-check: {status} "
            f"({receipt['passed_count']}/{len(receipt['checks'])} passed "
            f"in {receipt['elapsed_ms']:.1f}ms)"
        )
    ]
    for item in receipt["checks"]:
        mark = "[PASS]" if item["ok"] else "[FAIL]"
        lines.append(f"  {mark} {item['name']}: {item['detail']}")
        if not item["ok"] and item.get("fix_hint"):
            lines.append(f"         Fix: {item['fix_hint']}")
    return "\n".join(lines)


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``smoke-check`` CLI command."""
    parser = subparsers.add_parser(
        "smoke-check",
        help=_HELP,
        description=_HELP,
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository path to inspect (default: current directory).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_smoke_check)
    return parser


def cmd_smoke_check(args: argparse.Namespace) -> int:
    """Run the read-only 5-point smoke check CLI handler."""
    receipt = run_smoke_check(args.repo)
    if getattr(args, "as_json", False):
        print(json.dumps(receipt, indent=2))
    else:
        print(_format_human_report(receipt))
    return 0 if receipt["ok"] else 1


COMMAND_SPEC = CommandSpec(
    name="smoke-check",
    help=_HELP,
    register_parser=register_parser,
    handler=cmd_smoke_check,
    group="setup",
)
