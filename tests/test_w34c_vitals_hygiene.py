"""Unit tests for advisory registry/worktree hygiene check in scripts/org_vitals.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import org_vitals  # noqa: E402


def test_missing_ops_and_non_git_dir_clean(tmp_path: Path) -> None:
    report = org_vitals.check_registry_worktree_hygiene(tmp_path, fast_local_only=False)
    assert report["status"] == "ok"
    assert report["severity"] == "advisory"
    assert report["stale_registry_count"] == 0
    assert report["corrupt_registry_count"] == 0
    assert report["orphaned_worktree_count"] == 0
    assert report["findings"] == []
    assert report["alarms"] == []
    assert report["git_skipped"] is True


def test_corrupt_registry_json_is_advisory_no_crash(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    (ops / "agent_registry.json").write_text("{not valid json", encoding="utf-8")

    report = org_vitals.check_registry_worktree_hygiene(tmp_path, fast_local_only=True)
    assert report["status"] == "advisory"
    assert report["severity"] == "advisory"
    assert report["corrupt_registry_count"] == 1
    assert report["stale_registry_count"] == 0
    assert len(report["alarms"]) == 1
    assert report["alarms"][0]["code"] == "REGISTRY_WORKTREE_HYGIENE"
    assert report["alarms"][0]["severity"] == "advisory"


def test_stale_and_fresh_registry_entries(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    ops.mkdir()
    now = 1_700_000_000.0
    data = {
        "entries": {
            "fresh_worker": {"updated_at": now - 60.0},
            "stale_worker": {"updated_at": now - 10_000.0},
        }
    }
    (ops / "shift_registry.json").write_text(json.dumps(data), encoding="utf-8")

    report = org_vitals.check_registry_worktree_hygiene(
        tmp_path,
        max_stale_age_s=3600.0,
        now_ts=now,
        fast_local_only=True,
    )
    assert report["status"] == "advisory"
    assert report["stale_registry_count"] == 1
    assert report["corrupt_registry_count"] == 0
    assert report["git_skipped"] is True
    assert report["findings"][0]["kind"] == "stale_registry_entry"
    assert report["findings"][0]["entry"] == "stale_worker"


def test_orphaned_worktree_detected_via_mocked_git(tmp_path: Path) -> None:
    missing_wt = tmp_path / "ghost-worktree"
    stdout = (
        f"worktree {tmp_path}\n"
        "HEAD 0000000000000000000000000000000000000000\n"
        "branch refs/heads/main\n"
        "\n"
        f"worktree {missing_wt}\n"
        "HEAD 1111111111111111111111111111111111111111\n"
        "branch refs/heads/old\n"
        "prunable gitdir file points to non-existent location\n"
        "\n"
    )
    fake_proc = subprocess.CompletedProcess(
        args=["git", "worktree", "list", "--porcelain"],
        returncode=0,
        stdout=stdout,
        stderr="",
    )
    with mock.patch.object(org_vitals.subprocess, "run", return_value=fake_proc):
        report = org_vitals.check_registry_worktree_hygiene(tmp_path, fast_local_only=False)

    assert report["status"] == "advisory"
    assert report["orphaned_worktree_count"] == 1
    assert report["git_skipped"] is False
    assert report["findings"][0]["kind"] == "orphaned_worktree"


def test_git_timeout_fails_open(tmp_path: Path) -> None:
    with mock.patch.object(
        org_vitals.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd="git", timeout=5.0),
    ):
        report = org_vitals.check_registry_worktree_hygiene(tmp_path, fast_local_only=False)

    assert report["status"] == "ok"
    assert report["orphaned_worktree_count"] == 0
    assert report["git_skipped"] is True
    assert report["alarms"] == []


def test_run_vitals_includes_registry_worktree_hygiene(tmp_path: Path) -> None:
    report = org_vitals.run_vitals(repo_root=tmp_path, fast_local_only=True)
    assert "registry_worktree_hygiene" in report["checks"]
    assert report["checks"]["registry_worktree_hygiene"]["severity"] == "advisory"
