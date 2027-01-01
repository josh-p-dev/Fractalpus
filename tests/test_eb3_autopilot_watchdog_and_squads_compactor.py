"""Behavioral tests for EB-3 #8710: watchdog/hub timeouts, squads.jsonl <=4KB & smartscripts <200 GC."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import patch

from fractalpus.autopilot.disk_worktree_watchdog import (
    DEFAULT_SCAN_DEADLINE_SECONDS,
    DiskWorktreeWatchdog,
)
from fractalpus.autopilot.multi_repo_hub import MultiRepoAutopilotHub
from fractalpus.smartscripts.store_gc import run_store_gc
from fractalpus.vitals.bom_and_jsonl_compactor import run_bom_and_jsonl_compaction


def _fake_completed(args: list[str], stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr="")


def test_watchdog_default_deadline_and_deferral(tmp_path: Path) -> None:
    assert DEFAULT_SCAN_DEADLINE_SECONDS <= 5.0

    main_wt = tmp_path / "repo"
    main_wt.mkdir()
    wt_paths = [tmp_path / f"wt-{i}" for i in range(6)]
    for wt in wt_paths:
        wt.mkdir()
        (wt / ".git").write_text("gitdir: fake\n", encoding="utf-8")
        # Make worktrees older than min_age_seconds
        old_ts = time.time() - 7200
        os.utime(wt, (old_ts, old_ts))
        os.utime(wt / ".git", (old_ts, old_ts))

    porcelain_lines = [
        f"worktree {main_wt}",
        "HEAD aaaaaaa",
        "branch refs/heads/main",
        "",
    ]
    for i, wt in enumerate(wt_paths):
        porcelain_lines.extend(
            [
                f"worktree {wt}",
                f"HEAD bbbbbb{i}",
                f"branch refs/heads/feat-{i}",
                "",
            ]
        )
    porcelain = "\n".join(porcelain_lines)

    status_calls: list[Path] = []

    def fake_subprocess_run(
        cmd: list[str], *, cwd: str | Path | None = None, timeout: float = 30.0, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        args = list(cmd[1:])
        cwd_path = Path(cwd) if cwd is not None else None
        if args[:2] == ["worktree", "list"]:
            return _fake_completed(cmd, stdout=porcelain)
        if args[:2] == ["rev-parse", "--verify"]:
            return _fake_completed(cmd, stdout="aaaaaaa\n")
        if args[:2] == ["status", "--porcelain"]:
            if cwd_path is not None:
                status_calls.append(cwd_path)
            time.sleep(0.08)
            return _fake_completed(cmd, stdout="")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return _fake_completed(cmd, returncode=0)
        return _fake_completed(cmd, stdout="")

    wd = DiskWorktreeWatchdog(main_wt, min_age_seconds=60.0)
    with patch(
        "fractalpus.autopilot.disk_worktree_watchdog.subprocess.run",
        side_effect=fake_subprocess_run,
    ):
        t0 = time.monotonic()
        records = wd.list_worktrees(scan_deadline_seconds=0.12)
        elapsed = time.monotonic() - t0

    assert elapsed < 2.0
    deferred = [r for r in records if r.protected_reason == "scan_budget_deferred"]
    assert deferred, "expected uninspected worktrees to be deferred fail-closed"
    assert len(status_calls) < len(wt_paths)


def test_watchdog_dirty_status_cache_and_mtime_invalidation(tmp_path: Path) -> None:
    main_wt = tmp_path / "repo"
    main_wt.mkdir()
    wt = tmp_path / "wt-cached"
    wt.mkdir()
    git_file = wt / ".git"
    git_file.write_text("gitdir: fake\n", encoding="utf-8")
    old_ts = time.time() - 7200
    os.utime(wt, (old_ts, old_ts))
    os.utime(git_file, (old_ts, old_ts))

    porcelain = "\n".join(
        [
            f"worktree {main_wt}",
            "HEAD aaaaaaa",
            "branch refs/heads/main",
            "",
            f"worktree {wt}",
            "HEAD bbbbbbb",
            "branch refs/heads/feat-cached",
            "",
        ]
    )

    status_calls = 0

    def fake_subprocess_run(
        cmd: list[str], *, cwd: str | Path | None = None, timeout: float = 30.0, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        nonlocal status_calls
        args = list(cmd[1:])
        if args[:2] == ["worktree", "list"]:
            return _fake_completed(cmd, stdout=porcelain)
        if args[:2] == ["rev-parse", "--verify"]:
            return _fake_completed(cmd, stdout="aaaaaaa\n")
        if args[:2] == ["status", "--porcelain"]:
            status_calls += 1
            return _fake_completed(cmd, stdout="")
        if args[:2] == ["merge-base", "--is-ancestor"]:
            return _fake_completed(cmd, returncode=0)
        return _fake_completed(cmd, stdout="")

    wd = DiskWorktreeWatchdog(main_wt, min_age_seconds=60.0)
    with patch(
        "fractalpus.autopilot.disk_worktree_watchdog.subprocess.run",
        side_effect=fake_subprocess_run,
    ):
        wd.list_worktrees(scan_deadline_seconds=4.0)
        assert status_calls == 1
        # Unchanged mtime -> cache hit
        wd.list_worktrees(scan_deadline_seconds=4.0)
        assert status_calls == 1
        # Bump mtime -> cache invalidated
        new_ts = old_ts + 120
        os.utime(wt, (new_ts, new_ts))
        wd.list_worktrees(scan_deadline_seconds=4.0)
        assert status_calls == 2


def test_multi_repo_hub_bounded_subsystem_timeouts(tmp_path: Path) -> None:
    hub = MultiRepoAutopilotHub(hub_dir=tmp_path / "hub_state")
    repo_dir = tmp_path / "sample_repo"
    repo_dir.mkdir()

    captured: dict[str, object] = {}

    class DummySupervisor:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def tick(self, *, dry_run: bool = False) -> dict[str, object]:
            return {"status": "running", "dry_run": dry_run}

    with (
        patch("fractalpus.autopilot.native_hub_bridge.resolve_autopilot_hub_bin", return_value=None),
        patch(
            "fractalpus.autopilot.daemon_supervisor.AutopilotDaemonSupervisor",
            DummySupervisor,
        ),
    ):
        res = hub._default_tick(repo_dir, {"dry_run": True})

    assert res["status"] == "running"
    timeouts = captured["subsystem_timeouts"]
    assert isinstance(timeouts, dict)
    assert timeouts["disk_worktree_watchdog"] <= 10.0
    assert timeouts["downstream_auto_upgrade"] <= 30.0
    assert timeouts["downstream_auto_upgrade"] < 240.0


def test_bom_and_jsonl_compactor_compacts_root_squads_jsonl(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    squads_path = ops_dir / "squads.jsonl"
    oversized_row = {
        "squad_id": "squad-alpha",
        "id": "rec-1",
        "status": "active",
        "blob": "x" * 75000,
    }
    squads_path.write_text(json.dumps(oversized_row) + "\n", encoding="utf-8")

    result = run_bom_and_jsonl_compaction(tmp_path, max_row_bytes=4096)
    assert ".ops/squads.jsonl" in result["jsonl_compaction"]
    lines = [line for line in squads_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) <= 4096
    parsed = json.loads(lines[0])
    assert parsed.get("squad_id") == "squad-alpha"


def test_store_gc_enforces_max_total_files_cap(tmp_path: Path) -> None:
    store = tmp_path / "smartscripts"
    store.mkdir()

    # Protected pinned skill dir
    pinned = store / "pinned-skill"
    pinned.mkdir()
    (pinned / "active.json").write_text(
        json.dumps({"active": True, "pinned": True, "active_version": 1}),
        encoding="utf-8",
    )
    (pinned / "v1.manifest.json").write_text(
        json.dumps({"skill_id": "pinned-skill", "pinned": True, "version": 1}),
        encoding="utf-8",
    )

    # Create 458 total files by adding old unpinned loose files
    now = time.time()
    existing = 2
    for i in range(458 - existing):
        f = store / f"old_artifact_{i:04d}.tmp"
        f.write_text(f"data-{i}\n", encoding="utf-8")
        ts = now - (10000 - i)
        os.utime(f, (ts, ts))

    receipt = run_store_gc(
        store,
        max_total_files=199,
        rebuild_index=False,
        remove_noise=False,
        repair_hashes=False,
    )
    assert receipt["ok"] is True
    assert receipt["files_before_cap"] == 458
    assert receipt["files_after_cap"] <= 199
    assert receipt["cap_removed_count"] == 458 - 199
    assert (pinned / "active.json").is_file()
    assert (pinned / "v1.manifest.json").is_file()
