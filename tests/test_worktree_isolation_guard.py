"""Behavioral tests for Issue #4937: Autonomic Pre-Flight Worktree Isolation Guard."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hooks.pre_tool_use_cells import worktree_isolation_guard as guard
from hooks.pre_tool_use_dispatcher import dispatch_pre_tool_use

_WORKTREE_ROOT = Path(__file__).resolve().parent.parent
_DISPATCHER_PATH = _WORKTREE_ROOT / "hooks" / "pre_tool_use_dispatcher.py"


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


@pytest.fixture()
def git_repos(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real primary git repo and a real linked git worktree."""
    primary = tmp_path / "primary"
    primary.mkdir()
    _run_git(primary, "init", "-b", "main")
    _run_git(primary, "config", "user.email", "test@example.com")
    _run_git(primary, "config", "user.name", "Test User")
    (primary / "README.md").write_text("# primary\n", encoding="utf-8")
    _run_git(primary, "add", "README.md")
    _run_git(primary, "commit", "-m", "initial commit")

    linked_wt = tmp_path / "linked-wt"
    _run_git(primary, "worktree", "add", str(linked_wt), "-b", "wt-branch")
    return primary, linked_wt


def _make_shell_payload(
    command: str,
    cwd: Path,
    *,
    role: str | None = "worker",
    level: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "hook_event_name": "PreToolUse",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": command},
        "cwd": str(cwd),
    }
    if role is not None:
        payload["role"] = role
    if level is not None:
        payload["level"] = level
    return payload


def _extract_decision(result: Any) -> str:
    if not isinstance(result, dict):
        return "allow"
    hso = result.get("hookSpecificOutput")
    if isinstance(hso, dict):
        pd = hso.get("permissionDecision")
        if isinstance(pd, str):
            return pd.lower()
    dec = result.get("decision")
    if isinstance(dec, str):
        return dec.lower()
    return "allow"


def _extract_reason(result: Any) -> str:
    if not isinstance(result, dict):
        return ""
    hso = result.get("hookSpecificOutput")
    if isinstance(hso, dict):
        reason = hso.get("permissionDecisionReason")
        if isinstance(reason, str):
            return reason
    reason = result.get("reason")
    if isinstance(reason, str):
        return reason
    return ""


def _run_dispatcher_subprocess(payload: dict[str, Any]) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    proc = subprocess.run(
        [sys.executable, "-I", str(_DISPATCHER_PATH)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=str(_WORKTREE_ROOT),
        check=False,
    )
    assert proc.returncode == 0, f"dispatcher failed: stderr={proc.stderr!r}"
    stdout = proc.stdout.strip()
    if not stdout:
        return {}
    return json.loads(stdout)


@pytest.mark.parametrize(
    ("role", "level"),
    [
        ("L2", "L2"),
        ("L3", "L3"),
        ("worker", None),
        ("unknown_role", None),
        (None, None),
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        "git checkout -b feat/x",
        "git checkout -B feat/x",
        "git switch -c feat/x",
        "git switch --create feat/x",
        'git commit -m "x"',
    ],
)
def test_blocks_branch_and_commit_in_primary_checkout(
    git_repos: tuple[Path, Path],
    role: str | None,
    level: str | None,
    command: str,
) -> None:
    primary, _ = git_repos
    payload = _make_shell_payload(command, primary, role=role, level=level)

    eval_res = guard.evaluate(payload)
    assert _extract_decision(eval_res) == "deny"
    assert "git worktree add" in _extract_reason(eval_res)

    handle_res = guard.handle_payload(payload)
    assert _extract_decision(handle_res) == "deny"
    assert "git worktree add" in _extract_reason(handle_res)


@pytest.mark.parametrize(
    "cmd_template",
    [
        "git -C {primary} checkout -b feat/x",
        "cd {primary}; git checkout -b feat/x",
        "Set-Location {primary}; git checkout -b feat/x",
    ],
)
def test_blocks_targeted_and_chained_primary_checkout(
    git_repos: tuple[Path, Path],
    tmp_path: Path,
    cmd_template: str,
) -> None:
    primary, _ = git_repos
    other_cwd = tmp_path / "other"
    other_cwd.mkdir()
    command = cmd_template.format(primary=primary)
    payload = _make_shell_payload(command, other_cwd, role="worker")

    res = guard.handle_payload(payload)
    assert _extract_decision(res) == "deny"
    assert "git worktree add" in _extract_reason(res)


@pytest.mark.parametrize(
    ("role", "level"),
    [
        ("L2", "L2"),
        ("L3", "L3"),
        ("worker", None),
    ],
)
@pytest.mark.parametrize(
    "command",
    [
        "git checkout -b feat/y",
        "git switch -c feat/z",
        'git commit -m "ok"',
    ],
)
def test_allows_mutations_inside_linked_worktree(
    git_repos: tuple[Path, Path],
    role: str | None,
    level: str | None,
    command: str,
) -> None:
    _, linked_wt = git_repos
    payload = _make_shell_payload(command, linked_wt, role=role, level=level)

    assert _extract_decision(guard.evaluate(payload)) == "allow"
    assert _extract_decision(guard.handle_payload(payload)) == "allow"


def test_allows_git_minus_c_into_linked_worktree(
    git_repos: tuple[Path, Path],
) -> None:
    primary, linked_wt = git_repos
    for cmd in (
        f"git -C {linked_wt} checkout -b feat/y",
        f"git -C {linked_wt} switch -c feat/z",
        f'git -C {linked_wt} commit -m "ok"',
    ):
        payload = _make_shell_payload(cmd, primary, role="worker")
        assert _extract_decision(guard.handle_payload(payload)) == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "git worktree add ../wt-new -b feat/new",
        "git worktree list",
        "git status",
        "git diff",
        "git fetch",
        "git log -n 5",
    ],
)
def test_allows_safe_git_commands_in_primary_checkout(
    git_repos: tuple[Path, Path],
    command: str,
) -> None:
    primary, _ = git_repos
    payload = _make_shell_payload(command, primary, role="worker")

    assert _extract_decision(guard.evaluate(payload)) == "allow"
    assert _extract_decision(guard.handle_payload(payload)) == "allow"


@pytest.mark.parametrize(
    ("role", "level"),
    [
        ("L0", "L0"),
        ("chief_of_staff", None),
    ],
)
def test_allows_l0_and_chief_of_staff_ff_only_pull_in_primary(
    git_repos: tuple[Path, Path],
    role: str,
    level: str | None,
) -> None:
    primary, _ = git_repos
    payload = _make_shell_payload(
        "git pull --ff-only origin main",
        primary,
        role=role,
        level=level,
    )
    assert _extract_decision(guard.evaluate(payload)) == "allow"
    assert _extract_decision(guard.handle_payload(payload)) == "allow"


@pytest.mark.parametrize("tool_name", ["read_file", "edit_file"])
def test_allows_non_shell_tools_immediately(
    git_repos: tuple[Path, Path],
    tool_name: str,
) -> None:
    primary, _ = git_repos
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": {"Path": str(primary / "README.md")},
        "cwd": str(primary),
        "role": "worker",
    }
    assert _extract_decision(guard.evaluate(payload)) == "allow"
    assert _extract_decision(guard.handle_payload(payload)) == "allow"


def test_dispatcher_end_to_end_in_process_and_subprocess(
    git_repos: tuple[Path, Path],
) -> None:
    primary, linked_wt = git_repos
    deny_payload = _make_shell_payload("git checkout -b feat/x", primary, role="worker")
    allow_payload = _make_shell_payload("git checkout -b feat/y", linked_wt, role="worker")

    inproc_deny = dispatch_pre_tool_use(deny_payload, allow_native=False)
    assert _extract_decision(inproc_deny) == "deny"
    assert "git worktree add" in _extract_reason(inproc_deny)

    inproc_allow = dispatch_pre_tool_use(allow_payload, allow_native=False)
    assert _extract_decision(inproc_allow) == "allow"

    subproc_deny = _run_dispatcher_subprocess(deny_payload)
    assert _extract_decision(subproc_deny) == "deny"
    assert "git worktree add" in _extract_reason(subproc_deny)

    subproc_allow = _run_dispatcher_subprocess(allow_payload)
    assert _extract_decision(subproc_allow) == "allow"
