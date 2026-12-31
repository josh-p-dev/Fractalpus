"""Tests for Pure-Blood S0 git_lock_probe_s0 bridge and native/Python parity."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from fractalpus.scale_ops.native_git_lock_bridge import (
    _ENV_BIN_VAR,
    _ENV_DISABLE_VAR,
    collect_lock_candidates,
    probe_git_locks,
    resolve_git_lock_probe_s0_binary,
)


def _make_git_dir(tmp_path: Path) -> Path:
    git_dir = tmp_path / ".git"
    git_dir.mkdir(parents=True)
    return git_dir


def test_clean_repo_reports_zero_locks(tmp_path: Path, monkeypatch) -> None:
    _make_git_dir(tmp_path)
    monkeypatch.setenv(_ENV_DISABLE_VAR, "1")

    res = probe_git_locks(tmp_path, stale_after_seconds=120.0, now_epoch_seconds=1000.0)
    assert res["ok"] is True
    assert res["engine"] == "git_lock_probe_s0"
    assert res["used_native"] is False
    assert res["fallback_reason"] == "disabled_by_env"
    assert res["lock_count"] == 0
    assert res["stale_count"] == 0
    assert res["locks"] == []


def test_stale_and_fresh_locks_and_worktrees(tmp_path: Path, monkeypatch) -> None:
    git_dir = _make_git_dir(tmp_path)
    stale_lock = git_dir / "index.lock"
    stale_lock.write_text("", encoding="utf-8")
    os.utime(stale_lock, (800.0, 800.0))

    wt_dir = git_dir / "worktrees" / "lane-1"
    wt_dir.mkdir(parents=True)
    fresh_lock = wt_dir / "HEAD.lock"
    fresh_lock.write_text("", encoding="utf-8")
    os.utime(fresh_lock, (950.0, 950.0))

    monkeypatch.setenv(_ENV_DISABLE_VAR, "1")
    res = probe_git_locks(tmp_path, stale_after_seconds=120.0, now_epoch_seconds=1000.0)

    assert res["lock_count"] == 2
    assert res["stale_count"] == 1
    by_scope = {entry["scope"]: entry for entry in res["locks"]}
    assert by_scope["main"]["is_stale"] is True
    assert by_scope["main"]["reason"] == "stale_age_no_live_git"
    assert by_scope["main"]["age_seconds"] == 200.0
    assert by_scope["worktree:lane-1"]["is_stale"] is False
    assert by_scope["worktree:lane-1"]["reason"] == "fresh_lock"


def test_live_git_pids_fail_closed(tmp_path: Path, monkeypatch) -> None:
    git_dir = _make_git_dir(tmp_path)
    lock = git_dir / "index.lock"
    lock.write_text("", encoding="utf-8")
    os.utime(lock, (100.0, 100.0))

    monkeypatch.setenv(_ENV_DISABLE_VAR, "1")
    res = probe_git_locks(
        tmp_path,
        stale_after_seconds=60.0,
        now_epoch_seconds=1000.0,
        live_git_pids=[4242],
    )
    assert res["lock_count"] == 1
    assert res["stale_count"] == 0
    assert res["locks"][0]["is_stale"] is False
    assert res["locks"][0]["reason"] == "live_git_process"


def test_binary_resolution_explicit_and_env(tmp_path: Path, monkeypatch) -> None:
    fake_bin = tmp_path / "git_lock_probe_s0.exe"
    fake_bin.write_bytes(b"")

    assert resolve_git_lock_probe_s0_binary(binary_path=fake_bin) == fake_bin
    assert resolve_git_lock_probe_s0_binary(binary_path=tmp_path / "missing") is None

    monkeypatch.setenv(_ENV_BIN_VAR, str(fake_bin))
    assert resolve_git_lock_probe_s0_binary() == fake_bin


def test_native_bridge_subprocess_receipt_and_fallback(tmp_path: Path, monkeypatch) -> None:
    git_dir = _make_git_dir(tmp_path)
    lock = git_dir / "index.lock"
    lock.write_text("", encoding="utf-8")
    os.utime(lock, (500.0, 500.0))

    fake_bin = tmp_path / "git_lock_probe_s0.exe"
    fake_bin.write_bytes(b"")
    monkeypatch.delenv(_ENV_DISABLE_VAR, raising=False)

    native_payload = {
        "ok": True,
        "backend": "native_blood_s0",
        "engine": "git_lock_probe_s0",
        "git_dir": str(git_dir),
        "stale_after_seconds": 120.0,
        "lock_count": 1,
        "stale_count": 1,
        "live_git_pids": [],
        "locks": [
            {
                "path": str(lock),
                "lock_name": "index.lock",
                "scope": "main",
                "age_seconds": 500.0,
                "is_stale": True,
                "reason": "stale_age_no_live_git",
            }
        ],
        "used_native": True,
    }
    ok_proc = subprocess.CompletedProcess(
        args=[str(fake_bin)],
        returncode=0,
        stdout=json.dumps(native_payload),
        stderr="",
    )
    with patch("subprocess.run", return_value=ok_proc):
        res = probe_git_locks(
            tmp_path,
            stale_after_seconds=120.0,
            now_epoch_seconds=1000.0,
            binary_path=fake_bin,
        )
    assert res["ok"] is True
    assert res["used_native"] is True
    assert res["backend"] == "native_blood_s0"
    assert res["stale_count"] == 1

    # Invalid JSON falls back honestly to python_fallback.
    bad_proc = subprocess.CompletedProcess(
        args=[str(fake_bin)],
        returncode=0,
        stdout="{not json",
        stderr="",
    )
    with patch("subprocess.run", return_value=bad_proc):
        fb = probe_git_locks(
            tmp_path,
            stale_after_seconds=120.0,
            now_epoch_seconds=1000.0,
            binary_path=fake_bin,
        )
    assert fb["ok"] is True
    assert fb["used_native"] is False
    assert fb["fallback_reason"] == "invalid_json_output"
    assert fb["stale_count"] == 1


def test_collect_lock_candidates_handles_linked_gitdir(tmp_path: Path) -> None:
    real_git = tmp_path / "real_git"
    real_git.mkdir()
    (real_git / "config.lock").write_text("", encoding="utf-8")

    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {real_git}\n", encoding="utf-8")

    resolved, cands = collect_lock_candidates(wt)
    assert Path(resolved) == real_git.resolve()
    assert len(cands) == 1
    assert cands[0]["lock_name"] == "config.lock"
    assert cands[0]["scope"] == "main"


def test_heal_git_locks_wires_native_probe_bridge(tmp_path: Path) -> None:
    from fractalpus.scale_ops.git_lock_healer import heal_git_locks

    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    lock = git_dir / "index.lock"
    lock.write_text("", encoding="utf-8")
    os.utime(lock, (100.0, 100.0))

    report = heal_git_locks(
        tmp_path,
        stale_after_seconds=120.0,
        dry_run=False,
        live_git_pids_fn=list,
        now_fn=lambda: 1000.0,
    )
    assert report.removed_count == 1
    assert report.error_count == 0
    assert not lock.exists()
    assert "[probe=python_fallback]" in report.receipts[0].reason
