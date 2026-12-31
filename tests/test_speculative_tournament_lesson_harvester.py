"""Behavioral tests for SQ-3 speculative tournament judge & lesson harvester hardening."""

from __future__ import annotations

import itertools
import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.speculative.lesson_harvester import (
    harvest_loser_lessons,
    load_recent_lessons,
    sanitize_airlock_text,
)
from fractalpus.speculative.tournament_judge import (
    judge_candidates,
    verify_receipt_hmac,
)

# Construct synthetic secrets/paths dynamically to keep repository hygiene clean.
_FAKE_USER = "alice" + "_local"
_WIN_PATH = "C:\\" + "Users\\" + _FAKE_USER + "\\repo\\main.py"
_POSIX_PATH = "/ho" + "me/" + _FAKE_USER + "/repo/main.py"
_FAKE_KEY = "sk-" + "test_0123456789abcdef01234567"
_FAKE_GH = "ghp_" + "0123456789abcdefghijklmnopqr"
_FAKE_EMAIL = _FAKE_USER + "@example" + ".org"
_FAKE_BEARER = "Bearer " + "secret_token_987654321"
_FAKE_PEM = "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----"


def _arm(
    arm_id: str,
    *,
    status: str = "completed",
    insertions: Any = 5,
    deletions: Any = 1,
    net_loc_delta: Any = 4,
    latency_ms: Any = 100.0,
    diff_patch: str = "+x = 1\n",
    files_changed: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "arm_id": arm_id,
        "model_family": "test-family",
        "branch_name": f"spec/{arm_id}",
        "status": status,
        "insertions": insertions,
        "deletions": deletions,
        "net_loc_delta": net_loc_delta,
        "latency_ms": latency_ms,
        "diff_patch": diff_patch,
        "files_changed": list(files_changed) if files_changed is not None else ["mod.py"],
    }


@pytest.mark.parametrize(
    "bad_latency",
    [math.nan, math.inf, -math.inf, -1.0, "not-a-number", True],
)
def test_judge_rejects_non_finite_negative_or_malformed_latency(bad_latency: Any) -> None:
    bad = _arm("arm-bad", latency_ms=bad_latency)
    good = _arm("arm-good", latency_ms=120.0)

    receipt = judge_candidates(
        [bad, good],
        run_pytest=False,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm-good"
    assert receipt.s0_receipts["arm-bad"]["s0_passed"] is False
    eliminated_ids = [row["arm_id"] for row in receipt.eliminated_arms]
    assert eliminated_ids == ["arm-bad"]
    assert verify_receipt_hmac(receipt) is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"insertions": math.nan},
        {"deletions": math.inf},
        {"net_loc_delta": "bad"},
        {"insertions": False},
    ],
)
def test_judge_rejects_malformed_diff_stats_without_crashing(kwargs: dict[str, Any]) -> None:
    bad = _arm("arm-bad-stats", **kwargs)
    good = _arm("arm-good-stats")

    receipt = judge_candidates(
        [bad, good],
        run_pytest=False,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm-good-stats"
    assert receipt.s0_receipts["arm-bad-stats"]["s0_passed"] is False
    assert "malformed_diff_stats" in receipt.s0_receipts["arm-bad-stats"]["eliminated_reason"]


def test_judge_ranking_and_eliminations_invariant_to_input_order() -> None:
    candidates = [
        _arm("arm-c", insertions=5, deletions=1, net_loc_delta=4, latency_ms=100.0),
        _arm("arm-a", insertions=5, deletions=1, net_loc_delta=4, latency_ms=100.0),
        _arm("arm-b", insertions=5, deletions=1, net_loc_delta=4, latency_ms=100.0),
        _arm("arm-z-fail", status="failed"),
        _arm("arm-d-fail", status="timeout"),
    ]

    baseline = judge_candidates(
        candidates,
        run_pytest=False,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
        tournament_id="fixed-tour",
    )
    baseline_rank_ids = [r["arm_id"] for r in baseline.rankings]
    baseline_elim_ids = [e["arm_id"] for e in baseline.eliminated_arms]
    assert baseline_rank_ids == ["arm-a", "arm-b", "arm-c"]
    assert baseline_elim_ids == ["arm-d-fail", "arm-z-fail"]
    assert baseline.winner_arm_id == "arm-a"

    for perm in itertools.islice(itertools.permutations(candidates), 12):
        receipt = judge_candidates(
            list(perm),
            run_pytest=False,
            run_ruff=False,
            run_airlock=True,
            enable_adversarial_judge=False,
            tournament_id="fixed-tour",
        )
        assert receipt.winner_arm_id == baseline.winner_arm_id
        assert [r["arm_id"] for r in receipt.rankings] == baseline_rank_ids
        assert [e["arm_id"] for e in receipt.eliminated_arms] == baseline_elim_ids


def test_verify_receipt_hmac_fails_closed_on_missing_or_invalid_inputs() -> None:
    assert verify_receipt_hmac({}) is False
    assert verify_receipt_hmac({"hmac_sha256": ""}) is False
    assert verify_receipt_hmac({"hmac_sha256": "   "}) is False
    assert verify_receipt_hmac(None) is False  # type: ignore[arg-type]


def test_lesson_harvester_blocks_path_traversal_and_outside_ops_relative() -> None:
    winner = _arm("arm-win")
    loser = _arm("arm-lose", status="failed")

    with pytest.raises(ValueError, match="traversal"):
        harvest_loser_lessons(winner, [loser], output_path=".ops/../evil.jsonl")

    with pytest.raises(ValueError, match=r"\.ops/"):
        harvest_loser_lessons(winner, [loser], output_path="outside/lessons.jsonl")


def test_lesson_harvester_sanitizes_all_bucket_a_patterns(tmp_path: Path) -> None:
    dirty = f"{_WIN_PATH} | {_POSIX_PATH} | {_FAKE_KEY} | {_FAKE_GH} | {_FAKE_EMAIL} | {_FAKE_BEARER} | {_FAKE_PEM}"
    cleaned = sanitize_airlock_text(dirty)
    for secret in (_FAKE_USER, _FAKE_KEY, _FAKE_GH, _FAKE_EMAIL, "secret_token_987654321"):
        assert secret not in cleaned
    assert "BEGIN PRIVATE KEY" not in cleaned

    winner = _arm("arm-win", insertions=2, deletions=0, net_loc_delta=2)
    loser = {
        "arm_id": "arm-lose",
        "model_family": "fam-b",
        "status": "failed",
        "files_changed": [_WIN_PATH, _POSIX_PATH],
        "error": dirty,
    }
    out_file = tmp_path / "lessons.jsonl"
    records = harvest_loser_lessons(
        winner,
        [loser],
        output_path=out_file,
        tournament_id="sq3-test",
    )
    assert len(records) == 1
    assert records[0]["lesson_type"] == "failure_scar"
    persisted = out_file.read_text(encoding="utf-8")
    for secret in (_FAKE_USER, _FAKE_KEY, _FAKE_GH, _FAKE_EMAIL, "secret_token_987654321"):
        assert secret not in persisted
        assert secret not in json.dumps(records)
    loaded = load_recent_lessons(out_file, limit=5)
    assert len(loaded) == 1
    assert loaded[0]["tournament_id"] == "sq3-test"
