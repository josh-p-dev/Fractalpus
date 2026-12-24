"""Focused tests for fractalpus.worktree_ops summary formatting and CLI output."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus import worktree_ops

REPO_ROOT = Path(__file__).resolve().parent.parent


def _sample_result(*, dry_run: bool = True, ok: bool = True) -> dict:
    return {
        "ok": ok,
        "dry_run": dry_run,
        "removed": ["/wt/clean-1"],
        "skipped": [
            {"path": "/wt/stale-1", "reason": "unmerged commits relative to origin/main"},
            {"path": "/wt/dirty-1", "reason": "dirty worktree"},
        ],
        "pruned": False,
        "errors": [],
    }


def test_format_summary_dry_run_and_gc_text_contract() -> None:
    dry_run_line = worktree_ops._format_summary(_sample_result(dry_run=True))
    assert dry_run_line == "[DRY-RUN] clean=1 stale=1 dirty=1 reclaimable=1 errors=0"

    gc_line = worktree_ops._format_summary(_sample_result(dry_run=False))
    assert gc_line == "[GC] clean=1 stale=1 dirty=1 reclaimable=1 errors=0"


def test_build_summary_payload_fields() -> None:
    payload = worktree_ops._build_summary_payload(_sample_result(dry_run=True, ok=True))
    assert payload == {
        "mode": "DRY-RUN",
        "ok": True,
        "clean": 1,
        "stale": 1,
        "dirty": 1,
        "reclaimable": 1,
        "errors": 0,
    }


def test_main_dry_run_summary_json(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample = _sample_result(dry_run=True, ok=True)
    monkeypatch.setattr(worktree_ops, "gc_worktrees", lambda *args, **kwargs: sample)

    exit_code = worktree_ops.main(["--dry-run", "--summary", "--json"])
    assert exit_code == 0

    captured = capsys.readouterr()
    lines = captured.out.strip().splitlines()
    assert len(lines) == 1

    raw = lines[0]
    expected_payload = {
        "clean": 1,
        "dirty": 1,
        "errors": 0,
        "mode": "DRY-RUN",
        "ok": True,
        "reclaimable": 1,
        "stale": 1,
    }
    assert raw == json.dumps(expected_payload, sort_keys=True, separators=(",", ":"))
    assert json.loads(raw) == expected_payload


def test_main_dry_run_summary_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sample = _sample_result(dry_run=True, ok=True)
    monkeypatch.setattr(worktree_ops, "gc_worktrees", lambda *args, **kwargs: sample)

    exit_code = worktree_ops.main(["--dry-run", "--summary"])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert captured.out.strip() == "[DRY-RUN] clean=1 stale=1 dirty=1 reclaimable=1 errors=0"


def test_cli_help_isolated_python() -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "fractalpus/worktree_ops.py", "--help"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--summary" in proc.stdout
    assert "--json" in proc.stdout
    assert "--apply" in proc.stdout
    assert "--stale-hours" in proc.stdout
    assert "--max-remove" in proc.stdout
    assert "--cooldown-minutes" in proc.stdout
