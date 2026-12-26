"""Exercise post-wave ledger accounting with real Git and on-disk receipts."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess

import pytest

from fractalpus.consolidation.sleep_engine import run_post_wave_consolidation


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True)
    subprocess.run(
        [
            "git", "-C", str(root), "-c", "user.email=test@example.com", "-c",
            "user.name=Tester", "commit", "--allow-empty", "-m", "initial",
        ],
        check=True,
    )
    return root


def test_missing_repository_never_creates_outputs_or_effective_events(repo: Path) -> None:
    # Missing path inside a valid parent must not be created by a stage write
    # and then silently accepted by Git's upward repository discovery.
    missing = repo / "missing"
    receipt = run_post_wave_consolidation(missing)
    assert receipt["status"] == "error"
    assert receipt["all_stages_ok"] is False
    assert "git rev-parse failed" in receipt["error"]
    assert all(stage["skipped"] for stage in receipt["stages"].values())
    assert not (missing / ".ops" / "capability_ledger.jsonl").exists()
    assert not missing.exists()


def test_empty_wave_records_invocations_without_savings(repo: Path) -> None:
    ops = repo / "runtime"
    receipt = run_post_wave_consolidation(repo, ops_dir=ops, blood_bin=repo / "absent")
    assert receipt["status"] == "ok"
    assert receipt["stages"]["trajectory_distillation"]["trajectories_scanned"] == 0
    assert receipt["stages"]["routing_calibration"]["samples_ingested"] == 0
    ledger = (ops / "capability_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in ledger]
    assert {row["state"] for row in rows} == {"invoked"}
    assert {row["capability_id"] for row in rows} == {"sleep_engine", *receipt["stages"]}
    assert all("saved_ms" not in row["detail"] for row in rows)
    history = ops / "consolidation" / "organ_effectiveness_history.jsonl"
    entries = [json.loads(line) for line in history.read_text(encoding="utf-8").splitlines()]
    assert len(entries) == len(rows)
    assert all(row["effective"] == 0 and not row["measured_benefit"] for row in entries)


@pytest.mark.parametrize("stage_failure", [True, False])
def test_only_successful_consolidation_credits_real_samples(repo: Path, stage_failure: bool) -> None:
    ops = repo / "runtime"
    ops.mkdir()
    samples = [
        {"gear": "eco", "passed": True, "provenance": provenance}
        for provenance in ("synthetic_test", "dry_run", "fixture", "live_execution")
    ]
    samples.append({"gear": "eco", "passed": True, "fixture": True})
    (ops / "routing_ledger.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in samples), encoding="utf-8"
    )
    # Missing release metrics should fail the firewall after calibration completed.
    receipt = run_post_wave_consolidation(
        repo,
        ops_dir=ops,
        blood_bin=repo / "absent",
        candidates=[{"release_metrics": {}}] if stage_failure else [],
    )
    assert receipt["stages"]["routing_calibration"]["samples_ingested"] == 1
    ledger = (ops / "capability_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    rows = [json.loads(line) for line in ledger]
    effective = [row for row in rows if row["state"] == "effective"]
    if stage_failure:
        assert receipt["status"] == "partial_error"
        assert receipt["all_stages_ok"] is False
        assert receipt["stages"]["evolution_firewall"]["status"] == "error"
        assert effective == []
    else:
        assert receipt["status"] == "ok"
        assert {row["capability_id"] for row in effective} == {"routing_calibration", "sleep_engine"}
        for row in effective:
            assert row["detail"]["measured_benefit"] == {"samples_ingested": 1}
            assert "saved_ms" not in row["detail"]
