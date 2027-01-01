"""Targeted regression tests for XV-1 (#7498): POST_COMMIT_DEOPT reconciliation."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fractalpus.smartscripts.runtime_cells.receipts import emit_deopt_bailout


def _make_runtime(tmp_path: Path) -> SimpleNamespace:
    store_dir = tmp_path / "smartscripts"
    store_dir.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        store=SimpleNamespace(store_dir=store_dir),
        abort_tracker=SimpleNamespace(record_abort=lambda _ts: None),
    )


def test_emit_deopt_bailout_reconciled_after_commit(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    payload = emit_deopt_bailout(
        runtime,
        skill_id="merge-closeout",
        version=1,
        failed_step_index=2,
        commit_point_index=1,
        failed_assertion="postcondition_failed: worktree cleanup warning",
        stdout_excerpt="",
        stderr_excerpt="already merged",
        health_transition="healthy->healthy",
        consecutive_failures=0,
        repo_root=tmp_path,
        post_commit_reconciled=True,
    )
    assert payload["deopt_code"] == "POST_COMMIT_DEOPT"
    assert payload["non_replay"] is True
    assert payload["post_commit_reconciled"] is True
    assert payload["reconcile_status"] == "reconciled_after_commit"
    assert payload["system2_fallback"] is False
    assert payload["fallback_triggered"] is False
    assert payload["commit_point_index"] == 1


def test_emit_deopt_bailout_preserves_failure_when_not_reconciled(tmp_path: Path) -> None:
    runtime = _make_runtime(tmp_path)
    payload = emit_deopt_bailout(
        runtime,
        skill_id="merge-closeout",
        version=1,
        failed_step_index=1,
        commit_point_index=1,
        failed_assertion="gh pr merge failed",
        stdout_excerpt="",
        stderr_excerpt="merge conflict",
        health_transition="healthy->degraded",
        consecutive_failures=1,
        repo_root=tmp_path,
    )
    assert payload["deopt_code"] == "DEOPT_BAILOUT"
    assert payload["non_replay"] is False
    assert payload["post_commit_reconciled"] is False
    assert payload["system2_fallback"] is True
    assert payload["fallback_triggered"] is True
