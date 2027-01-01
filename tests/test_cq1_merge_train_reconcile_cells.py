"""Behavioral tests for CQ1 merge-train reconcile loop state machine & crash-resume."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells.reconcile_loop import (
    ALLOWED_TRANSITIONS,
    ReconcileCheckpoint,
    ReconcileCheckpointStore,
    ReconcileResult,
    ReconcileState,
    ReconcileStepHooks,
    reconcile_pr,
)


def _read_json(path: Path) -> dict[str, Any]:
    assert path.exists(), f"checkpoint file missing: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _history_states(cp: ReconcileCheckpoint) -> list[str]:
    states: list[str] = []
    for entry in cp.history:
        for key in ("state", "to", "target_state", "next_state"):
            if key in entry and isinstance(entry[key], str):
                states.append(entry[key])
                break
    return states


def test_happy_path_full_state_progression_persisted_atomically(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    store = ReconcileCheckpointStore(state_path)
    calls: list[str] = []

    hooks = ReconcileStepHooks(
        is_already_merged=lambda pr, sha: None,
        rebase_fn=lambda cp: (calls.append("rebase") or True, "rebased"),
        ci_check_fn=lambda cp: (calls.append("ci") or True, "green"),
        merge_fn=lambda cp: (calls.append("merge") or True, "deadbeef1234", "merged"),
        cleanup_worktrees_fn=lambda cp: (calls.append("cleanup") or list(cp.worktrees)),
    )

    result = reconcile_pr(
        store,
        pr_number=42,
        head_ref="feat/example",
        head_sha="abc1234",
        hooks=hooks,
        worktrees=["wt-42"],
    )

    assert isinstance(result, ReconcileResult)
    assert result.pr_number == 42
    assert result.final_state == ReconcileState.MERGED.value
    assert result.merged is True
    assert result.duplicate_skipped is False
    assert result.merge_sha == "deadbeef1234"
    assert result.worktrees_removed == ["wt-42"]
    assert result.error == ""
    assert calls == ["rebase", "ci", "merge", "cleanup"]

    # Checkpoint persisted as valid JSON with full ordered state history.
    raw = _read_json(state_path)
    assert raw
    fresh_store = ReconcileCheckpointStore(state_path)
    cp = fresh_store.get(42)
    assert cp is not None
    assert cp.state == ReconcileState.MERGED.value
    assert cp.merge_sha == "deadbeef1234"
    assert cp.worktrees_cleaned is True

    hist = _history_states(cp)
    for expected in ("REBASING", "CI_WAIT", "MERGING", "MERGED"):
        assert expected in hist, f"{expected} missing from history: {hist}"
    ordered_idx = [hist.index(s) for s in ("REBASING", "CI_WAIT", "MERGING", "MERGED")]
    assert ordered_idx == sorted(ordered_idx), f"history out of order: {hist}"


def test_invalid_state_transition_raises_value_error(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    store = ReconcileCheckpointStore(state_path)

    assert ReconcileState.QUEUED not in ALLOWED_TRANSITIONS[ReconcileState.MERGED]
    assert ALLOWED_TRANSITIONS[ReconcileState.MERGED] == frozenset()

    store.ensure(7, "feat/invalid", "sha7")
    store.transition(7, ReconcileState.MERGING)
    store.transition(7, ReconcileState.MERGED, merge_sha="cafebabe")

    with pytest.raises(ValueError):
        store.transition(7, ReconcileState.QUEUED)

    # State remains MERGED after rejected transition.
    reloaded = ReconcileCheckpointStore(state_path).get(7)
    assert reloaded is not None
    assert reloaded.state == ReconcileState.MERGED.value


def test_checkpoint_store_roundtrip_and_lists(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    store = ReconcileCheckpointStore(state_path)

    store.ensure(10, "feat/pending", "sha10", worktrees=["wt-10"])
    store.ensure(11, "feat/done", "sha11", worktrees=["wt-11"])
    store.transition(11, ReconcileState.MERGING)
    store.transition(11, ReconcileState.MERGED, merge_sha="m11", worktrees_cleaned=True)

    fresh = ReconcileCheckpointStore(state_path)
    pending = fresh.list_pending()
    merged = fresh.list_merged()
    assert [c.pr_number for c in pending] == [10]
    assert [c.pr_number for c in merged] == [11]

    cp11 = fresh.get(11)
    assert cp11 is not None
    assert ReconcileCheckpoint.from_dict(cp11.to_dict()).to_dict() == cp11.to_dict()


def test_crash_resume_from_queued_boundary(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    store1 = ReconcileCheckpointStore(state_path)
    store1.ensure(101, "feat/q", "sha101", worktrees=["wt-101"])

    def crashing_rebase(_cp: ReconcileCheckpoint) -> tuple[bool, str]:
        raise RuntimeError("boom during rebase")

    with pytest.raises(RuntimeError, match="boom during rebase"):
        reconcile_pr(
            store1,
            pr_number=101,
            head_ref="feat/q",
            head_sha="sha101",
            hooks=ReconcileStepHooks(rebase_fn=crashing_rebase),
            worktrees=["wt-101"],
        )

    # Restart with a brand-new store instance.
    store2 = ReconcileCheckpointStore(state_path)
    merge_calls = 0

    def merge_fn(_cp: ReconcileCheckpoint) -> tuple[bool, str, str]:
        nonlocal merge_calls
        merge_calls += 1
        return True, "sha-q-merged", "ok"

    res = reconcile_pr(
        store2,
        pr_number=101,
        head_ref="feat/q",
        head_sha="sha101",
        hooks=ReconcileStepHooks(
            is_already_merged=lambda pr, sha: None,
            rebase_fn=lambda cp: (True, "ok"),
            ci_check_fn=lambda cp: (True, "ok"),
            merge_fn=merge_fn,
            cleanup_worktrees_fn=lambda cp: list(cp.worktrees),
        ),
        worktrees=["wt-101"],
    )

    assert res.final_state == ReconcileState.MERGED.value
    assert res.merged is True
    assert merge_calls == 1
    assert res.worktrees_removed == ["wt-101"]


def test_crash_resume_from_rebasing_boundary(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    store1 = ReconcileCheckpointStore(state_path)
    store1.ensure(102, "feat/r", "sha102", worktrees=["wt-102"])
    store1.transition(102, ReconcileState.REBASING)

    store2 = ReconcileCheckpointStore(state_path)
    ci_called = False
    merge_calls = 0

    def ci_fn(_cp: ReconcileCheckpoint) -> tuple[bool, str]:
        nonlocal ci_called
        ci_called = True
        return True, "ok"

    def merge_fn(_cp: ReconcileCheckpoint) -> tuple[bool, str, str]:
        nonlocal merge_calls
        merge_calls += 1
        return True, "sha-r-merged", "ok"

    res = reconcile_pr(
        store2,
        pr_number=102,
        head_ref="feat/r",
        head_sha="sha102",
        hooks=ReconcileStepHooks(
            is_already_merged=lambda pr, sha: None,
            ci_check_fn=ci_fn,
            merge_fn=merge_fn,
            cleanup_worktrees_fn=lambda cp: list(cp.worktrees),
        ),
        worktrees=["wt-102"],
    )

    assert ci_called is True
    assert merge_calls == 1
    assert res.final_state == ReconcileState.MERGED.value
    assert res.merged is True


def test_crash_resume_from_ci_wait_boundary(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    store1 = ReconcileCheckpointStore(state_path)
    store1.ensure(103, "feat/c", "sha103", worktrees=["wt-103"])
    store1.transition(103, ReconcileState.REBASING)
    store1.transition(103, ReconcileState.CI_WAIT)

    store2 = ReconcileCheckpointStore(state_path)
    merge_calls = 0

    def merge_fn(_cp: ReconcileCheckpoint) -> tuple[bool, str, str]:
        nonlocal merge_calls
        merge_calls += 1
        return True, "sha-c-merged", "ok"

    res = reconcile_pr(
        store2,
        pr_number=103,
        head_ref="feat/c",
        head_sha="sha103",
        hooks=ReconcileStepHooks(
            is_already_merged=lambda pr, sha: None,
            merge_fn=merge_fn,
            cleanup_worktrees_fn=lambda cp: list(cp.worktrees),
        ),
        worktrees=["wt-103"],
    )

    assert merge_calls == 1
    assert res.final_state == ReconcileState.MERGED.value
    assert res.merged is True
    assert res.worktrees_removed == ["wt-103"]


def test_crash_resume_from_merging_when_remote_already_merged_skips_duplicate(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "reconcile.json"
    worktrees_remaining = {"wt-104"}

    store1 = ReconcileCheckpointStore(state_path)
    store1.ensure(104, "feat/m", "sha104", worktrees=["wt-104"])
    store1.transition(104, ReconcileState.REBASING)
    store1.transition(104, ReconcileState.CI_WAIT)
    store1.transition(104, ReconcileState.MERGING)

    store2 = ReconcileCheckpointStore(state_path)
    duplicate_merges = 0

    def should_not_merge(_cp: ReconcileCheckpoint) -> tuple[bool, str, str]:
        nonlocal duplicate_merges
        duplicate_merges += 1
        return True, "wrong-sha", "should not run"

    def cleanup_fn(cp: ReconcileCheckpoint) -> list[str]:
        removed = list(cp.worktrees)
        for wt in removed:
            worktrees_remaining.discard(wt)
        return removed

    res = reconcile_pr(
        store2,
        pr_number=104,
        head_ref="feat/m",
        head_sha="sha104",
        hooks=ReconcileStepHooks(
            is_already_merged=lambda pr, sha: "remote-merged-sha-104",
            merge_fn=should_not_merge,
            cleanup_worktrees_fn=cleanup_fn,
        ),
        worktrees=["wt-104"],
    )

    assert duplicate_merges == 0
    assert res.duplicate_skipped is True
    assert res.merged is False
    assert res.final_state == ReconcileState.MERGED.value
    assert res.merge_sha == "remote-merged-sha-104"
    assert len(worktrees_remaining) == 0


def test_crash_resume_from_merged_with_uncleaned_worktrees(tmp_path: Path) -> None:
    state_path = tmp_path / "reconcile.json"
    worktrees_remaining = {"wt-105"}

    store1 = ReconcileCheckpointStore(state_path)
    store1.ensure(105, "feat/done", "sha105", worktrees=["wt-105"])
    store1.transition(105, ReconcileState.MERGING)
    store1.transition(
        105,
        ReconcileState.MERGED,
        merge_sha="already-merged-105",
        worktrees_cleaned=False,
    )

    store2 = ReconcileCheckpointStore(state_path)
    merge_calls = 0

    def should_not_merge(_cp: ReconcileCheckpoint) -> tuple[bool, str, str]:
        nonlocal merge_calls
        merge_calls += 1
        return True, "nope", "nope"

    def cleanup_fn(cp: ReconcileCheckpoint) -> list[str]:
        removed = list(cp.worktrees)
        for wt in removed:
            worktrees_remaining.discard(wt)
        return removed

    res = reconcile_pr(
        store2,
        pr_number=105,
        head_ref="feat/done",
        head_sha="sha105",
        hooks=ReconcileStepHooks(
            merge_fn=should_not_merge,
            cleanup_worktrees_fn=cleanup_fn,
        ),
        worktrees=["wt-105"],
    )

    assert merge_calls == 0
    assert res.duplicate_skipped is True
    assert res.final_state == ReconcileState.MERGED.value
    assert len(worktrees_remaining) == 0

    reloaded = ReconcileCheckpointStore(state_path).get(105)
    assert reloaded is not None
    assert reloaded.worktrees_cleaned is True


def test_merge_train_v2_delegates_to_reconcile_loop() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    v2_path = repo_root / "src" / "fractalpus" / "autopilot" / "merge_train_v2.py"
    if not v2_path.exists():
        v2_path = repo_root / "fractalpus" / "autopilot" / "merge_train_v2.py"
    assert v2_path.exists(), f"merge_train_v2.py not found near {repo_root}"

    source = v2_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(v2_path))

    imported_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "reconcile_loop" in node.module:
            imported_names.update(alias.name for alias in node.names)

    assert "reconcile_pr" in imported_names
    assert "ReconcileCheckpointStore" in imported_names
    assert "self.reconcile_store" in source
    assert "reconcile_pr(" in source


def test_autopilot_live_entrypoint_reconcile_store_behavior(tmp_path: Path) -> None:
    """Invoke live ``fractalpus.autopilot`` entrypoint and assert reconcile behavior."""
    import subprocess

    from fractalpus.autopilot import MergeTrainDaemonV2

    state_path = tmp_path / "ops" / "merge_train_reconcile.json"

    def _fake_runner(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="[]", stderr="")

    daemon = MergeTrainDaemonV2(
        repo_dir=tmp_path,
        reconcile_state_path=state_path,
        dry_run=True,
        force_merge_train=True,
        runner=_fake_runner,
    )
    assert isinstance(daemon.reconcile_store, ReconcileCheckpointStore)
    assert daemon.reconcile_store.state_path == state_path

    cycle = daemon.run_once()
    assert cycle.status == "completed"
    assert cycle.scanned_count == 0

    merge_calls: list[int] = []
    hooks = ReconcileStepHooks(
        is_already_merged=lambda _pr, _sha: None,
        merge_fn=lambda cp: (merge_calls.append(cp.pr_number) or True, "sha-live-1", "ok"),
    )
    first = reconcile_pr(daemon.reconcile_store, 501, "feat/live-501", "deadbeef", hooks)
    assert first.final_state == ReconcileState.MERGED.value
    assert first.merged is True
    assert merge_calls == [501]

    second = reconcile_pr(daemon.reconcile_store, 501, "feat/live-501", "deadbeef", hooks)
    assert second.final_state == ReconcileState.MERGED.value
    assert second.duplicate_skipped is True
    assert second.merged is False
    assert merge_calls == [501]
    assert state_path.is_file()
