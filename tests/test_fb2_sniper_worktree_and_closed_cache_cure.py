"""Behavioral tests for FB-2 (#9863): closed issue cache TTL/revalidation, unified cache layout, prewarmed sniper worktrees, and disk_floor_gate."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import time
from collections import namedtuple
from typing import Any
from unittest.mock import MagicMock

import pytest

from fractalpus.bus import speculative_worktree_prewarmer as prewarmer
from fractalpus.bus.launch_cells.disk_floor_gate import enforce_disk_floor_gate
from fractalpus.bus.launch_cells.worktree_and_gh import _provision_sniper_worktree
from fractalpus.bus_cells import budget_circuit_cell as bcc
from fractalpus.bus_cells._shared import BusUserError

_Usage = namedtuple("_Usage", ["total", "used", "free"])
_GIB = 1024**3
_REPO = "josh-p-dev/Fractalpus"
_VALID_SPEC_BODY = (
    "## Context\n"
    "Update `fractalpus/bus_cells/budget_circuit_cell.py` to revalidate cached CLOSED issue states.\n\n"
    "## Behavioral Acceptance Criteria\n"
    "- Before 300s cached CLOSED blocked launch -> After <= 5s TTL revalidates once against live GitHub.\n"
)


def _patch_github_cfg(monkeypatch: pytest.MonkeyPatch, ops_dir: pathlib.Path, repo: str = _REPO) -> None:
    fake_cfg = MagicMock()
    fake_cfg.resolve_github.return_value = {"repo": repo, "enforce_issue_binding": True}
    monkeypatch.setattr(bcc, "config_loader", fake_cfg)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))


def _write_json(path: pathlib.Path, payload: dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _git(repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def _init_temp_git_repo(repo: pathlib.Path) -> pathlib.Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# hello\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")
    return repo


def test_closed_issue_uses_short_ttl_and_auto_revalidates_once_on_reopen(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert bcc._CLOSED_ISSUE_CACHE_TTL_S <= 5.0

    ops_dir = tmp_path / ".ops"
    _patch_github_cfg(monkeypatch, ops_dir)
    cache_dir = ops_dir / "github_living_cache"
    slug = _REPO.replace("/", "__")

    # 1. Cached CLOSED entry older than 5s expires immediately on _load_cached_issue.
    stale_closed_path = _write_json(
        cache_dir / f"{slug}_issue_9863.json",
        {
            "cached_at": time.time() - 6.0,
            "repo": _REPO,
            "issue": {"number": 9863, "state": "CLOSED", "title": "FB-2", "body": _VALID_SPEC_BODY, "labels": []},
        },
    )
    assert bcc._load_cached_issue(_REPO, "9863", cwd=tmp_path) is None

    # 2. Fresh (1s old) cached CLOSED entry (both flat and nested) still auto-revalidates once against live GH.
    now = time.time()
    _write_json(
        stale_closed_path,
        {
            "cached_at": now - 1.0,
            "repo": _REPO,
            "issue": {"number": 9863, "state": "CLOSED", "title": "FB-2", "body": _VALID_SPEC_BODY, "labels": []},
        },
    )
    nested_path = _write_json(
        cache_dir / "issues" / "9863.json",
        {
            "cached_at": now - 0.5,
            "repo": _REPO,
            "issue": {"number": 9863, "state": "CLOSED", "title": "FB-2", "body": _VALID_SPEC_BODY, "labels": []},
        },
    )
    calls: list[list[str]] = []

    def fake_run_gh(cmd: list[str]) -> str:
        calls.append(list(cmd))
        return json.dumps(
            {
                "number": 9863,
                "state": "OPEN",
                "title": "FB-2 reopened",
                "body": _VALID_SPEC_BODY,
                "labels": [],
            }
        )

    monkeypatch.setattr(bcc.gh_board, "run_gh", fake_run_gh)
    detail = bcc._enforce_gh_issue_binding(
        slot="sniper_fb2",
        level="L2",
        epic_issue="9861",
        ticket_issue="9863",
        cwd=tmp_path,
    )
    assert detail is not None
    assert detail["issue"] == "9863"
    assert len(calls) == 1

    # Both flat and nested cache files are updated to OPEN.
    flat_after = json.loads(stale_closed_path.read_text(encoding="utf-8"))
    nested_after = json.loads(nested_path.read_text(encoding="utf-8"))
    assert flat_after["issue"]["state"] == "OPEN"
    assert nested_after["issue"]["state"] == "OPEN"


def test_closed_issue_still_blocks_when_live_gh_confirms_closed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    _patch_github_cfg(monkeypatch, ops_dir)
    slug = _REPO.replace("/", "__")
    _write_json(
        ops_dir / "github_living_cache" / f"{slug}_issue_9863.json",
        {
            "cached_at": time.time(),
            "repo": _REPO,
            "issue": {"number": 9863, "state": "CLOSED", "title": "FB-2", "body": _VALID_SPEC_BODY, "labels": []},
        },
    )
    calls: list[list[str]] = []

    def fake_run_gh(cmd: list[str]) -> str:
        calls.append(list(cmd))
        return json.dumps(
            {"number": 9863, "state": "CLOSED", "title": "FB-2", "body": _VALID_SPEC_BODY, "labels": []}
        )

    monkeypatch.setattr(bcc.gh_board, "run_gh", fake_run_gh)
    with pytest.raises(BusUserError, match=r"CLOSED"):
        bcc._enforce_gh_issue_binding(
            slot="sniper_fb2",
            level="L2",
            epic_issue="9861",
            ticket_issue="9863",
            cwd=tmp_path,
        )
    assert len(calls) == 1


def test_unified_flat_and_nested_github_living_cache_resolution(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))
    cache_dir = ops_dir / "github_living_cache"
    slug = _REPO.replace("/", "__")

    # Nested-only entry resolves cleanly.
    _write_json(
        cache_dir / "issues" / "7001.json",
        {
            "fetched_at": "2099-01-01T00:00:00Z",
            "repo": _REPO,
            "issue": {"number": 7001, "state": "OPEN", "title": "Nested issue", "body": _VALID_SPEC_BODY},
        },
    )
    nested = bcc._load_cached_issue(_REPO, "7001", cwd=tmp_path)
    assert nested is not None
    assert nested["title"] == "Nested issue"

    # When both flat and nested exist, the fresher entry wins.
    now = time.time()
    _write_json(
        cache_dir / f"{slug}_issue_7002.json",
        {
            "cached_at": now - 120.0,
            "repo": _REPO,
            "issue": {"number": 7002, "state": "OPEN", "title": "Older flat", "body": _VALID_SPEC_BODY},
        },
    )
    _write_json(
        cache_dir / "issues" / "7002.json",
        {
            "cached_at": now - 1.0,
            "repo": _REPO,
            "issue": {"number": 7002, "state": "OPEN", "title": "Newer nested", "body": _VALID_SPEC_BODY},
        },
    )
    freshest = bcc._load_cached_issue(_REPO, "7002", cwd=tmp_path)
    assert freshest is not None
    assert freshest["title"] == "Newer nested"

    # Entry for a different repo is ignored.
    _write_json(
        cache_dir / "issues" / "7003.json",
        {
            "cached_at": now,
            "repo": "other-org/other-repo",
            "issue": {"number": 7003, "state": "OPEN", "title": "Wrong repo", "body": _VALID_SPEC_BODY},
        },
    )
    assert bcc._load_cached_issue(_REPO, "7003", cwd=tmp_path) is None


def test_provision_sniper_worktree_claims_prewarmed_slot_and_falls_back_on_miss(
    tmp_path: pathlib.Path,
) -> None:
    repo = _init_temp_git_repo(tmp_path / "repo")
    warm_wt = tmp_path / "warm-slot-01"
    _git(repo, "worktree", "add", "--detach", str(warm_wt), "HEAD")

    reg_path = prewarmer._registry_path(repo, None)
    _write_json(
        reg_path,
        {
            "schema_version": "1.0",
            "slots": [
                {
                    "slot_id": "warm-01",
                    "worktree_path": str(warm_wt),
                    "status": "available",
                    "created_utc": "2027-01-01T00:00:00+00:00",
                }
            ],
        },
    )

    claimed = _provision_sniper_worktree(repo, slot="fb2-fast")
    assert claimed is not None
    assert claimed["prewarmed"] is True
    assert claimed["slot_id"] == "warm-01"
    assert pathlib.Path(claimed["worktree_path"]).resolve() == warm_wt.resolve()
    assert claimed["branch"] == "sniper/fb2-fast"
    assert _git(warm_wt, "branch", "--show-current").stdout.strip() == "sniper/fb2-fast"

    # Pool is now exhausted: next call falls back cleanly to a fresh linked worktree.
    fallback = _provision_sniper_worktree(repo, slot="fb2-fallback")
    assert fallback is not None
    assert fallback.get("prewarmed") is not True
    fallback_path = pathlib.Path(fallback["worktree_path"]).resolve()
    assert fallback_path.is_dir()
    assert fallback_path != warm_wt.resolve()
    assert _git(fallback_path, "branch", "--show-current").stdout.strip() == "sniper/fb2-fallback"


def test_disk_floor_gate_no_worktree_pool_checks_repo_drive_not_low_temp_drive(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo_vol"
    temp_dir = tmp_path / "temp_vol"
    repo_dir.mkdir()
    temp_dir.mkdir()
    monkeypatch.delenv("FRACTALPUS_NO_WORKTREE_POOL", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_DISK_GUARD", raising=False)

    # Simulate distinct volumes via public stdlib boundary: repo_dir has 120 GB free, temp_dir has 2 GB free.
    real_splitdrive = os.path.splitdrive

    def fake_splitdrive(p: str | os.PathLike[str]) -> tuple[str, str]:
        s = os.fspath(p)
        if "repo_vol" in s:
            return ("REPO:", s)
        if "temp_vol" in s:
            return ("TEMP:", s)
        return real_splitdrive(s)

    monkeypatch.setattr(os.path, "splitdrive", fake_splitdrive)

    def fake_usage(path: str | pathlib.Path) -> _Usage:
        if "repo_vol" in str(path):
            return _Usage(500 * _GIB, 380 * _GIB, 120 * _GIB)
        return _Usage(100 * _GIB, 98 * _GIB, 2 * _GIB)

    # Default mode (pool enabled) blocks on low temp drive.
    ok_default, report_default = enforce_disk_floor_gate(
        repo_root=repo_dir,
        temp_dir=temp_dir,
        floor_gb=15.0,
        disk_usage_fn=fake_usage,
        auto_reclaim_stale_temp=False,
    )
    assert ok_default is False
    assert report_default["status"] == "block"
    assert report_default["temp_check_skipped"] is False

    # --no-worktree-pool skips temp drive and passes on healthy repo drive.
    ok_no_pool, report_no_pool = enforce_disk_floor_gate(
        repo_root=repo_dir,
        temp_dir=temp_dir,
        floor_gb=15.0,
        disk_usage_fn=fake_usage,
        auto_reclaim_stale_temp=False,
        no_worktree_pool=True,
    )
    assert ok_no_pool is True
    assert report_no_pool["status"] == "ok"
    assert report_no_pool["no_worktree_pool"] is True
    assert report_no_pool["temp_check_skipped"] is True

    # Env var equivalent also passes.
    monkeypatch.setenv("FRACTALPUS_NO_WORKTREE_POOL", "1")
    ok_env, report_env = enforce_disk_floor_gate(
        repo_root=repo_dir,
        temp_dir=temp_dir,
        floor_gb=15.0,
        disk_usage_fn=fake_usage,
        auto_reclaim_stale_temp=False,
    )
    assert ok_env is True
    assert report_env["temp_check_skipped"] is True

    # When the repo drive itself is below floor, --no-worktree-pool still blocks.
    def fake_low_repo_usage(_path: str | pathlib.Path) -> _Usage:
        return _Usage(100 * _GIB, 97 * _GIB, 3 * _GIB)

    ok_low_repo, report_low_repo = enforce_disk_floor_gate(
        repo_root=repo_dir,
        temp_dir=temp_dir,
        floor_gb=15.0,
        disk_usage_fn=fake_low_repo_usage,
        auto_reclaim_stale_temp=False,
        no_worktree_pool=True,
    )
    assert ok_low_repo is False
    assert report_low_repo["status"] == "block"
    assert os.environ.get("FRACTALPUS_NO_WORKTREE_POOL") == "1"
