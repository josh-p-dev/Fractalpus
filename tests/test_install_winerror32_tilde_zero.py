"""Behavioral tests for TW-1 (#6196): permanent ``~*`` orphan elimination in WinError 32 fallbacks."""

from __future__ import annotations

import errno
import json
from pathlib import Path
from unittest import mock

from fractalpus.commands.cli_cells import _install_helpers
from fractalpus.upgrade_cells.dirty_install_healer import sweep_stale_tilde_temp_dirs


def _make_plugin_src(root: Path) -> Path:
    src = root / "src_plugin"
    src.mkdir(parents=True)
    (src / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.21"}),
        encoding="utf-8",
    )
    skill = src / "skills" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# demo\n", encoding="utf-8")
    return src


def _seed_tilde_orphans(dst: Path, count: int = 157) -> list[Path]:
    """Seed ``count`` stale ``~*`` directories across ``dst`` and ``dst/skills``."""
    skills = dst / "skills"
    skills.mkdir(parents=True, exist_ok=True)
    live_skill = skills / "live-skill"
    live_skill.mkdir(parents=True, exist_ok=True)
    (live_skill / "SKILL.md").write_text("# live\n", encoding="utf-8")

    seeded: list[Path] = []
    for i in range(count):
        parent = skills if i % 2 == 0 else dst
        orphan = parent / f"~tmp-orphan-{i:03d}"
        orphan.mkdir(parents=True, exist_ok=True)
        (orphan / "stale.txt").write_text(f"stale {i}\n", encoding="utf-8")
        seeded.append(orphan)
    return seeded


def _count_tilde_dirs(dst: Path) -> list[Path]:
    found: list[Path] = []
    for base in (dst, dst / "skills"):
        if base.is_dir():
            for entry in base.iterdir():
                if entry.name.startswith("~") and entry.is_dir():
                    found.append(entry)
    return found


def _make_winerror32() -> OSError:
    exc = OSError(errno.EACCES, "sharing violation")
    exc.winerror = 32  # type: ignore[attr-defined]
    return exc


def test_winerror32_branch1_not_dst_exists_sweeps_157_tilde_dirs(tmp_path: Path) -> None:
    src = _make_plugin_src(tmp_path)
    dst = tmp_path / "plugins" / "fractalpus"

    real_rename = _install_helpers._rename_with_win_retry

    def _fake_rename(src_p: Path, dst_p: Path, *, replace: bool = False) -> None:
        if Path(dst_p) == dst:
            _seed_tilde_orphans(dst, count=157)
            raise _make_winerror32()
        return real_rename(src_p, dst_p, replace=replace)

    with mock.patch.object(_install_helpers, "_rename_with_win_retry", side_effect=_fake_rename):
        ok, mode, msg = _install_helpers._install_plugin_target(src, dst, "copy", force=True)

    assert ok is True, msg
    assert mode == "copy"
    assert "in-place fallback" in msg
    assert _count_tilde_dirs(dst) == []
    assert (dst / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert (dst / "skills" / "live-skill" / "SKILL.md").is_file()


def test_winerror32_branch2_backup_rename_sweeps_157_tilde_dirs(tmp_path: Path) -> None:
    src = _make_plugin_src(tmp_path)
    dst = tmp_path / "plugins" / "fractalpus"
    dst.mkdir(parents=True)
    (dst / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.20"}),
        encoding="utf-8",
    )
    _seed_tilde_orphans(dst, count=157)

    real_rename = _install_helpers._rename_with_win_retry

    def _fake_rename(src_p: Path, dst_p: Path, *, replace: bool = False) -> None:
        if Path(src_p) == dst:
            raise _make_winerror32()
        return real_rename(src_p, dst_p, replace=replace)

    with mock.patch.object(_install_helpers, "_rename_with_win_retry", side_effect=_fake_rename):
        ok, mode, msg = _install_helpers._install_plugin_target(src, dst, "copy", force=True)

    assert ok is True, msg
    assert mode == "copy"
    assert "in-place fallback" in msg
    assert _count_tilde_dirs(dst) == []
    assert (dst / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert (dst / "skills" / "live-skill" / "SKILL.md").is_file()


def test_winerror32_branch3_swap_rename_sweeps_157_tilde_dirs(tmp_path: Path) -> None:
    src = _make_plugin_src(tmp_path)
    dst = tmp_path / "plugins" / "fractalpus"
    dst.mkdir(parents=True)
    (dst / "plugin.json").write_text(
        json.dumps({"name": "fractalpus", "version": "5.21.20"}),
        encoding="utf-8",
    )
    _seed_tilde_orphans(dst, count=157)

    real_rename = _install_helpers._rename_with_win_retry
    calls = {"swap": 0}

    def _fake_rename(src_p: Path, dst_p: Path, *, replace: bool = False) -> None:
        if "staging-" in Path(src_p).name and Path(dst_p) == dst:
            calls["swap"] += 1
            raise _make_winerror32()
        return real_rename(src_p, dst_p, replace=replace)

    with mock.patch.object(_install_helpers, "_rename_with_win_retry", side_effect=_fake_rename):
        ok, mode, msg = _install_helpers._install_plugin_target(src, dst, "copy", force=True)

    assert calls["swap"] == 1
    assert ok is True, msg
    assert mode == "copy"
    assert "in-place fallback" in msg
    assert _count_tilde_dirs(dst) == []
    assert (dst / "skills" / "demo-skill" / "SKILL.md").is_file()
    assert (dst / "skills" / "live-skill" / "SKILL.md").is_file()


def test_sweep_best_effort_on_permission_error_preserves_live_skills(tmp_path: Path) -> None:
    dst = tmp_path / "plugins" / "fractalpus"
    dst.mkdir(parents=True)
    _seed_tilde_orphans(dst, count=3)

    def _flaky_remove(path: Path) -> None:
        if path.name.endswith("001"):
            raise PermissionError("file held open by another process")
        import shutil

        shutil.rmtree(path)

    res = sweep_stale_tilde_temp_dirs(
        dst,
        max_retries=2,
        retry_delay_s=0.0,
        remove_fn=_flaky_remove,
    )
    assert res["ok"] is False
    assert res["failed_count"] == 1
    assert res["removed_count"] == 2
    assert (dst / "skills" / "live-skill" / "SKILL.md").is_file()
