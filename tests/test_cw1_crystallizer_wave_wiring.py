"""Unit tests for the 4-Rung Crystallizer Wave Closeout Hook (CW-1 / #8431)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.crystallizer import (
    CrystallizationCandidate,
    WaveCloseoutReport,
    evaluate_wave_crystallization_candidates,
)


def _make_receipt(wave_id: str, steps: list[str], *, tokens_used: int = 2500, status: str = "completed") -> dict:
    return {
        "wave_id": wave_id,
        "workflow_name": "sync_and_verify",
        "status": status,
        "tier": "s2",
        "tokens_used": tokens_used,
        "steps": steps,
    }


def test_recurring_s2_workflow_emits_candidate_with_exact_count_and_savings(tmp_path: Path) -> None:
    steps = ["collect diff", "run targeted pytest", "open pr"]
    receipts = [_make_receipt(f"wave-{i}", steps, tokens_used=3000) for i in range(5)]

    report = evaluate_wave_crystallization_candidates(
        receipts,
        min_repetitions=3,
        ops_dir=tmp_path,
    )

    assert isinstance(report, WaveCloseoutReport)
    assert report.scanned_count == 5
    assert report.accepted_count == 5
    assert report.warning_count == 0
    assert len(report.candidates) == 1

    candidate = report.candidates[0]
    assert isinstance(candidate, CrystallizationCandidate)
    assert candidate.recurrence_count == 5
    assert candidate.estimated_token_savings == 4 * 3000
    assert candidate.workflow_name == "sync_and_verify"
    assert candidate.steps == tuple(steps)

    as_dict = candidate.to_dict()
    assert as_dict["recurrence_count"] == 5
    assert as_dict["estimated_token_savings"] == 12000
    assert as_dict["workflow_signature"] == candidate.workflow_signature

    assert report.queued_count == 1
    queue_file = tmp_path / "crystallizer_queue.json"
    assert queue_file.is_file()
    persisted = json.loads(queue_file.read_text(encoding="utf-8"))
    assert len(persisted["candidates"]) == 1
    assert persisted["candidates"][0]["recurrence_count"] == 5


def test_unique_one_off_trajectories_produce_zero_candidates(tmp_path: Path) -> None:
    receipts = [
        _make_receipt(f"wave-{i}", [f"unique step {i}", "finish"])
        for i in range(4)
    ]

    report = evaluate_wave_crystallization_candidates(
        receipts,
        min_repetitions=2,
        ops_dir=tmp_path,
    )

    assert report.scanned_count == 4
    assert report.accepted_count == 4
    assert report.warning_count == 0
    assert report.candidates == ()
    assert report.queued_count == 0
    assert not (tmp_path / "crystallizer_queue.json").exists()


def test_malformed_and_incomplete_receipts_skipped_with_warning_count() -> None:
    receipts = [
        None,
        "not-a-mapping",
        {"wave_id": "w-empty", "status": "completed", "steps": []},
        {"wave_id": "w-bad-step", "status": "completed", "steps": [{}]},
        {"wave_id": "w-failed", "status": "failed", "steps": ["a", "b"]},
        _make_receipt("w-ok-1", ["lint", "test"]),
        _make_receipt("w-ok-2", ["lint", "test"]),
    ]

    report = evaluate_wave_crystallization_candidates(
        receipts,
        min_repetitions=2,
        enqueue=False,
    )

    assert report.scanned_count == 7
    assert report.accepted_count == 2
    assert report.warning_count == 5
    assert len(report.warnings) == report.warning_count
    assert len(report.candidates) == 1
    assert report.candidates[0].recurrence_count == 2


def test_queue_persistence_is_atomic_and_idempotent(tmp_path: Path) -> None:
    queue_file = tmp_path / "custom_queue.json"
    receipts = [_make_receipt(f"w-{i}", ["build", "verify"]) for i in range(3)]

    first = evaluate_wave_crystallization_candidates(
        receipts,
        min_repetitions=3,
        queue_path=queue_file,
    )
    second = evaluate_wave_crystallization_candidates(
        receipts,
        min_repetitions=3,
        queue_path=queue_file,
    )

    assert first.queued_count == 1
    assert second.queued_count == 1
    assert queue_file.is_file()
    persisted = json.loads(queue_file.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == "crystallizer_queue.v1"
    assert len(persisted["candidates"]) == 1
    assert list(tmp_path.glob("*.tmp*")) == []


def test_invalid_min_repetitions_raises_value_error() -> None:
    with pytest.raises(ValueError, match="min_repetitions"):
        evaluate_wave_crystallization_candidates([], min_repetitions=1)
