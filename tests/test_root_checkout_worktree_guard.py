"""Behavioral tests for the PB5-4 root-checkout protection guard cell."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from hooks import pre_tool_use_dispatcher
from hooks.guards import root_checkout_guard

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _init_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    """Create a real synthetic git repo and a linked worktree under `.worktrees/`."""
    repo = tmp_path / "repo"
    repo.mkdir()
    kwargs: dict[str, Any] = {
        "cwd": str(repo),
        "capture_output": True,
        "text": True,
    }
    if _WIN32_NO_WINDOW:
        kwargs["creationflags"] = _WIN32_NO_WINDOW

    subprocess.run(["git", "init", "-b", "main"], check=True, **kwargs)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], check=True, **kwargs)
    subprocess.run(["git", "config", "user.name", "Test User"], check=True, **kwargs)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], check=True, **kwargs)
    subprocess.run(["git", "commit", "-m", "initial"], check=True, **kwargs)

    wt = repo / ".worktrees" / "feat-test"
    subprocess.run(["git", "worktree", "add", str(wt), "-b", "feat/test", "main"], check=True, **kwargs)
    assert (repo / ".git").is_dir()
    assert (wt / ".git").is_file()
    return repo, wt


def _is_denied(resp: dict[str, Any]) -> bool:
    return str(resp.get("decision") or "").lower() in {"deny", "block"}


@pytest.mark.parametrize("level", ["L2", "L3", "worker"])
@pytest.mark.parametrize(
    "cmd",
    [
        "git checkout -b feat/foo",
        "git checkout -B feat/foo",
        "git checkout main",
        "git switch -c feat/bar",
        "git switch feat/bar",
    ],
)
def test_blocks_branch_switch_in_primary_root_checkout(
    tmp_path: Path, level: str, cmd: str
) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    payload = {
        "level": level,
        "cwd": str(repo),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": cmd},
        },
    }
    resp = root_checkout_guard.evaluate_pre_tool_use(payload)
    assert _is_denied(resp)
    assert "git worktree add" in resp["reason"]


@pytest.mark.parametrize("level", ["L2", "L3", "worker"])
@pytest.mark.parametrize(
    ("tool_name", "args_builder"),
    [
        ("write_file", lambda p: {"Path": str(p), "Content": "x = 2\n"}),
        ("edit_file", lambda p: {"Path": str(p), "Target": "1", "Replacement": "2"}),
        ("replace_file_content", lambda p: {"TargetFile": str(p), "ReplacementContent": "2"}),
        ("write_to_file", lambda p: {"TargetFile": str(p), "CodeContent": "x = 2\n"}),
    ],
)
def test_blocks_direct_source_edits_in_primary_root_checkout(
    tmp_path: Path, level: str, tool_name: str, args_builder: Any
) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    target = repo / "src" / "app.py"
    payload = {
        "level": level,
        "cwd": str(repo),
        "toolCall": {
            "name": tool_name,
            "args": args_builder(target),
        },
    }
    resp = root_checkout_guard.evaluate_pre_tool_use(payload)
    assert _is_denied(resp)
    assert "git worktree add" in resp["reason"]


def test_allows_ops_runtime_edits_in_primary_root_checkout(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    ops_file = repo / ".ops" / "DONE.json"
    payload = {
        "level": "L3",
        "cwd": str(repo),
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(ops_file), "Content": "{}\n"},
        },
    }
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


def test_allows_commands_and_edits_inside_linked_worktree(tmp_path: Path) -> None:
    _, wt = _init_repo_with_worktree(tmp_path)
    cmd_payload = {
        "level": "L3",
        "cwd": str(wt),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git checkout -b feat/in-wt"},
        },
    }
    edit_payload = {
        "level": "L3",
        "cwd": str(wt),
        "toolCall": {
            "name": "edit_file",
            "args": {"Path": str(wt / "src" / "app.py"), "Target": "1", "Replacement": "2"},
        },
    }
    assert root_checkout_guard.evaluate_pre_tool_use(cmd_payload) == {}
    assert root_checkout_guard.evaluate_pre_tool_use(edit_payload) == {}


def test_allows_l0_and_l1_chief_of_staff_on_main(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    l0_payload = {
        "level": "L0",
        "cwd": str(repo),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git checkout main"},
        },
    }
    cos_payload = {
        "level": "L1",
        "role": "chief_of_staff",
        "cwd": str(repo),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git checkout main"},
        },
    }
    assert root_checkout_guard.evaluate_pre_tool_use(l0_payload) == {}
    assert root_checkout_guard.evaluate_pre_tool_use(cos_payload) == {}


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git diff",
        "git log -n 5",
        "git show HEAD",
        "git branch --show-current",
        "git worktree list",
        "git worktree add .worktrees/new-lane -b feat/new-lane origin/main",
        "git worktree remove .worktrees/old-lane",
        "git checkout -- src/app.py",
    ],
)
def test_allows_readonly_git_and_worktree_commands_in_root(tmp_path: Path, cmd: str) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    payload = {
        "level": "L3",
        "cwd": str(repo),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": cmd},
        },
    }
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


def test_dispatcher_integration_blocks_root_checkout_branch_switch(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    payload = {
        "level": "L3",
        "cwd": str(repo),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": "git checkout -b feat/should-block"},
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)
    assert _is_denied(resp)
    assert "git worktree add" in resp["reason"]


def test_blocks_edit_without_explicit_level_fail_closed(tmp_path: Path) -> None:
    repo, _ = _init_repo_with_worktree(tmp_path)
    payload = {
        "cwd": str(repo),
        "toolCall": {
            "name": "edit_file",
            "args": {"file_path": "README.md", "content": "hello world"},
        },
    }
    resp = root_checkout_guard.evaluate_pre_tool_use(payload)
    assert _is_denied(resp)
    assert "git worktree add" in resp["reason"]
