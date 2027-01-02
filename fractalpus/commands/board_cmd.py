"""Cellular CLI command: ``fractalpus board`` (passthrough to ``gh_board``)."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fractalpus.commands import CommandSpec
from fractalpus.commands._shared import get_cli_module

_CHECK_TIMEOUT_SEC = 5
_REMEDIATION_ADD_ORIGIN = "git remote add origin https://github.com/<owner>/<repo>.git"
_REMEDIATION_SET_ORIGIN = "git remote set-url origin https://github.com/<owner>/<repo>.git"
_REMEDIATION_AUTH_LOGIN = "gh auth login"
_REMEDIATION_OFFLINE = "gh auth status"
_OFFLINE_MARKERS = (
    "could not connect",
    "no such host",
    "network is unreachable",
    "connection timed out",
    "connection refused",
    "temporary failure in name resolution",
    "tls handshake timeout",
    "error connecting to api.github.com",
    "failed to connect",
)


def _gh_install_command() -> str:
    if os.name == "nt" or sys.platform == "win32":
        return "winget install --id GitHub.cli"
    if sys.platform == "darwin":
        return "brew install gh"
    return "https://cli.github.com/"


def _is_github_remote(origin_url: str) -> bool:
    url = origin_url.strip()
    if not url:
        return False
    lower = url.lower()
    if "://" in url:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        return host == "github.com"
    if "@" in url and ":" in url:
        after_at = lower.split("@", 1)[1]
        host = after_at.split(":", 1)[0].strip()
        return host == "github.com"
    return False


def _looks_offline(output: str) -> bool:
    low = output.lower()
    return any(marker in low for marker in _OFFLINE_MARKERS)


def _silent_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": 0x08000000}
    return {}


def _detect_origin(cwd: Path | None = None) -> tuple[str | None, bool, str | None]:
    """Return ``(origin_url, is_github_origin, error_reason)``."""
    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=_CHECK_TIMEOUT_SEC,
            check=False,
            **_silent_subprocess_kwargs(),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, subprocess.SubprocessError):
        return None, False, "offline"

    if proc.returncode != 0:
        return None, False, "missing_origin"

    origin_url = (proc.stdout or "").strip()
    if not origin_url:
        return None, False, "missing_origin"

    if not _is_github_remote(origin_url):
        return origin_url, False, "non_github_origin"

    return origin_url, True, None


def detect_github_board_readiness(cwd: Path | None = None) -> dict[str, Any]:
    """Inspect git ``origin`` and ``gh`` CLI readiness without crashing offline."""
    origin_url, _is_github_origin, origin_err = _detect_origin(cwd=cwd)
    gh_path = shutil.which("gh")
    gh_installed = bool(gh_path)

    if origin_err == "offline":
        return {
            "ok": False,
            "reason": "offline",
            "origin_url": origin_url,
            "is_github_origin": False,
            "gh_installed": gh_installed,
            "gh_authenticated": None,
            "message": (
                "Could not check your git remote right now (offline or timed out). "
                "Check your connection or git availability and retry."
            ),
            "remediation_command": "git remote get-url origin",
        }

    if origin_err == "missing_origin":
        return {
            "ok": False,
            "reason": "missing_origin",
            "origin_url": None,
            "is_github_origin": False,
            "gh_installed": gh_installed,
            "gh_authenticated": None,
            "message": (
                "No git 'origin' remote is configured yet. "
                "Connect a GitHub repository to enable the living roadmap board."
            ),
            "remediation_command": _REMEDIATION_ADD_ORIGIN,
        }

    if origin_err == "non_github_origin":
        return {
            "ok": False,
            "reason": "non_github_origin",
            "origin_url": origin_url,
            "is_github_origin": False,
            "gh_installed": gh_installed,
            "gh_authenticated": None,
            "message": (
                f"Git 'origin' ({origin_url}) does not point to GitHub. "
                "Update 'origin' to a github.com repository to use the living roadmap board."
            ),
            "remediation_command": _REMEDIATION_SET_ORIGIN,
        }

    if not gh_installed:
        install_cmd = _gh_install_command()
        return {
            "ok": False,
            "reason": "missing_gh",
            "origin_url": origin_url,
            "is_github_origin": True,
            "gh_installed": False,
            "gh_authenticated": False,
            "message": (
                "The GitHub CLI ('gh') is not installed. "
                "Install it to manage your GitHub living roadmap from the terminal "
                "(Windows: winget install --id GitHub.cli | macOS: brew install gh | https://cli.github.com/)."
            ),
            "remediation_command": install_cmd,
        }

    try:
        auth_proc = subprocess.run(
            ["gh", "auth", "status"],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            timeout=_CHECK_TIMEOUT_SEC,
            check=False,
            **_silent_subprocess_kwargs(),
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, subprocess.SubprocessError):
        return {
            "ok": False,
            "reason": "offline",
            "origin_url": origin_url,
            "is_github_origin": True,
            "gh_installed": True,
            "gh_authenticated": None,
            "message": (
                "Could not reach GitHub CLI auth status right now (offline or timed out). "
                "Reconnect to the network and retry."
            ),
            "remediation_command": _REMEDIATION_OFFLINE,
        }

    if auth_proc.returncode != 0:
        combined = f"{auth_proc.stdout or ''}\n{auth_proc.stderr or ''}"
        if _looks_offline(combined):
            return {
                "ok": False,
                "reason": "offline",
                "origin_url": origin_url,
                "is_github_origin": True,
                "gh_installed": True,
                "gh_authenticated": None,
                "message": (
                    "GitHub appears unreachable right now (offline or network error). "
                    "Reconnect to the network and retry."
                ),
                "remediation_command": _REMEDIATION_OFFLINE,
            }
        return {
            "ok": False,
            "reason": "unauthenticated_gh",
            "origin_url": origin_url,
            "is_github_origin": True,
            "gh_installed": True,
            "gh_authenticated": False,
            "message": (
                "The GitHub CLI ('gh') is installed but not signed in. "
                "Authenticate with GitHub to use the living roadmap board."
            ),
            "remediation_command": _REMEDIATION_AUTH_LOGIN,
        }

    return {
        "ok": True,
        "reason": "ok",
        "origin_url": origin_url,
        "is_github_origin": True,
        "gh_installed": True,
        "gh_authenticated": True,
        "message": "GitHub origin and gh CLI are ready.",
        "remediation_command": "",
    }


def _should_skip_preflight(forwarded: list[str]) -> bool:
    return any(tok in {"-h", "--help"} for tok in forwarded)


def _format_guidance(status: dict[str, Any]) -> str:
    lines = [
        f"fractalpus board: {status['message']}",
        f"Fix: {status['remediation_command']}",
    ]
    return "\n".join(lines) + "\n"


_AUDIT_EPIC_ENV = "FRACTALPUS_BOARD_AUDIT_EPIC"
_AUDIT_ISSUE_ENV = "FRACTALPUS_BOARD_AUDIT_ISSUE"


def _extract_audit_scope_flags(
    forwarded: list[str],
) -> tuple[list[str], list[str], list[str]]:
    """Extract ``--epic`` / ``--issue`` flags from ``fractalpus board audit`` args."""
    if not forwarded or forwarded[0] != "audit" or _should_skip_preflight(forwarded):
        return forwarded, [], []
    clean: list[str] = [forwarded[0]]
    epics: list[str] = []
    issues: list[str] = []
    idx = 1
    while idx < len(forwarded):
        tok = forwarded[idx]
        if tok == "--epic":
            if idx + 1 >= len(forwarded):
                raise ValueError("--epic requires a positive integer argument")
            val = str(forwarded[idx + 1]).strip()
            epics.append(val)
            idx += 2
            continue
        if tok.startswith("--epic="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                raise ValueError("--epic requires a positive integer argument")
            epics.append(val)
            idx += 1
            continue
        if tok == "--issue":
            if idx + 1 >= len(forwarded):
                raise ValueError("--issue requires a positive integer argument")
            val = str(forwarded[idx + 1]).strip()
            issues.append(val)
            idx += 2
            continue
        if tok.startswith("--issue="):
            val = tok.split("=", 1)[1].strip()
            if not val:
                raise ValueError("--issue requires a positive integer argument")
            issues.append(val)
            idx += 1
            continue
        clean.append(tok)
        idx += 1
    return clean, epics, issues


def _dispatch_board(forwarded: list[str]) -> int:
    if not _should_skip_preflight(forwarded):
        status = detect_github_board_readiness()
        if not status["ok"]:
            if "--json" in forwarded:
                sys.stdout.write(json.dumps(status, indent=2) + "\n")
            else:
                sys.stderr.write(_format_guidance(status))
            return 1

    try:
        clean_forwarded, audit_epics, audit_issues = _extract_audit_scope_flags(forwarded)
    except ValueError as exc:
        sys.stderr.write(f"fractalpus board audit: {exc}\n")
        return 2

    prev_epic = os.environ.get(_AUDIT_EPIC_ENV)
    prev_issue = os.environ.get(_AUDIT_ISSUE_ENV)
    try:
        if audit_epics:
            os.environ[_AUDIT_EPIC_ENV] = ",".join(audit_epics)
        if audit_issues:
            os.environ[_AUDIT_ISSUE_ENV] = ",".join(audit_issues)
        cli = get_cli_module()
        return cli._dispatch_script_main(
            "gh_board",
            clean_forwarded,
            prog_label="fractalpus board",
            pass_argv=True,
        )
    finally:
        if audit_epics:
            if prev_epic is None:
                os.environ.pop(_AUDIT_EPIC_ENV, None)
            else:
                os.environ[_AUDIT_EPIC_ENV] = prev_epic
        if audit_issues:
            if prev_issue is None:
                os.environ.pop(_AUDIT_ISSUE_ENV, None)
            else:
                os.environ[_AUDIT_ISSUE_ENV] = prev_issue


def cmd_board(args: argparse.Namespace) -> int:
    return _dispatch_board(list(getattr(args, "board_args", []) or []))


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    p_board = subparsers.add_parser("board", add_help=False, help="Forward commands verbatim to gh_board.")
    p_board.add_argument("board_args", nargs=argparse.REMAINDER)
    p_board.set_defaults(func=cmd_board)
    return p_board


COMMAND_SPEC = CommandSpec(
    name="board",
    help="Forward commands verbatim to gh_board.",
    register_parser=register_parser,
    handler=cmd_board,
    passthrough=True,
    dispatch=_dispatch_board,
    group="org",
)
