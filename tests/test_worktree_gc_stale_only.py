"""Unit tests for the --stale-only CLI flag in scripts/worktree_gc.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest import mock

_HELPER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

worktree_gc = _HELPER_MOD.load_sibling_module("worktree_gc")


SAMPLE_RESULT = {
    "ok": True,
    "dry_run": True,
    "removed": ["D:/wt-clean-merged"],
    "skipped": [
        {"path": "D:/wt-dirty", "reason": "dirty worktree"},
        {"path": "D:/wt-locked", "reason": "locked: active agent"},
        {"path": "D:/wt-unmerged", "reason": "unmerged commits relative to origin/main"},
    ],
    "pruned": False,
    "errors": [],
}


def test_stale_only_text_output_omits_dirty(capsys) -> None:
    with mock.patch.object(worktree_gc, "gc_worktrees", return_value=SAMPLE_RESULT):
        rc = worktree_gc.main(["--dry-run", "--stale-only"])

    assert rc == 0
    out = capsys.readouterr().out
    assert "[DRY-RUN] removable=1 stale=2" in out
    assert "D:/wt-clean-merged" in out
    assert "D:/wt-locked" in out
    assert "D:/wt-unmerged" in out
    assert "D:/wt-dirty" not in out


def test_stale_only_json_output_filters_dirty(capsys) -> None:
    with mock.patch.object(worktree_gc, "gc_worktrees", return_value=SAMPLE_RESULT):
        rc = worktree_gc.main(["--dry-run", "--stale-only", "--json"])

    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["removed"] == ["D:/wt-clean-merged"]
    skipped_paths = [entry["path"] for entry in data["skipped"]]
    assert skipped_paths == ["D:/wt-locked", "D:/wt-unmerged"]
    assert "D:/wt-dirty" not in skipped_paths


def test_stale_only_summary_output_zeroes_dirty(capsys) -> None:
    with mock.patch.object(worktree_gc, "gc_worktrees", return_value=SAMPLE_RESULT):
        rc = worktree_gc.main(["--dry-run", "--stale-only", "--summary"])

    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out == "[DRY-RUN] clean=1 stale=2 dirty=0 reclaimable=1 errors=0"


def test_default_text_output_backward_compatible(capsys) -> None:
    with mock.patch.object(worktree_gc, "gc_worktrees", return_value=SAMPLE_RESULT):
        rc = worktree_gc.main(["--dry-run"])

    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out == "[DRY-RUN] ok=True removed=1 skipped=3 pruned=False errors=0"


def test_default_json_output_backward_compatible(capsys) -> None:
    with mock.patch.object(worktree_gc, "gc_worktrees", return_value=SAMPLE_RESULT):
        rc = worktree_gc.main(["--dry-run", "--json"])

    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data == SAMPLE_RESULT
