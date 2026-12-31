"""Behavioral tests for SmartScript v2 agentic_engine facade & fleet_pack_healer."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from fractalpus.smartscripts import agentic_engine
from fractalpus.smartscripts.fleet_pack_healer import (
    PROVENANCE_DRY_RUN,
    PROVENANCE_SYNTHETIC,
    heal_fleet_smartscripts,
    run_autopilot_smartscript_heal_tick,
    sanitize_worktree_for_merge_closeout,
    verify_merge_closeout_post_commit,
)


def _init_git_repo(repo_dir: Path) -> None:
    """Initialize a clean temporary git repository with an initial commit."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo_dir)], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "config", "user.name", "Test User"],
        check=True,
        capture_output=True,
    )
    readme = repo_dir / "README.md"
    readme.write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "init"],
        check=True,
        capture_output=True,
    )


def test_agentic_engine_facade_exports_expected_symbols() -> None:
    """Backward-compatible facade exports all expected public symbols."""
    assert hasattr(agentic_engine, "SmartScriptAgenticEngine")
    assert hasattr(agentic_engine, "AgenticEngineHooks")
    assert hasattr(agentic_engine, "AgenticEngineReceipt")
    assert hasattr(agentic_engine, "Toolset")
    assert hasattr(agentic_engine, "ToolSpec")
    assert hasattr(agentic_engine, "is_forbidden_path")
    assert hasattr(agentic_engine, "resolve_safe_path")
    assert callable(agentic_engine.default_curiosity_toolset)
    assert callable(agentic_engine.scoped_actuation_toolset)
    assert "SmartScriptAgenticEngine" in agentic_engine.__all__


def test_sanitize_missing_worktree_fails_closed(tmp_path: Path) -> None:
    """Missing worktree directory is refused and not reported clean."""
    missing = tmp_path / "does-not-exist"
    result = sanitize_worktree_for_merge_closeout(missing)
    assert result.refused is True
    assert result.clean is False
    assert "does not exist" in result.refusal_reason


def test_sanitize_refuses_active_index_lock_with_ephemeral_artifact(tmp_path: Path) -> None:
    """Active (non-stale) index.lock must be refused even when ephemeral artifacts exist."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    done_file = repo / "DONE.json"
    done_file.write_text('{"status": "ok"}\n', encoding="utf-8")

    lock_file = repo / ".git" / "index.lock"
    lock_file.write_text("locked\n", encoding="utf-8")
    now = time.time()
    os.utime(lock_file, (now, now))

    result = sanitize_worktree_for_merge_closeout(repo, stale_lock_age_seconds=300.0)
    assert result.refused is True
    assert result.clean is False
    assert "index.lock" in result.refusal_reason
    # Ephemeral artifact must NOT be relocated while an active lock is held.
    assert done_file.exists()
    assert lock_file.exists()


def test_sanitize_removes_stale_lock_and_relocates_ephemeral(tmp_path: Path) -> None:
    """Stale index.lock is removed and untracked ephemeral DONE.json is quarantined."""
    repo = tmp_path / "repo"
    quarantine = tmp_path / "quarantine"
    _init_git_repo(repo)

    done_file = repo / "DONE.json"
    done_file.write_text('{"status": "ok"}\n', encoding="utf-8")

    lock_file = repo / ".git" / "index.lock"
    lock_file.write_text("stale\n", encoding="utf-8")
    old = time.time() - 600.0
    os.utime(lock_file, (old, old))

    result = sanitize_worktree_for_merge_closeout(
        repo,
        quarantine_root=quarantine,
        stale_lock_age_seconds=300.0,
    )
    assert result.refused is False
    assert result.clean is True
    assert not lock_file.exists()
    assert not done_file.exists()
    assert "DONE.json" in result.relocated_artifacts
    assert result.quarantine_dir


def test_sanitize_refuses_tracked_dirty_file(tmp_path: Path) -> None:
    """Tracked modified files are never touched or relocated."""
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    readme = repo / "README.md"
    readme.write_text("modified\n", encoding="utf-8")

    result = sanitize_worktree_for_merge_closeout(repo)
    assert result.refused is True
    assert result.clean is False
    assert "README.md" in result.tracked_dirty


def test_verify_merge_closeout_post_commit_states(tmp_path: Path) -> None:
    """Post-commit verifier reports ok=True only on a clean worktree."""
    missing = tmp_path / "missing"
    res_missing = verify_merge_closeout_post_commit(missing)
    assert res_missing.ok is False
    assert res_missing.clean_worktree is False

    repo = tmp_path / "repo"
    _init_git_repo(repo)
    res_clean = verify_merge_closeout_post_commit(repo)
    assert res_clean.ok is True
    assert res_clean.clean_worktree is True
    assert res_clean.reason == "clean"

    (repo / "README.md").write_text("dirty\n", encoding="utf-8")
    res_dirty = verify_merge_closeout_post_commit(repo)
    assert res_dirty.ok is False
    assert res_dirty.clean_worktree is False
    assert "README.md" in res_dirty.tracked_dirty


def test_heal_fleet_smartscripts_fast_path(tmp_path: Path) -> None:
    """Healthy empty store takes the fast path with zero degraded or drifted packs."""
    repo = tmp_path / "repo"
    store = repo / ".ops" / "smartscripts"
    store.mkdir(parents=True, exist_ok=True)

    report = heal_fleet_smartscripts(
        repo,
        store_dir=store,
        dry_run=True,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert report.skipped_fast_path is True
    assert report.degraded_before == []
    assert report.drifted_before == []
    assert report.healed == []
    assert report.refused == []
    assert report.dry_run is True
    assert report.provenance == PROVENANCE_SYNTHETIC


def test_run_autopilot_heal_tick_happy_and_error(tmp_path: Path) -> None:
    """Autopilot tick returns ok=True on healthy run and ok=False with error on exception."""
    repo = tmp_path / "repo"
    store = repo / ".ops" / "smartscripts"
    store.mkdir(parents=True, exist_ok=True)

    ok_payload = run_autopilot_smartscript_heal_tick(
        repo,
        store_dir=store,
        dry_run=True,
        provenance=PROVENANCE_DRY_RUN,
    )
    assert ok_payload["ok"] is True
    assert ok_payload["skipped_fast_path"] is True

    with patch(
        "fractalpus.smartscripts.fleet_pack_healer.heal_fleet_smartscripts",
        side_effect=RuntimeError("synthetic boom"),
    ):
        err_payload = run_autopilot_smartscript_heal_tick(
            repo,
            store_dir=store,
            dry_run=True,
        )
    assert err_payload["ok"] is False
    assert "synthetic boom" in err_payload["error"]
