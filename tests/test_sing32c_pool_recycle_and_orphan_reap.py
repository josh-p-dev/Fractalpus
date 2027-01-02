"""Behavioral tests for SING-32C (#9887): single-pass orphan reap, lock healing, and pool recycling.

All tests execute against real temporary git repositories (no fake git mock-tautologies).
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
import types
from unittest.mock import patch

from fractalpus.bus import reap_orphans
from fractalpus.bus.speculative_worktree_prewarmer import (
    PREWARM_REGISTRY_FILENAME,
    claim_prewarmed_slot,
)
from fractalpus.bus.worktree_pool import (
    REGISTRY_FILENAME,
    recycle_worktree_to_pool,
)
from fractalpus.bus_cells.worktree_lock_healer import heal_stale_worktree_locks


def _git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_origin_main(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, str]:
    bare = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    bare.mkdir()
    repo.mkdir()
    subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("sing32c\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-u", "origin", "main")
    main_sha = _git(repo, "rev-parse", "origin/main").stdout.strip()
    return repo, bare, main_sha


def _add_sniper_worktree(repo: pathlib.Path, wt_path: pathlib.Path, branch: str) -> None:
    _git(repo, "worktree", "add", "-b", branch, str(wt_path), "origin/main")


def _age_file(path: pathlib.Path, seconds_ago: float) -> None:
    ts = time.time() - seconds_ago
    os.utime(path, (ts, ts))


def _worktree_admin_dir(wt_path: pathlib.Path) -> pathlib.Path:
    dot_git = (wt_path / ".git").read_text(encoding="utf-8").strip()
    assert dot_git.startswith("gitdir:")
    admin = pathlib.Path(dot_git[len("gitdir:") :].strip())
    if not admin.is_absolute():
        admin = (wt_path / admin).resolve()
    return admin


def test_clean_retired_sniper_worktree_recycled_fast_and_claimable(tmp_path: pathlib.Path) -> None:
    repo, _bare, main_sha = _init_repo_with_origin_main(tmp_path)
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    wt = tmp_path / "wt-sniper-clean"
    _add_sniper_worktree(repo, wt, "sniper/clean-1")

    # Advance sniper branch by one commit so recycling must actually detach back to origin/main.
    (wt / "feature.txt").write_text("done\n", encoding="utf-8")
    _git(wt, "add", "feature.txt")
    _git(wt, "commit", "-m", "sniper work")
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() != main_sha

    real_run = subprocess.run
    git_calls: list[list[str]] = []

    def counting_run(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]) == "git":
            git_calls.append([str(part) for part in cmd])
        return real_run(cmd, *args, **kwargs)

    with patch("fractalpus.bus.worktree_pool.subprocess.run", side_effect=counting_run):
        res = recycle_worktree_to_pool(
            repo,
            wt,
            base_ref="origin/main",
            ops_dir=ops_dir,
            retired_cid="sniper-cid-1",
        )

    assert res["ok"] is True
    assert res["recycled"] is True
    assert res["base_ref"] == "origin/main"
    assert len(git_calls) <= 2, f"expected <= 2 git calls (status + detach), got {git_calls}"

    # Recycled worktree must be cleanly detached at origin/main.
    head_sha = _git(wt, "rev-parse", "HEAD").stdout.strip()
    assert head_sha == main_sha
    sym_ref = subprocess.run(
        ["git", "-C", str(wt), "symbolic-ref", "-q", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sym_ref.returncode != 0, "recycled pool worktree must be detached HEAD"

    # Pool registry contains an available recycled entry and is immediately claimable.
    pool_data = json.loads((ops_dir / PREWARM_REGISTRY_FILENAME).read_text(encoding="utf-8"))
    assert len(pool_data["slots"]) == 1
    assert pool_data["slots"][0]["status"] == "available"

    claimed = claim_prewarmed_slot(
        repo,
        branch="sniper/reused-2",
        target_slot="slot-2",
        base_ref="origin/main",
        ops_dir=ops_dir,
    )
    assert claimed is not None
    assert pathlib.Path(claimed["worktree_path"]).resolve() == wt.resolve()
    assert claimed["branch"] == "sniper/reused-2"
    assert _git(wt, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == "sniper/reused-2"


def test_dirty_and_active_leased_worktrees_are_never_recycled(tmp_path: pathlib.Path) -> None:
    repo, _bare, _main_sha = _init_repo_with_origin_main(tmp_path)
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)

    # 1. Dirty worktree (modified/untracked file) must NEVER be recycled.
    dirty_wt = tmp_path / "wt-sniper-dirty"
    _add_sniper_worktree(repo, dirty_wt, "sniper/dirty")
    (dirty_wt / "untracked.txt").write_text("wip\n", encoding="utf-8")

    dirty_res = recycle_worktree_to_pool(
        repo,
        dirty_wt,
        base_ref="origin/main",
        ops_dir=ops_dir,
        retired_cid="cid-dirty",
    )
    assert dirty_res["ok"] is True
    assert dirty_res["recycled"] is False
    assert dirty_res["reason"] == "dirty_worktree"
    assert (dirty_wt / "untracked.txt").exists()

    # 2. Active-leased worktree registered under another conversation ID must NEVER be recycled.
    active_wt = tmp_path / "wt-sniper-active"
    _add_sniper_worktree(repo, active_wt, "sniper/active")
    (ops_dir / REGISTRY_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "entries": [
                    {
                        "conversation_id": "cid-live-owner",
                        "worktree_path": str(active_wt.resolve()),
                        "branch": "sniper/active",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    leased_res = recycle_worktree_to_pool(
        repo,
        active_wt,
        base_ref="origin/main",
        ops_dir=ops_dir,
        retired_cid="cid-someone-else",
    )
    assert leased_res["ok"] is True
    assert leased_res["recycled"] is False
    assert leased_res["reason"] == "active_leased"

    # 3. Explicitly active worktree path must NEVER be recycled.
    explicit_res = recycle_worktree_to_pool(
        repo,
        active_wt,
        base_ref="origin/main",
        ops_dir=ops_dir,
        retired_cid="cid-live-owner",
        active_worktrees=[active_wt],
    )
    assert explicit_res["ok"] is True
    assert explicit_res["recycled"] is False
    assert explicit_res["reason"] == "active_leased"
    assert not (ops_dir / PREWARM_REGISTRY_FILENAME).exists()


def test_lock_healer_heals_dead_pid_and_expired_locks_but_preserves_fresh_active_locks(
    tmp_path: pathlib.Path,
) -> None:
    repo, _bare, _main_sha = _init_repo_with_origin_main(tmp_path)
    wt = tmp_path / "wt-locks"
    _add_sniper_worktree(repo, wt, "sniper/locks")
    admin = _worktree_admin_dir(wt)

    # Dead-PID worktree locked file (even if freshly written) MUST be healed.
    wt_locked = admin / "locked"
    wt_locked.write_text("pid=99999999\n", encoding="utf-8")

    # Expired mtime index.lock with no PID MUST be healed.
    wt_index_lock = admin / "index.lock"
    wt_index_lock.write_text("", encoding="utf-8")
    _age_file(wt_index_lock, 300.0)

    # Fresh lock with no PID on primary repo MUST be untouched.
    fresh_lock = repo / ".git" / "index.lock"
    fresh_lock.write_text("", encoding="utf-8")

    receipt = heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=False)
    healed_paths = {pathlib.Path(item["path"]).resolve() for item in receipt["healed_locks"]}
    skipped_paths = {pathlib.Path(item["path"]).resolve() for item in receipt["skipped_live_locks"]}

    assert wt_locked.resolve() in healed_paths
    assert wt_index_lock.resolve() in healed_paths
    assert fresh_lock.resolve() in skipped_paths
    assert not wt_locked.exists()
    assert not wt_index_lock.exists()
    assert fresh_lock.exists()

    # Live-PID locked file MUST be untouched even if old.
    wt_locked.write_text(f"pid={os.getpid()}\n", encoding="utf-8")
    _age_file(wt_locked, 600.0)
    receipt2 = heal_stale_worktree_locks(repo, min_age_seconds=60.0, dry_run=False)
    skipped2 = {pathlib.Path(item["path"]).resolve() for item in receipt2["skipped_live_locks"]}
    assert wt_locked.resolve() in skipped2
    assert wt_locked.exists()


def test_reap_orphans_executes_single_git_worktree_list_pass(tmp_path: pathlib.Path) -> None:
    reap_orphans.clear_shift_card_cache()
    repo, _bare, _main_sha = _init_repo_with_origin_main(tmp_path)
    shifts_dir = repo / ".ops" / "shifts" / "active"
    shifts_dir.mkdir(parents=True, exist_ok=True)

    wt_paths: list[pathlib.Path] = []
    for idx in range(5):
        wt = tmp_path / f"wt-pass-{idx}"
        _add_sniper_worktree(repo, wt, f"sniper/pass-{idx}")
        wt_paths.append(wt)
        card = {
            "conversation_id": f"cid-pass-{idx}",
            "slot": f"slot-pass-{idx}",
            "level": "L3",
            "status": "retired",
            "retired": True,
            "archived": False,
            "active": False,
            "worktree_path": str(wt),
            "retired_utc": "2025-01-01T00:00:00Z",
            "updated_utc": "2025-01-01T00:00:00Z",
        }
        (shifts_dir / f"cid-pass-{idx}.json").write_text(json.dumps(card), encoding="utf-8")

    live_states = {f"cid-pass-{idx}": "IDLE" for idx in range(5)}
    bus = types.SimpleNamespace(
        call_cs=lambda method, payload, **kw: (
            {
                "conversations": [
                    {
                        "conversationId": cid,
                        "state": {"runState": f"RUN_STATE_{st}"},
                        "annotations": {"pinned": False},
                    }
                    for cid, st in live_states.items()
                ]
            }
            if method == "ListConversations"
            else {
                "conversation": {
                    "conversationId": payload.get("conversationId", ""),
                    "state": {"runState": "RUN_STATE_IDLE"},
                    "annotations": {"pinned": False},
                }
            }
        ),
        _apply_conversation_pin=lambda cid, **kw: True,
    )

    real_run = subprocess.run
    wt_list_calls = 0

    def counting_run(cmd, *args, **kwargs):
        nonlocal wt_list_calls
        if (
            isinstance(cmd, (list, tuple))
            and "worktree" in cmd
            and "list" in cmd
            and "--porcelain" in cmd
        ):
            wt_list_calls += 1
        return real_run(cmd, *args, **kwargs)

    with patch.object(reap_orphans.subprocess, "run", side_effect=counting_run):
        res = reap_orphans.sweep_orphans(
            shifts_dir=str(shifts_dir.parent),
            repo_root=str(repo),
            dry_run=True,
            include_workspace_sweep=False,
            org_bus_mod=bus,
        )

    assert res["ok"] is True
    assert wt_list_calls == 1, f"expected 1 git worktree list pass, got {wt_list_calls}"
    assert set(res["skipped_dirty_worktree"]) == set(live_states)
