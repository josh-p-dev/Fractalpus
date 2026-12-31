"""Behavioral edge tests for disk_worktree_watchdog and fast_boot_watchdog."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import pytest

from fractalpus.autopilot.disk_worktree_watchdog import (
    DiskWorktreeWatchdog,
    worktree_claim_lock,
)
from fractalpus.autopilot.fast_boot_watchdog import (
    _has_explicit_activity,
    _has_shallow_worktree_activity,
    _parse_timestamp,
    scan_boot_stalls,
)

_INVALID_NUMBERS = (
    True,
    False,
    float("nan"),
    float("inf"),
    float("-inf"),
    -0.01,
    -1,
    "10",
    None,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo_with_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial")

    wt = tmp_path / "wt-merged"
    _git(repo, "worktree", "add", "-b", "feat/merged", str(wt), "HEAD")
    return repo, wt


class TestDiskWorktreeWatchdogValidation:
    @pytest.mark.parametrize("bad", _INVALID_NUMBERS)
    def test_rejects_invalid_warn_free_gb(self, tmp_path: Path, bad: object) -> None:
        with pytest.raises((TypeError, ValueError), match="warn_free_gb"):
            DiskWorktreeWatchdog(tmp_path, warn_free_gb=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", _INVALID_NUMBERS)
    def test_rejects_invalid_critical_free_gb(self, tmp_path: Path, bad: object) -> None:
        with pytest.raises((TypeError, ValueError), match="critical_free_gb"):
            DiskWorktreeWatchdog(tmp_path, critical_free_gb=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", _INVALID_NUMBERS)
    def test_rejects_invalid_min_age_seconds(self, tmp_path: Path, bad: object) -> None:
        with pytest.raises((TypeError, ValueError), match="min_age_seconds"):
            DiskWorktreeWatchdog(tmp_path, min_age_seconds=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad", _INVALID_NUMBERS)
    def test_claim_lock_rejects_invalid_timeout(self, tmp_path: Path, bad: object) -> None:
        with (
            pytest.raises((TypeError, ValueError), match="timeout_seconds"),
            worktree_claim_lock(tmp_path, timeout_seconds=bad),  # type: ignore[arg-type]
        ):
            pass

    def test_valid_baseline_headroom_and_lock(self, tmp_path: Path) -> None:
        wd = DiskWorktreeWatchdog(
            tmp_path,
            warn_free_gb=10.0,
            critical_free_gb=2.0,
            min_age_seconds=0.0,
        )
        snap = wd.check_disk_headroom()
        assert math.isfinite(snap.free_gb)
        assert math.isfinite(snap.total_gb)
        assert math.isfinite(snap.used_percent)
        assert snap.status in {"green", "warn", "critical"}
        with worktree_claim_lock(tmp_path, timeout_seconds=1.0):
            pass

    def test_corrupt_shift_card_fails_closed_and_preserves_worktree(self, tmp_path: Path) -> None:
        repo, wt = _init_repo_with_worktree(tmp_path)
        shifts = tmp_path / "shifts"
        shifts.mkdir()
        (shifts / "corrupt.json").write_text("{not-valid-json", encoding="utf-8")

        wd = DiskWorktreeWatchdog(repo, min_age_seconds=0.0, shifts_dir=shifts)
        records = wd.list_worktrees(base_ref="HEAD")
        wt_rec = next(r for r in records if Path(r.path).resolve() == wt.resolve())
        assert wt_rec.protected_reason == "ownership_discovery_failed"

        receipt = wd.sweep(dry_run=False, base_ref="HEAD")
        assert wt.exists()
        assert receipt.removed_worktrees == []

    def test_non_dict_shift_card_fails_closed(self, tmp_path: Path) -> None:
        repo, wt = _init_repo_with_worktree(tmp_path)
        shifts = tmp_path / "shifts"
        shifts.mkdir()
        (shifts / "list_card.json").write_text(json.dumps(["unexpected"]), encoding="utf-8")

        wd = DiskWorktreeWatchdog(repo, min_age_seconds=0.0, shifts_dir=shifts)
        records = wd.list_worktrees(base_ref="HEAD")
        wt_rec = next(r for r in records if Path(r.path).resolve() == wt.resolve())
        assert wt_rec.protected_reason == "ownership_discovery_failed"
        assert wt.exists()


class TestFastBootWatchdogValidation:
    @pytest.mark.parametrize("bad", _INVALID_NUMBERS)
    def test_rejects_invalid_stall_threshold(self, bad: object) -> None:
        with pytest.raises((TypeError, ValueError), match="stall_threshold_sec"):
            scan_boot_stalls([], stall_threshold_sec=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad",
        (True, False, float("nan"), float("inf"), float("-inf"), -1, "5"),
    )
    def test_rejects_invalid_restart_threshold(self, bad: object) -> None:
        with pytest.raises((TypeError, ValueError), match="restart_threshold_sec"):
            scan_boot_stalls([], restart_threshold_sec=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad",
        (True, False, float("nan"), float("inf"), float("-inf"), -1, "5"),
    )
    def test_rejects_invalid_now(self, bad: object) -> None:
        with pytest.raises((TypeError, ValueError), match="now"):
            scan_boot_stalls([], now=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad",
        (None, True, False, float("nan"), float("inf"), float("-inf"), "", "not-a-ts"),
    )
    def test_parse_timestamp_rejects_invalid(self, bad: object) -> None:
        assert _parse_timestamp(bad) is None

    def test_explicit_activity_ignores_bool_and_non_finite(self) -> None:
        assert not _has_explicit_activity({"file_activity_count": True}, 1000.0, 180.0)
        assert not _has_explicit_activity({"file_activity_count": float("nan")}, 1000.0, 180.0)
        assert not _has_explicit_activity({"edits_count": float("inf")}, 1000.0, 180.0)
        assert _has_explicit_activity({"file_activity_count": 1}, 1000.0, 180.0)

    def test_shallow_worktree_activity_rejects_non_finite_inputs(self, tmp_path: Path) -> None:
        assert not _has_shallow_worktree_activity(str(tmp_path), float("nan"), 100.0, 60.0)
        assert not _has_shallow_worktree_activity(str(tmp_path), 10.0, float("inf"), 60.0)
        assert not _has_shallow_worktree_activity(str(tmp_path), 10.0, 100.0, float("nan"))

    def test_scan_boot_stalls_baseline_and_malformed_cards(self, tmp_path: Path) -> None:
        (tmp_path / "bad.json").write_text("{broken", encoding="utf-8")
        (tmp_path / "list.json").write_text("[1, 2, 3]", encoding="utf-8")
        (tmp_path / "stalled.json").write_text(
            json.dumps(
                {
                    "conversation_id": "cid-1",
                    "status": "running",
                    "launched_at": 1000.0,
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "active.json").write_text(
            json.dumps(
                {
                    "conversation_id": "cid-2",
                    "status": "running",
                    "launched_at": 1000.0,
                    "file_activity_count": 2,
                }
            ),
            encoding="utf-8",
        )
        report = scan_boot_stalls(tmp_path, stall_threshold_sec=180.0, now=1250.0)
        assert report.scanned_count == 2
        assert report.stalled_count == 1
        assert report.active_count == 1
        assert math.isfinite(report.elapsed_ms)
        assert math.isfinite(report.stall_threshold_sec)
        assert report.directives[0].conversation_id == "cid-1"
        assert report.directives[0].action == "nudge"
