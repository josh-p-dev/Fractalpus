"""Behavioral regression tests for sniper L2 linked-worktree parity (#6968)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hooks.fractal_topology_guard import handle_payload
from hooks.guards import GuardContext
from hooks.guards.pr_verify_gate import (
    _resolve_pr_target,
    _resolve_pr_target_repo_root,
    check_pr_verify_gate,
)


def _run_git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_linked_worktree(tmp_path: Path, branch: str = "feat/sniper-wt") -> tuple[Path, Path]:
    """Create a real git repository on `main` and a linked worktree on `branch`."""
    main_repo = tmp_path / "main-repo"
    main_repo.mkdir()
    _run_git(main_repo, "init", "-b", "main")
    _run_git(main_repo, "config", "user.email", "test@example.com")
    _run_git(main_repo, "config", "user.name", "Test User")
    (main_repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (main_repo / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    _run_git(main_repo, "add", ".")
    _run_git(main_repo, "commit", "-m", "initial commit")

    linked_wt = tmp_path / "sniper-worktree"
    _run_git(main_repo, "worktree", "add", "-b", branch, str(linked_wt), "main")
    assert (linked_wt / ".git").is_file()
    return main_repo, linked_wt


def _strict_l2_topology() -> dict[str, Any]:
    return {
        "enforce_topology_hook": True,
        "forbid_direct_code_edits_at": ["L0", "L1"],
        "l2_enforce_mode": "strict",
        "l2_direct_edit_soft_limit": 0,
        "fanout_law": {},
    }


def _is_denied(resp: dict[str, Any] | None) -> bool:
    if resp is None:
        return False
    hook_out = resp.get("hookSpecificOutput") or {}
    if hook_out.get("permissionDecision") == "deny":
        return True
    return resp.get("decision") in {"block", "deny"}


def test_sniper_l2_allows_declared_file_in_linked_worktree_with_soft_limit_zero(tmp_path: Path) -> None:
    """Sniper L2 with soft_limit=0 may edit its declared file inside a linked worktree."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path)
    target = linked_wt / "app.py"
    payload = {
        "conversation_id": "conv-sniper-l2-6968",
        "level": "L2",
        "sniper": True,
        "sniper_files": ["app.py"],
        "worktree_path": str(linked_wt),
        "cwd": str(linked_wt),
        "workspace_roots": [str(main_repo)],
        "tool_name": "edit_file",
        "tool_input": {"Path": str(target), "Target": "VALUE = 1", "Replacement": "VALUE = 2"},
    }
    with patch("hooks.fractal_topology_guard._load_topology", return_value=_strict_l2_topology()):
        resp = handle_payload(payload)
    assert not _is_denied(resp), f"Expected sniper L2 edit in linked worktree to be allowed, got: {resp}"


def test_sniper_l2_denies_undeclared_file_in_linked_worktree(tmp_path: Path) -> None:
    """Sniper L2 must still block edits to files outside declared sniper_files."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path)
    target = linked_wt / "other.py"
    payload = {
        "conversation_id": "conv-sniper-l2-deny-6968",
        "level": "L2",
        "sniper": True,
        "sniper_files": ["app.py"],
        "worktree_path": str(linked_wt),
        "cwd": str(linked_wt),
        "workspace_roots": [str(main_repo)],
        "tool_name": "edit_file",
        "tool_input": {"Path": str(target), "Target": "OTHER = 1", "Replacement": "OTHER = 2"},
    }
    with patch("hooks.fractal_topology_guard._load_topology", return_value=_strict_l2_topology()):
        resp = handle_payload(payload)
    assert _is_denied(resp), f"Expected undeclared sniper L2 edit to be blocked, got: {resp}"


def test_non_sniper_l2_remains_blocked_when_soft_limit_zero(tmp_path: Path) -> None:
    """Non-sniper L2 direct edits must remain blocked when l2_direct_edit_soft_limit=0."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path)
    target = linked_wt / "app.py"
    payload = {
        "conversation_id": "conv-nonsniper-l2-6968",
        "level": "L2",
        "sniper": False,
        "cwd": str(linked_wt),
        "workspace_roots": [str(main_repo)],
        "tool_name": "edit_file",
        "tool_input": {"Path": str(target), "Target": "VALUE = 1", "Replacement": "VALUE = 2"},
    }
    with patch("hooks.fractal_topology_guard._load_topology", return_value=_strict_l2_topology()):
        resp = handle_payload(payload)
    assert _is_denied(resp), f"Expected non-sniper L2 edit to be blocked, got: {resp}"


def test_pr_verify_gate_resolves_linked_worktree_as_cwd(tmp_path: Path) -> None:
    """`gh pr create` run inside a linked worktree resolves the worktree root cleanly."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path, branch="feat/pr-wt-cwd")
    target_root, head_ref, base_ref, err = _resolve_pr_target(
        'gh pr create --base main --title "test pr" --body "ok"',
        main_repo,
        hook_cwd=linked_wt,
    )
    assert err is None
    assert target_root is not None
    assert target_root.resolve() == linked_wt.resolve()
    assert head_ref is None
    assert base_ref == "refs/heads/main"


def test_pr_verify_gate_resolves_linked_worktree_from_explicit_head(tmp_path: Path) -> None:
    """`gh pr create --head <branch>` from main repo resolves to that branch's linked worktree."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path, branch="feat/pr-wt-head")
    target_root, head_ref, base_ref, err = _resolve_pr_target(
        'gh pr create --base main --head feat/pr-wt-head --title "test pr" --body "ok"',
        main_repo,
        hook_cwd=main_repo,
    )
    assert err is None
    assert target_root is not None
    assert target_root.resolve() == linked_wt.resolve()
    assert head_ref == "refs/heads/feat/pr-wt-head"
    assert base_ref == "refs/heads/main"

    resolved = _resolve_pr_target_repo_root(
        'gh pr create --base main --head feat/pr-wt-head --title "test pr"',
        main_repo,
        hook_cwd=main_repo,
    )
    assert resolved is not None
    assert resolved.resolve() == linked_wt.resolve()


def test_pr_verify_gate_resolves_linked_worktree_from_subdir(tmp_path: Path) -> None:
    """`gh pr create` run inside a subdirectory of a linked worktree resolves the worktree root."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path, branch="feat/pr-wt-sub")
    sub = linked_wt / "nested" / "dir"
    sub.mkdir(parents=True)
    ctx = GuardContext(
        payload={"cwd": str(sub)},
        ws_root=main_repo,
        topo={},
        tool_name="run_command",
        args={"CommandLine": 'gh pr create --base main --title "ok" --body "ok"', "Cwd": str(sub)},
        harness="generic",
        level="L3",
        velocity_tier="L",
        forbid_edit_levels=set(),
        law_val="",
        l2_mode="off",
        sniper_max_files=None,
        is_cmd=True,
        cmd_text='gh pr create --base main --title "ok" --body "ok"',
    )
    with patch(
        "hooks.guards.pr_verify_gate.evaluate_pr_verification_gate",
        return_value={"decision": "allow", "blocked": False, "block_reasons": []},
    ) as mock_eval:
        resp = check_pr_verify_gate(ctx)
    assert resp is None
    mock_eval.assert_called_once()
    called_root = mock_eval.call_args.args[0]
    assert Path(called_root).resolve() == linked_wt.resolve()


@pytest.mark.parametrize("bad_branch", ["does-not-exist", "feat/missing-wt"])
def test_pr_verify_gate_fails_closed_for_unknown_head_in_linked_worktree(
    tmp_path: Path, bad_branch: str
) -> None:
    """Unresolvable --head inside a linked worktree still fails closed."""
    main_repo, linked_wt = _init_repo_with_linked_worktree(tmp_path)
    _, _, _, err = _resolve_pr_target(
        f'gh pr create --base main --head {bad_branch} --title "t"',
        main_repo,
        hook_cwd=linked_wt,
    )
    assert err is not None
    assert bad_branch in err
