"""Real behavioral tests for closed-loop routing and specialization outcomes."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fractalpus.bus.retire import _run_post_retire_hooks
from fractalpus.merge_train_cells.train_runner import run_merge_train
from fractalpus.specialization.bandit import ContextualSpecializationBandit


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_temp_git_repo(repo_dir: Path) -> str:
    """Create a real git repo with a base commit on main and one feature branch."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test Author")
    _git(repo_dir, "config", "user.email", "test@example.com")

    (repo_dir / "base.txt").write_text("base\n", encoding="utf-8")
    _git(repo_dir, "add", "base.txt")
    _git(repo_dir, "commit", "-m", "initial base commit")

    branch = "feat/closed-loop-test"
    _git(repo_dir, "checkout", "-b", branch)
    (repo_dir / "feature.txt").write_text("feature work\n", encoding="utf-8")
    _git(repo_dir, "add", "feature.txt")
    _git(repo_dir, "commit", "-m", "add feature file")
    _git(repo_dir, "checkout", "main")
    return branch


def _assert_all_three_closed_loop_artifacts(ops_dir: Path) -> None:
    ledger_path = ops_dir / "routing_ledger.jsonl"
    assert ledger_path.is_file(), f"Expected {ledger_path} to exist"
    bandit = ContextualSpecializationBandit()
    ingest_res = bandit.ingest_routing_ledger_jsonl(ledger_path)
    ingested = ingest_res.get("ingested", 0) if isinstance(ingest_res, dict) else int(ingest_res)
    assert ingested > 0, f"Expected ingested > 0, got {ingest_res}"
    assert bandit.routing_ledger_samples > 0

    econ_path = ops_dir / "routing_economy_state.json"
    assert econ_path.is_file(), f"Expected {econ_path} to exist"
    econ_data = json.loads(econ_path.read_text(encoding="utf-8"))
    arms = econ_data.get("bai_racer", {}).get("arms", {})
    assert isinstance(arms, dict) and arms, f"Expected arms in routing_economy_state.json, got {econ_data}"
    assert any(int(arm.get("n", 0)) > 0 for arm in arms.values() if isinstance(arm, dict))

    squads_path = ops_dir / "specialization" / "squads.jsonl"
    assert squads_path.is_file(), f"Expected {squads_path} to exist"
    lines = [ln for ln in squads_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert lines, "Expected at least one persisted squad in squads.jsonl"
    records = [json.loads(ln) for ln in lines]
    assert any(
        int(rec.get("evidence_count") or rec.get("n") or 0) > 0
        for rec in records
        if isinstance(rec, dict)
    ), f"Expected persisted squad with evidence_count/n > 0, got {records}"


def test_post_retire_hooks_records_closed_loop_outcomes(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    result = _run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="wave-retire-001",
        retired_cids=["cid-retire-001"],
        slot="builder-retire",
        dry_run=False,
        context={
            "role": "builder",
            "task_family": "code_change",
            "actual_usd": 0.05,
        },
    )
    assert isinstance(result, dict)
    assert "closed_loop_outcomes" in result
    _assert_all_three_closed_loop_artifacts(ops_dir)


def test_merge_train_records_closed_loop_outcomes(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    ops_dir = tmp_path / ".ops"
    branch = _init_temp_git_repo(repo_dir)

    receipt = run_merge_train(
        branches=[branch],
        base="main",
        test_cmd=f'"{sys.executable}" -c "print(\'ok\')"',
        repo_root=repo_dir,
        worktree_root=tmp_path / "worktrees",
        ops_dir=ops_dir,
        crosscheck=False,
    )
    assert receipt["status"] == "pass", f"Unexpected merge train receipt: {receipt}"
    assert "closed_loop_outcomes" in receipt
    _assert_all_three_closed_loop_artifacts(ops_dir)


def test_closed_loop_outcomes_fail_safe_on_unwritable_paths(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    # Turn all three target files into directories so writes fail cleanly.
    (ops_dir / "routing_ledger.jsonl").mkdir(parents=True, exist_ok=True)
    (ops_dir / "routing_economy_state.json").mkdir(parents=True, exist_ok=True)
    (ops_dir / "specialization" / "squads.jsonl").mkdir(parents=True, exist_ok=True)

    retire_res = _run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="wave-failsafe-001",
        retired_cids=["cid-failsafe-001"],
        slot="builder-failsafe",
        dry_run=False,
    )
    assert isinstance(retire_res, dict)
    assert "closed_loop_outcomes" in retire_res

    repo_dir = tmp_path / "repo"
    branch = _init_temp_git_repo(repo_dir)
    receipt = run_merge_train(
        branches=[branch],
        base="main",
        test_cmd=f'"{sys.executable}" -c "print(\'ok\')"',
        repo_root=repo_dir,
        worktree_root=tmp_path / "worktrees",
        ops_dir=ops_dir,
        crosscheck=False,
    )
    assert receipt["status"] == "pass"
    assert "closed_loop_outcomes" in receipt
