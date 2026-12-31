"""Behavioral tests for Windows NTFS ReparsePoint-safe worktrees and shift-card binding."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from fractalpus.bus.worktree_pool import (
    bind_shift_card_worktree,
    find_reparse_points,
    is_reparse_point,
    unlink_reparse_points,
)
from fractalpus.bus.worktrees import find_reparse_points as wt_find_reparse_points
from fractalpus.bus.worktrees import is_reparse_point as wt_is_reparse_point
from fractalpus.bus.worktrees import unlink_reparse_points as wt_unlink_reparse_points


def _create_junction(link_path: Path, target_path: Path) -> None:
    """Create a Windows NTFS directory junction (or symlink on POSIX)."""
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip(f"mklink /J unavailable: {proc.stderr or proc.stdout}")
    else:
        os.symlink(target_path, link_path, target_is_directory=True)


def test_reparsepoint_exports_reexported_from_worktrees() -> None:
    assert wt_is_reparse_point is is_reparse_point
    assert wt_find_reparse_points is find_reparse_points
    assert wt_unlink_reparse_points is unlink_reparse_points


def test_detect_and_safely_unlink_junction_preserves_target(tmp_path: Path) -> None:
    target_dir = tmp_path / "shared_store"
    target_dir.mkdir()
    sentinel = target_dir / "precious.txt"
    sentinel.write_text("DO_NOT_DELETE", encoding="utf-8")

    worktree_dir = tmp_path / "wt"
    worktree_dir.mkdir()
    junction = worktree_dir / "smartscripts_link"
    _create_junction(junction, target_dir)

    assert is_reparse_point(junction) is True
    assert is_reparse_point(target_dir) is False

    found = find_reparse_points(worktree_dir)
    assert junction in found
    # Must NOT recurse into target directory
    assert not any(p.name == "precious.txt" for p in found)

    # dry_run must not remove the junction
    dry = unlink_reparse_points(worktree_dir, dry_run=True)
    assert str(junction) in dry
    assert os.path.lexists(junction)
    assert sentinel.read_text(encoding="utf-8") == "DO_NOT_DELETE"

    # Real unlink removes ONLY the junction, leaving target contents intact
    removed = unlink_reparse_points(worktree_dir, dry_run=False)
    assert str(junction) in removed
    assert not os.path.lexists(junction)
    assert target_dir.is_dir()
    assert sentinel.exists()
    assert sentinel.read_text(encoding="utf-8") == "DO_NOT_DELETE"


def test_bind_shift_card_worktree_persists_path_and_branch(tmp_path: Path) -> None:
    card_path = tmp_path / "shift_card.json"
    card_path.write_text(json.dumps({"role": "builder", "level": "L3"}), encoding="utf-8")

    wt_path = tmp_path / "wt-lane-c2"
    updated = bind_shift_card_worktree(
        card_path,
        worktree_path=wt_path,
        branch="feat/c2-reparsepoint-safe-worktrees",
        conversation_id="cid-1234",
    )
    assert updated["worktree_path"] == str(wt_path)
    assert updated["branch"] == "feat/c2-reparsepoint-safe-worktrees"
    assert updated["conversation_id"] == "cid-1234"
    assert updated["worktree_bound_utc"]

    persisted = json.loads(card_path.read_text(encoding="utf-8"))
    assert persisted["worktree_path"] == str(wt_path)
    assert persisted["branch"] == "feat/c2-reparsepoint-safe-worktrees"
    assert persisted["role"] == "builder"
