"""Behavioral tests for multi-train merge throughput & zero-conflict telemetry (AJ-3 #7997)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from fractalpus.merge_train_cells.multi_train_telemetry import (
    TrainRunRecord,
    load_multi_train_telemetry,
    record_train_run_telemetry,
    summarize_train_records,
)
from fractalpus.merge_train_cells.train_runner import run_merge_train


def _make_receipt(
    *,
    status: str = "pass",
    branches: list[str] | None = None,
    clean_branches: list[str] | None = None,
    culprit_branches: list[str] | None = None,
    conflict_files: list[str] | None = None,
    failure_stage: str | None = None,
    bisect_steps: int = 0,
    base: str = "main",
) -> dict[str, Any]:
    br = branches if branches is not None else ["feat/a", "feat/b"]
    return {
        "status": status,
        "base": base,
        "branches": br,
        "clean_branches": clean_branches if clean_branches is not None else (list(br) if status == "pass" else []),
        "culprit_branches": culprit_branches if culprit_branches is not None else [],
        "conflict_files": conflict_files if conflict_files is not None else [],
        "failure_stage": failure_stage,
        "bisect_steps": bisect_steps,
        "timestamp_utc": "2027-01-01T00:00:00+00:00",
    }


def test_multi_train_throughput_arbitrary_ids() -> None:
    records = [
        TrainRunRecord(
            train_id="Alpha",
            run_id="r1",
            status="pass",
            pr_count=2,
            merged_pr_count=2,
            culprit_pr_count=0,
            conflict_count=0,
            conflict_free=True,
            queue_drain_latency_ms=30000.0,
        ),
        TrainRunRecord(
            train_id="Beta",
            run_id="r2",
            status="pass",
            pr_count=3,
            merged_pr_count=3,
            culprit_pr_count=0,
            conflict_count=0,
            conflict_free=True,
            queue_drain_latency_ms=60000.0,
        ),
        TrainRunRecord(
            train_id="Gamma",
            run_id="r3",
            status="fail",
            pr_count=2,
            merged_pr_count=1,
            culprit_pr_count=1,
            conflict_count=1,
            conflict_free=False,
            queue_drain_latency_ms=30000.0,
            failure_stage="merge",
        ),
        TrainRunRecord(
            train_id="Train-99",
            run_id="r4",
            status="pass",
            pr_count=4,
            merged_pr_count=4,
            culprit_pr_count=0,
            conflict_count=0,
            conflict_free=True,
            queue_drain_latency_ms=120000.0,
        ),
    ]
    summary = summarize_train_records(records)
    assert {"Alpha", "Beta", "Gamma", "Train-99"} <= summary.by_train.keys()
    assert summary.by_train["Alpha"]["throughput_prs_per_min"] == pytest.approx(4.0)
    assert summary.by_train["Beta"]["throughput_prs_per_min"] == pytest.approx(3.0)
    assert summary.by_train["Gamma"]["throughput_prs_per_min"] == pytest.approx(2.0)
    assert summary.by_train["Train-99"]["throughput_prs_per_min"] == pytest.approx(2.0)
    assert summary.total_runs == 4
    assert summary.total_prs == 11
    assert summary.total_merged_prs == 10
    assert summary.total_culprit_prs == 1
    assert summary.conflict_free_runs == 3
    assert summary.conflict_free_ratio == pytest.approx(0.75)
    assert summary.throughput_prs_per_min == pytest.approx(10.0 / 4.0)


def test_conflict_free_ratio_mixed_and_empty() -> None:
    empty = summarize_train_records([])
    assert empty.total_runs == 0
    assert empty.conflict_free_ratio == 0.0
    assert empty.avg_queue_drain_latency_ms == 0.0
    assert empty.p95_queue_drain_latency_ms == 0.0
    assert empty.throughput_prs_per_min == 0.0

    mixed = [
        _make_receipt(status="pass", branches=["a"]),
        _make_receipt(status="fail", branches=["b"], conflict_files=["f.py"], culprit_branches=["b"]),
        _make_receipt(status="fail", branches=["c"], conflict_files=[], culprit_branches=["c"]),
    ]
    summary = summarize_train_records(
        [
            {**r, "train_id": "Alpha", "conflict_count": len(r["conflict_files"])}
            for r in mixed
        ]
    )
    assert summary.total_runs == 3
    assert summary.conflict_free_runs == 1
    assert summary.conflict_free_ratio == pytest.approx(1.0 / 3.0)
    assert summary.by_train["Alpha"]["conflict_runs"] == 1
    assert summary.by_train["Alpha"]["failed_runs"] == 2


def test_latency_avg_p95_nearest_rank_and_zero_latency_safety() -> None:
    records = [
        {
            "train_id": "Alpha",
            "run_id": f"r{i}",
            "status": "pass",
            "pr_count": 1,
            "merged_pr_count": 1,
            "queue_drain_latency_ms": float(ms),
        }
        for i, ms in enumerate([10, 20, 30, 40, 50, 60, 70, 80, 90, 1000], start=1)
    ]
    summary = summarize_train_records(records)
    assert summary.avg_queue_drain_latency_ms == pytest.approx(145.0)
    assert summary.p95_queue_drain_latency_ms == pytest.approx(1000.0)

    zero = summarize_train_records(
        [{"train_id": "Beta", "run_id": "z", "status": "pass", "pr_count": 2, "merged_pr_count": 2, "queue_drain_latency_ms": 0.0}]
    )
    assert zero.throughput_prs_per_min == 0.0


def test_atomic_persistence_and_corrupt_file_resilience(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    assert load_multi_train_telemetry(ops_dir)["records"] == []

    r1 = record_train_run_telemetry(
        _make_receipt(status="pass", branches=["b1", "b2"]),
        ops_dir=ops_dir,
        train_id="Alpha",
        run_id="run-1",
        queue_drain_latency_ms=1500.0,
    )
    assert r1["recorded"] is True
    r2 = record_train_run_telemetry(
        _make_receipt(status="fail", branches=["b3"], conflict_files=["x.py"], culprit_branches=["b3"]),
        ops_dir=ops_dir,
        train_id="  ",
        run_id="run-2",
        queue_drain_latency_ms=500.0,
    )
    assert r2["recorded"] is True
    assert r2["train_id"] == "default"

    loaded = load_multi_train_telemetry(ops_dir)
    assert len(loaded["records"]) == 2
    assert loaded["summary"]["total_runs"] == 2
    assert loaded["summary"]["conflict_free_ratio"] == pytest.approx(0.5)
    assert loaded["honesty_level"] == "unit_verified"

    path = ops_dir / "merge_train" / "multi_train_telemetry.json"
    path.write_text("{corrupt json", encoding="utf-8")
    recovered = load_multi_train_telemetry(ops_dir)
    assert recovered["records"] == []
    assert recovered["summary"]["total_runs"] == 0


def test_run_merge_train_records_multi_train_telemetry(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    ops_dir = tmp_path / ".ops"

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test User")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git("add", "base.txt")
    git("commit", "-m", "initial")

    git("checkout", "-b", "feat/one")
    (repo / "one.txt").write_text("one\n", encoding="utf-8")
    git("add", "one.txt")
    git("commit", "-m", "feat one")
    git("checkout", "main")

    receipt = run_merge_train(
        branches=["feat/one"],
        base="main",
        test_cmd="",
        repo_root=repo,
        ops_dir=ops_dir,
        crosscheck=False,
        train_id="Beta",
    )
    assert receipt["status"] == "pass"
    telemetry = receipt["multi_train_telemetry"]
    assert telemetry["recorded"] is True
    assert telemetry["train_id"] == "Beta"
    assert telemetry["summary"]["honesty_level"] == "unit_verified"
    assert telemetry["summary"]["honesty_level"] != "live_verified"

    persisted_path = ops_dir / "merge_train" / "multi_train_telemetry.json"
    assert persisted_path.is_file()
    persisted = json.loads(persisted_path.read_text(encoding="utf-8"))
    assert persisted["honesty_level"] == "unit_verified"
    assert len(persisted["records"]) == 1
    assert persisted["records"][0]["train_id"] == "Beta"
    assert persisted["records"][0]["conflict_free"] is True
