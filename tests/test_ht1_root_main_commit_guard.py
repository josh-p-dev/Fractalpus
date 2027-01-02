"""Adversarial verification tests for HT-1 (#9377) root-main commit guard."""

from __future__ import annotations

import pathlib

from fractalpus.bus_cells.root_main_commit_guard import (
    GUARD_MARKER_BEGIN,
    GUARD_MARKER_END,
    evaluate_root_main_commit_guard,
    install_root_main_commit_guard,
    verify_guard_receipt,
    verify_root_main_commit_guard,
)
from fractalpus.bus_cells.worktree_lifecycle_cell import (
    ensure_root_main_commit_guard,
    verify_root_main_commit_guard_for_repo,
)


def _init_synthetic_root_repo(root: pathlib.Path, head_ref: str = "refs/heads/main") -> pathlib.Path:
    git_dir = root / ".git"
    (git_dir / "hooks").mkdir(parents=True, exist_ok=True)
    (git_dir / "HEAD").write_text(f"ref: {head_ref}\n", encoding="utf-8")
    return root


def _init_synthetic_worktree(
    root: pathlib.Path,
    worktree_dir: pathlib.Path,
    *,
    name: str = "wt-feat",
    head_ref: str = "refs/heads/feat/example",
) -> pathlib.Path:
    common_dir = root / ".git"
    wt_git_dir = common_dir / "worktrees" / name
    wt_git_dir.mkdir(parents=True, exist_ok=True)
    (wt_git_dir / "HEAD").write_text(f"ref: {head_ref}\n", encoding="utf-8")
    (wt_git_dir / "commondir").write_text("../..\n", encoding="utf-8")
    worktree_dir.mkdir(parents=True, exist_ok=True)
    (worktree_dir / ".git").write_text(f"gitdir: {wt_git_dir}\n", encoding="utf-8")
    return worktree_dir


def test_root_main_direct_commit_rejected_fail_closed(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo", head_ref="refs/heads/main")
    receipt = evaluate_root_main_commit_guard(repo, timestamp_utc="2027-01-01T00:00:00+00:00")
    assert receipt["allowed"] is False
    assert receipt["is_root_checkout"] is True
    assert receipt["branch"] == "main"
    assert receipt["reason"] == "root_main_direct_commit_blocked"
    assert receipt["override_applied"] is False
    assert verify_guard_receipt(receipt) is True


def test_root_main_release_override_allowed_and_recorded(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo", head_ref="refs/heads/main")
    receipt = evaluate_root_main_commit_guard(
        repo,
        release_override="release-ticket-9377",
        timestamp_utc="2027-01-01T00:00:00+00:00",
    )
    assert receipt["allowed"] is True
    assert receipt["reason"] == "root_main_release_override_recorded"
    assert receipt["override_applied"] is True
    assert receipt["override_reason"] == "release-ticket-9377"
    assert verify_guard_receipt(receipt) is True


def test_isolated_worktree_allowed_even_on_main_ref(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo", head_ref="refs/heads/main")
    wt = _init_synthetic_worktree(repo, tmp_path / "wt", head_ref="refs/heads/main")
    receipt = evaluate_root_main_commit_guard(wt, timestamp_utc="2027-01-01T00:00:00+00:00")
    assert receipt["allowed"] is True
    assert receipt["is_root_checkout"] is False
    assert receipt["reason"] == "isolated_worktree_allowed"
    assert verify_guard_receipt(receipt) is True


def test_root_non_main_branch_allowed(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo", head_ref="refs/heads/feat/ht1")
    receipt = evaluate_root_main_commit_guard(repo, timestamp_utc="2027-01-01T00:00:00+00:00")
    assert receipt["allowed"] is True
    assert receipt["is_root_checkout"] is True
    assert receipt["branch"] == "feat/ht1"
    assert receipt["reason"] == "non_main_branch_allowed"
    assert verify_guard_receipt(receipt) is True


def test_installer_idempotent_and_preserves_existing_hook(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo")
    hook_path = repo / ".git" / "hooks" / "pre-commit"
    hook_path.write_text("#!/bin/sh\necho custom-hook\n", encoding="utf-8")

    r1 = install_root_main_commit_guard(repo, timestamp_utc="2027-01-01T00:00:00+00:00")
    assert r1["allowed"] is True
    content_after_first = hook_path.read_text(encoding="utf-8")
    assert "echo custom-hook" in content_after_first
    assert GUARD_MARKER_BEGIN in content_after_first
    assert GUARD_MARKER_END in content_after_first

    r2 = install_root_main_commit_guard(repo, timestamp_utc="2027-01-01T00:00:00+00:00")
    assert r2["allowed"] is True
    content_after_second = hook_path.read_text(encoding="utf-8")
    assert content_after_second == content_after_first
    assert r1["extra"]["hook_sha384"] == r2["extra"]["hook_sha384"]


def test_verify_detects_missing_and_tampered_hook(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo")
    missing = verify_root_main_commit_guard(repo)
    assert missing["allowed"] is False
    assert missing["reason"] == "pre_commit_hook_missing"

    install_root_main_commit_guard(repo)
    ok = verify_root_main_commit_guard(repo)
    assert ok["allowed"] is True
    assert ok["reason"] == "guard_verified"
    assert verify_guard_receipt(ok) is True

    hook_path = repo / ".git" / "hooks" / "pre-commit"
    tampered_text = hook_path.read_text(encoding="utf-8").replace("exit 1", "exit 0")
    hook_path.write_text(tampered_text, encoding="utf-8")
    tampered = verify_root_main_commit_guard(repo)
    assert tampered["allowed"] is False
    assert tampered["reason"] == "guard_block_tampered"


def test_tampered_receipt_rejected(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo")
    receipt = evaluate_root_main_commit_guard(repo)
    assert verify_guard_receipt(receipt) is True
    tampered = dict(receipt)
    tampered["allowed"] = True
    assert verify_guard_receipt(tampered) is False


def test_worktree_lifecycle_cell_integration(tmp_path: pathlib.Path) -> None:
    repo = _init_synthetic_root_repo(tmp_path / "repo")
    install_res = ensure_root_main_commit_guard(repo)
    assert install_res["allowed"] is True
    assert verify_guard_receipt(install_res) is True

    verify_res = verify_root_main_commit_guard_for_repo(repo)
    assert verify_res["allowed"] is True
    assert verify_res["reason"] == "guard_verified"
    assert verify_guard_receipt(verify_res) is True
