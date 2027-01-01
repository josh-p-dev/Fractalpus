"""Fail-closed behavioral tests for ZG-2 #7766 root-checkout guard."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from hooks.guards import root_checkout_guard

_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

_UNPRIVILEGED_CALLERS: tuple[Any, ...] = (
    pytest.param({}, id="omitted-level"),
    pytest.param({"level": ""}, id="empty-level"),
    pytest.param({"level": "L1"}, id="l1-omitted-role"),
    pytest.param({"level": "L1", "role": "builder"}, id="l1-builder"),
)

_PRIVILEGED_CALLERS: tuple[Any, ...] = (
    pytest.param({"level": "L1", "role": "chief_of_staff"}, id="l1-chief-of-staff"),
    pytest.param({"level": "L0"}, id="l0"),
)


@pytest.fixture(scope="module")
def synthetic_repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Create a real synthetic git repo and linked worktree under `.worktrees/`."""
    base = tmp_path_factory.mktemp("zg2_root_checkout_guard")
    repo = base / "repo"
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
    subprocess.run(
        ["git", "worktree", "add", str(wt), "-b", "feat/test", "main"],
        check=True,
        **kwargs,
    )
    assert (repo / ".git").is_dir()
    assert (wt / ".git").is_file()
    return repo, wt


def _is_denied(resp: dict[str, Any]) -> bool:
    return str(resp.get("decision") or "").lower() in {"deny", "block"}


def _assert_denied_with_hint(resp: dict[str, Any]) -> None:
    assert _is_denied(resp), f"expected deny response, got {resp!r}"
    assert "git worktree add" in str(resp.get("reason") or "")


def _make_payload(
    cwd: Path,
    tool_name: str,
    args: dict[str, Any],
    caller: dict[str, Any],
) -> dict[str, Any]:
    return {
        **caller,
        "cwd": str(cwd),
        "toolCall": {
            "name": tool_name,
            "args": args,
        },
    }


def _edit_args(tool_name: str, target: Path) -> dict[str, Any]:
    if tool_name == "write_file":
        return {"Path": str(target), "Content": "VALUE = 2\n"}
    return {"Path": str(target), "Target": "VALUE = 1", "Replacement": "VALUE = 2"}


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_denies_root_checkout_edit_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    tool_name: str,
) -> None:
    repo, _ = synthetic_repo
    target = repo / "src" / "app.py"
    payload = _make_payload(repo, tool_name, _edit_args(tool_name, target), caller)
    resp = root_checkout_guard.evaluate_pre_tool_use(payload)
    _assert_denied_with_hint(resp)


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize("cmd", ["git checkout -b feat/new", "git switch -c feat/new"])
def test_denies_branch_switch_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    cmd: str,
) -> None:
    repo, _ = synthetic_repo
    payload = _make_payload(repo, "run_command", {"CommandLine": cmd}, caller)
    resp = root_checkout_guard.evaluate_pre_tool_use(payload)
    _assert_denied_with_hint(resp)


@pytest.mark.parametrize("caller", _PRIVILEGED_CALLERS)
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_allows_root_checkout_edit_for_l0_and_l1_chief_of_staff(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    tool_name: str,
) -> None:
    repo, _ = synthetic_repo
    target = repo / "src" / "app.py"
    payload = _make_payload(repo, tool_name, _edit_args(tool_name, target), caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


@pytest.mark.parametrize("caller", _PRIVILEGED_CALLERS)
@pytest.mark.parametrize("cmd", ["git checkout -b feat/allowed", "git switch -c feat/allowed"])
def test_allows_branch_switch_for_l0_and_l1_chief_of_staff(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    cmd: str,
) -> None:
    repo, _ = synthetic_repo
    payload = _make_payload(repo, "run_command", {"CommandLine": cmd}, caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize("worktree_kind", ["real_dot_worktrees", "synthetic_worktrees"])
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_allows_linked_worktree_edits_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    worktree_kind: str,
    tool_name: str,
) -> None:
    repo, wt = synthetic_repo
    target_root = wt if worktree_kind == "real_dot_worktrees" else repo / "worktrees" / "synth"
    target = target_root / "src" / "app.py"
    payload = _make_payload(target_root, tool_name, _edit_args(tool_name, target), caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize("worktree_kind", ["real_dot_worktrees", "synthetic_worktrees"])
@pytest.mark.parametrize("cmd", ["git checkout -b feat/wt", "git switch -c feat/wt"])
def test_allows_linked_worktree_branch_switch_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    worktree_kind: str,
    cmd: str,
) -> None:
    repo, wt = synthetic_repo
    target_root = wt if worktree_kind == "real_dot_worktrees" else repo / "worktrees" / "synth"
    payload = _make_payload(target_root, "run_command", {"CommandLine": cmd}, caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_allows_ops_runtime_files_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    tool_name: str,
) -> None:
    repo, _ = synthetic_repo
    target = repo / ".ops" / "state.json"
    payload = _make_payload(repo, tool_name, _edit_args(tool_name, target), caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_allows_antigravity_brain_artifacts_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    tmp_path: Path,
    caller: dict[str, Any],
    tool_name: str,
) -> None:
    repo, _ = synthetic_repo
    artifact = tmp_path / ".gemini" / "antigravity" / "brain" / "conv-123" / "notes.md"
    payload = _make_payload(repo, tool_name, _edit_args(tool_name, artifact), caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


@pytest.mark.parametrize("caller", _UNPRIVILEGED_CALLERS)
@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git diff",
        "git log -n 5",
        "git show HEAD",
        "git branch --show-current",
        "git worktree add .worktrees/feat-x -b feat/x origin/main",
        "git worktree list",
        "git worktree remove .worktrees/feat-x",
    ],
)
def test_allows_readonly_and_worktree_git_commands_for_unresolved_and_non_cos_l1(
    synthetic_repo: tuple[Path, Path],
    caller: dict[str, Any],
    cmd: str,
) -> None:
    repo, _ = synthetic_repo
    payload = _make_payload(repo, "run_command", {"CommandLine": cmd}, caller)
    assert root_checkout_guard.evaluate_pre_tool_use(payload) == {}


def test_root_checkout_guard_isolation_canary() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "capture_output": True,
        "text": True,
    }
    if _WIN32_NO_WINDOW:
        kwargs["creationflags"] = _WIN32_NO_WINDOW

    canary_code = (
        f"import sys; sys.path.insert(0, {str(repo_root)!r}); "
        "import hooks.guards.root_checkout_guard; "
        "assert not any(m == 'fractalpus' or m.startswith('fractalpus.') for m in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", canary_code],
        check=False,
        **kwargs,
    )
    assert proc.returncode == 0, f"isolation canary failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
