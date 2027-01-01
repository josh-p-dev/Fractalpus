"""Focused tests for DH-2 #8499: hollow PEP-420 namespace GC, .ops/ bloat GC, and worktree reaping."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from fractalpus.bus.reap_orphans import reap_closed_epic_worktrees
from fractalpus.disk_guard import reap_ops_bloat
from fractalpus.upgrade_cells.dirty_install_healer import (
    heal_hollow_namespaces,
    probe_hollow_namespaces,
)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
        shell=False,
    )


def test_hollow_namespace_detection_and_quarantine(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    hollow_pkg = sp / "fractalpus"
    stale_sub = hollow_pkg / "__pycache__"
    stale_sub.mkdir(parents=True)
    (stale_sub / "old.cpython-311.pyc").write_bytes(b"stale")

    # Confirm in a real isolated Python subprocess that PEP-420 namespace is hollow
    # and importing fractalpus.cli fails with ModuleNotFoundError.
    probe_code = (
        "import importlib.util, json, sys\n"
        f"sys.path.insert(0, {str(sp)!r})\n"
        "spec = importlib.util.find_spec('fractalpus')\n"
        "cli_err = None\n"
        "try:\n"
        "    import fractalpus.cli\n"
        "except ModuleNotFoundError as exc:\n"
        "    cli_err = str(exc)\n"
        "print(json.dumps({'origin': None if spec is None else spec.origin, 'cli_err': cli_err}))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-c", probe_code],
        capture_output=True,
        text=True,
        check=True,
        shell=False,
    )
    assert '"origin": null' in proc.stdout
    assert "No module named 'fractalpus.cli'" in proc.stdout

    # probe_hollow_namespaces detects the hollow namespace dir.
    probe = probe_hollow_namespaces(site_packages_dirs=[sp], path_env="")
    assert probe["ok"] is False
    assert any(
        entry.get("kind") == "site_packages_dir"
        and Path(entry["path"]) == hollow_pkg
        for entry in probe["hollow_detected"]
    )

    # heal_hollow_namespaces quarantines the hollow dir cleanly.
    quarantine_dir = tmp_path / "q"
    res = heal_hollow_namespaces(
        site_packages_dirs=[sp],
        path_env="",
        quarantine_dir=quarantine_dir,
        dry_run=False,
    )
    assert res["ok"] is True
    assert res["healed"] is True
    assert len(res["quarantined"]) == 1
    assert not hollow_pkg.exists()
    dest = Path(res["quarantined"][0]["destination"])
    assert dest.exists()
    assert dest.parent == quarantine_dir


def test_real_package_never_quarantined(tmp_path: Path) -> None:
    sp = tmp_path / "site-packages"
    real_pkg = sp / "fractalpus"
    real_pkg.mkdir(parents=True)
    (real_pkg / "__init__.py").write_text("", encoding="utf-8")
    (real_pkg / "cli.py").write_text("def main():\n    return 0\n", encoding="utf-8")

    quarantine_dir = tmp_path / "q"
    res = heal_hollow_namespaces(
        site_packages_dirs=[sp],
        path_env="",
        quarantine_dir=quarantine_dir,
        dry_run=False,
    )
    assert res["ok"] is True
    assert res["healed"] is False
    assert res["quarantined"] == []
    assert real_pkg.is_dir()
    assert any(
        Path(entry["path"]) == real_pkg and entry.get("reason") == "real_package"
        for entry in res["skipped_real"]
    )


def test_reap_ops_bloat_dry_run_and_apply(tmp_path: Path) -> None:
    ops_root = tmp_path / ".ops"
    now = 1_800_000_000.0
    session_start = now - 3600.0

    # .ops/.cache -> consolidated to .ops/cache
    dot_cache = ops_root / ".cache"
    dot_cache.mkdir(parents=True)
    (dot_cache / "foo.txt").write_text("cached", encoding="utf-8")

    # tool_spools with 210 files (distinct mtimes)
    spools_dir = ops_root / "tool_spools"
    spools_dir.mkdir(parents=True)
    for idx in range(210):
        f = spools_dir / f"spool_{idx:03d}.log"
        f.write_text(f"spool {idx}", encoding="utf-8")
        mtime = now - (210 - idx) * 10.0
        os.utime(f, (mtime, mtime))

    # active shift card (must be preserved)
    shifts_dir = ops_root / "shifts"
    shifts_dir.mkdir(parents=True)
    active_card = shifts_dir / "active_card.json"
    active_card.write_text('{"status": "active"}', encoding="utf-8")

    # shifts/archive with 205 archived cards
    archive_dir = shifts_dir / "archive"
    archive_dir.mkdir(parents=True)
    for idx in range(205):
        f = archive_dir / f"card_{idx:03d}.json"
        f.write_text(f'{{"id": {idx}}}', encoding="utf-8")
        mtime = now - (205 - idx) * 10.0
        os.utime(f, (mtime, mtime))

    # podcasts/old.mp3 older than default 168h TTL
    podcasts_dir = ops_root / "podcasts"
    podcasts_dir.mkdir(parents=True)
    old_podcast = podcasts_dir / "old.mp3"
    old_podcast.write_bytes(b"mp3data")
    old_pod_mtime = now - (200.0 * 3600.0)
    os.utime(old_podcast, (old_pod_mtime, old_pod_mtime))

    # Protected telemetry ledger & consent state
    degraded = ops_root / "degraded_organs.jsonl"
    degraded.write_text('{"organ": "test"}\n', encoding="utf-8")
    consent = ops_root / "consent_state.json"
    consent.write_text('{"consented": true}\n', encoding="utf-8")

    # Stale binaries: one older than session_start, one newer
    bin_dir = ops_root / "bin"
    bin_dir.mkdir(parents=True)
    stale_old = bin_dir / "tool.exe.stale.old"
    stale_old.write_bytes(b"old")
    os.utime(stale_old, (session_start - 120.0, session_start - 120.0))

    stale_new = bin_dir / "tool.exe.stale.new"
    stale_new.write_bytes(b"new")
    os.utime(stale_new, (session_start + 120.0, session_start + 120.0))

    # Dry-run deletes nothing.
    spools_before = {p.name for p in spools_dir.iterdir()}
    archive_before = {p.name for p in archive_dir.iterdir()}
    dry = reap_ops_bloat(
        ops_root,
        apply=False,
        active_session_start_epoch=session_start,
        now_epoch=now,
    )
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    assert (dot_cache / "foo.txt").is_file()
    assert {p.name for p in spools_dir.iterdir()} == spools_before
    assert {p.name for p in archive_dir.iterdir()} == archive_before
    assert old_podcast.is_file()
    assert stale_old.is_file()
    assert stale_new.is_file()

    # Apply performs bounded cleanup while preserving protected state.
    applied = reap_ops_bloat(
        ops_root,
        apply=True,
        active_session_start_epoch=session_start,
        now_epoch=now,
    )
    assert applied["ok"] is True
    assert applied["dry_run"] is False
    assert (ops_root / "cache" / "foo.txt").is_file()
    assert not dot_cache.exists()
    assert len(list(spools_dir.iterdir())) <= 200
    assert len(list(archive_dir.iterdir())) <= 200
    assert not old_podcast.exists()
    assert not stale_old.exists()
    assert stale_new.is_file()
    assert active_card.read_text(encoding="utf-8") == '{"status": "active"}'
    assert degraded.read_text(encoding="utf-8") == '{"organ": "test"}\n'
    assert consent.read_text(encoding="utf-8") == '{"consented": true}\n'


def test_reap_closed_epic_worktrees_reaps_merged_refuses_dirty(tmp_path: Path) -> None:
    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    wt_merged = tmp_path / "wt_merged"
    wt_dirty = tmp_path / "wt_dirty"

    _git(tmp_path, "init", "--bare", str(origin))
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.email", "tester@example.com")
    _git(repo, "config", "user.name", "Tester")
    _git(repo, "remote", "add", "origin", str(origin))

    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "push", "-u", "origin", "main")

    # Merged clean worktree for closed epic 8454
    _git(repo, "worktree", "add", "-b", "feat/epic-8454-done", str(wt_merged), "origin/main")

    # Dirty worktree for closed epic 8454 (uncommitted edit + untracked file)
    _git(repo, "worktree", "add", "-b", "feat/epic-8454-active", str(wt_dirty), "origin/main")
    (wt_dirty / "README.md").write_text("dirty edit\n", encoding="utf-8")
    (wt_dirty / "untracked.txt").write_text("keep me\n", encoding="utf-8")

    res = reap_closed_epic_worktrees(
        repo,
        base_ref="origin/main",
        closed_epics=[8454],
        dry_run=False,
    )
    assert res["ok"] is True

    assert not wt_merged.exists()
    wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
    assert str(wt_merged.resolve()).replace("\\", "/").lower() not in wt_list.replace("\\", "/").lower()

    assert wt_dirty.is_dir()
    assert (wt_dirty / "README.md").read_text(encoding="utf-8") == "dirty edit\n"
    assert (wt_dirty / "untracked.txt").read_text(encoding="utf-8") == "keep me\n"
