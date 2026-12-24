"""Tests for fractalpus.train_state durable merge-train state primitives."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import types
from unittest import mock

import pytest

from fractalpus import train_state
from fractalpus.train_state import (
    DEFAULT_ASTRA_CACHE_TTL_SECONDS,
    DEFAULT_LOCK_GRACE_SECONDS,
    DEFAULT_LOCK_TTL_SECONDS,
    LOCK_HELD_EXIT_CODE,
    TrainLockError,
    TrainLockHeldError,
    acquire_train_lock,
    append_wal_entry,
    get_astra_cache_entry,
    get_train_lock_path,
    inspect_train_lock,
    load_latest_checkpoint,
    make_astra_cache_key,
    put_astra_cache_entry,
    reconcile_orphans,
    recover_run_state,
    release_train_lock,
    renew_train_lock,
    replay_wal,
    run_lock_status_cli,
    run_recover_cli,
    train_lock,
    write_checkpoint,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_repo(base: Path) -> Path:
    repo = base / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


class TestTrainLock:
    def test_acquire_inspect_renew_release(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        t0 = 1_700_000_000.0
        lease = acquire_train_lock(ops, scope="Main", run_id="r1", now=t0)
        assert lease.lock_path.exists()
        assert lease.lock_path == get_train_lock_path(ops, "main")
        assert lease.payload["ttl_seconds"] == DEFAULT_LOCK_TTL_SECONDS

        status = inspect_train_lock(ops, scope="main", now=t0 + 5)
        assert status["held"] is True
        assert status["stale"] is False
        assert status["reason"] == "active"
        assert status["pid_alive"] is True
        assert status["age_seconds"] == 5.0

        updated = renew_train_lock(lease.lock_path, lease.owner_token, now=t0 + 20)
        assert updated["heartbeat_utc"] != lease.payload["acquired_utc"]

        with pytest.raises(TrainLockError):
            renew_train_lock(lease.lock_path, "wrong-token", now=t0 + 25)

        with pytest.raises(TrainLockError):
            release_train_lock(lease.lock_path, "wrong-token")
        assert lease.lock_path.exists()

        assert release_train_lock(lease.lock_path, lease.owner_token) is True
        assert not lease.lock_path.exists()
        assert release_train_lock(lease.lock_path, lease.owner_token) is False

    def test_contention_raises_exit_code_75(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        t0 = 1_700_000_000.0
        lease = acquire_train_lock(ops, scope="release", run_id="r1", now=t0)
        try:
            with pytest.raises(TrainLockHeldError) as exc_info:
                acquire_train_lock(ops, scope="release", run_id="r2", now=t0 + 1)
            assert exc_info.value.exit_code == LOCK_HELD_EXIT_CODE == 75
        finally:
            lease.release()

    def test_stale_takeover_dead_pid(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        t0 = 1_700_000_000.0
        with mock.patch.object(train_state, "is_pid_alive", return_value=False):
            acquire_train_lock(ops, scope="s", run_id="old", pid=999999, now=t0)
            status = inspect_train_lock(ops, scope="s", now=t0 + 1)
            assert status["stale"] is True
            assert status["reason"] == "dead_pid"
            new_lease = acquire_train_lock(ops, scope="s", run_id="new", now=t0 + 2)
            assert new_lease.payload["run_id"] == "new"
            new_lease.release()

    def test_stale_takeover_ttl_plus_grace(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        t0 = 1_700_000_000.0
        acquire_train_lock(
            ops,
            scope="s",
            run_id="old",
            host="other-host.local",
            ttl_seconds=DEFAULT_LOCK_TTL_SECONDS,
            grace_seconds=DEFAULT_LOCK_GRACE_SECONDS,
            now=t0,
        )
        # Within TTL + grace: must NOT take over.
        with pytest.raises(TrainLockHeldError):
            acquire_train_lock(
                ops,
                scope="s",
                run_id="new",
                host="this-host.local",
                now=t0 + DEFAULT_LOCK_TTL_SECONDS + DEFAULT_LOCK_GRACE_SECONDS - 1,
            )
        # Past TTL + grace: stale takeover succeeds.
        new_lease = acquire_train_lock(
            ops,
            scope="s",
            run_id="new",
            host="this-host.local",
            now=t0 + DEFAULT_LOCK_TTL_SECONDS + DEFAULT_LOCK_GRACE_SECONDS + 5,
        )
        assert new_lease.payload["run_id"] == "new"
        new_lease.release()

    def test_corrupt_lock_respects_grace(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        lock_path = get_train_lock_path(ops, "s")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text("{corrupt", encoding="utf-8")
        now_ts = lock_path.stat().st_mtime

        with pytest.raises(TrainLockHeldError):
            acquire_train_lock(ops, scope="s", grace_seconds=30, now=now_ts + 5)

        lease = acquire_train_lock(ops, scope="s", grace_seconds=30, now=now_ts + 35)
        assert lease.lock_path.exists()
        lease.release()

    def test_context_manager_cleans_up_on_exception(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        with pytest.raises(RuntimeError, match="boom"):
            with train_lock(ops, scope="ctx", run_id="r-ctx") as lease:
                assert lease.lock_path.exists()
                raise RuntimeError("boom")
        assert inspect_train_lock(ops, scope="ctx")["held"] is False


class TestWalAndCheckpoint:
    def test_wal_checkpoint_recovery_and_truncated_tail(self, tmp_path: Path) -> None:
        run_dir = tmp_path / ".ops" / "train_runs" / "run-1"
        append_wal_entry(run_dir, {"seq": 1, "event": "start", "patch": {"phase": "init"}})
        append_wal_entry(run_dir, {"seq": 2, "event": "batch", "patch": {"batch": ["a"]}})
        cp_path = write_checkpoint(run_dir, {"seq": 2, "phase": "gated", "batch": ["a"]})
        assert cp_path.exists()
        assert load_latest_checkpoint(run_dir)["phase"] == "gated"

        append_wal_entry(run_dir, {"seq": 3, "event": "merge", "patch": {"merged": ["a"]}})
        append_wal_entry(run_dir, {"seq": 4, "event": "done", "patch": {"phase": "complete"}})

        # Simulate crash leaving a truncated trailing JSONL line.
        wal_path = run_dir / "wal.jsonl"
        with open(wal_path, "a", encoding="utf-8") as handle:
            handle.write('{"seq": 5, "event": "partial')

        replayed = replay_wal(run_dir, since_seq=2)
        assert [e["seq"] for e in replayed] == [3, 4]

        recovered = recover_run_state(run_dir)
        assert recovered["checkpoint_found"] is True
        assert recovered["checkpoint_seq"] == 2
        assert recovered["replayed_count"] == 2
        assert recovered["last_seq"] == 4
        assert recovered["wal_truncated"] is True
        assert recovered["state"]["phase"] == "complete"
        assert recovered["state"]["merged"] == ["a"]


class TestAstraCache:
    def test_exact_tuple_reordered_hit_no_subset_hit_and_ttl(self, tmp_path: Path) -> None:
        ops = tmp_path / ".ops"
        t0 = 1_700_000_000.0
        items_a = [("feat/b", "b" * 40), ("feat/a", "a" * 40)]
        items_a_reordered = [("feat/a", "a" * 40), ("feat/b", "b" * 40)]
        subset = [("feat/a", "a" * 40)]

        assert make_astra_cache_key(items_a) == make_astra_cache_key(items_a_reordered)
        assert make_astra_cache_key(items_a) != make_astra_cache_key(subset)

        put_astra_cache_entry(
            ops,
            items_a,
            {"pass": True, "score": 1.0},
            ttl_seconds=DEFAULT_ASTRA_CACHE_TTL_SECONDS,
            now=t0,
        )

        # Exact & reordered same-set hits.
        hit = get_astra_cache_entry(ops, items_a_reordered, now=t0 + 10)
        assert hit is not None
        assert hit["verdict"] == {"pass": True, "score": 1.0}

        # Single-branch subset MUST miss.
        assert get_astra_cache_entry(ops, subset, now=t0 + 10) is None

        # TTL expiry MUST miss.
        assert (
            get_astra_cache_entry(
                ops,
                items_a,
                ttl_seconds=DEFAULT_ASTRA_CACHE_TTL_SECONDS,
                now=t0 + DEFAULT_ASTRA_CACHE_TTL_SECONDS + 1,
            )
            is None
        )


class TestReconcileOrphans:
    def test_fallback_clean_removed_dirty_skipped_no_force(self, tmp_path: Path) -> None:
        repo = _init_temp_repo(tmp_path)
        clean_wt = tmp_path / "_train_clean_1"
        dirty_wt = tmp_path / "_train_dirty_2"
        _git(repo, "worktree", "add", "-b", "br-clean", str(clean_wt), "main")
        _git(repo, "worktree", "add", "-b", "br-dirty", str(dirty_wt), "main")
        (dirty_wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")

        real_run = subprocess.run
        recorded_cmds: list[list[str]] = []

        def spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, list):
                recorded_cmds.append(cmd)
            return real_run(cmd, *args, **kwargs)

        with (
            mock.patch.dict(sys.modules, {"fractalpus.worktree_ops": None}),
            mock.patch("subprocess.run", side_effect=spy_run),
            mock.patch("shutil.rmtree", side_effect=AssertionError("rmtree forbidden")),
        ):
            summary = reconcile_orphans(repo, dry_run=False)

        assert summary["scanned"] == 2
        assert str(clean_wt) in summary["removed"]
        assert str(dirty_wt) in summary["skipped"]
        assert not clean_wt.exists()
        assert dirty_wt.exists()
        dirty_entry = next(r for r in summary["results"] if r["path"] == str(dirty_wt))
        assert dirty_entry["status"] == "skipped_dirty_orphan"
        for cmd in recorded_cmds:
            assert "--force" not in cmd

    def test_delegates_to_worktree_ops_when_available(self, tmp_path: Path) -> None:
        repo = _init_temp_repo(tmp_path)
        clean_wt = tmp_path / "_train_delegated_1"
        _git(repo, "worktree", "add", "-b", "br-del", str(clean_wt), "main")

        called_with: list[Path] = []
        fake_mod = types.ModuleType("fractalpus.worktree_ops")

        def fake_remove(path):
            called_with.append(Path(path))
            return {"ok": True}

        fake_mod.remove_worktree_safe = fake_remove  # type: ignore[attr-defined]

        with mock.patch.dict(sys.modules, {"fractalpus.worktree_ops": fake_mod}):
            summary = reconcile_orphans(repo, dry_run=False)

        assert called_with == [clean_wt]
        assert summary["removed"] == [str(clean_wt)]
        assert summary["results"][0]["method"] == "worktree_ops"


class TestCliHelpers:
    def test_lock_status_cli_json(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        ops = tmp_path / ".ops"
        rc = run_lock_status_cli(["--json", "--ops-dir", str(ops), "--scope", "alpha"])
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["held"] is False
        assert data["scope"] == "alpha"

    def test_recover_cli_json_dry_run(self, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        repo = _init_temp_repo(tmp_path)
        ops = tmp_path / ".ops"
        run_dir = ops / "train_runs" / "r42"
        append_wal_entry(run_dir, {"seq": 1, "patch": {"phase": "ok"}})

        rc = run_recover_cli(
            [
                "--json",
                "--ops-dir",
                str(ops),
                "--repo-root",
                str(repo),
                "--run-id",
                "r42",
                "--dry-run",
            ]
        )
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["dry_run"] is True
        assert data["recovery"]["last_seq"] == 1
        assert data["orphans"]["scanned"] == 0
