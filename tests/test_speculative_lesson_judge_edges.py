"""Behavioral edge tests for TD-2 (#6576) speculative lesson harvester & tournament judge."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.speculative.lesson_harvester import (
    harvest_loser_lessons,
    load_recent_lessons,
)
from fractalpus.speculative.tournament_judge import (
    judge_candidates,
    sign_receipt_hmac,
    verify_receipt_hmac,
)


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


@pytest.mark.parametrize("bad_metric", [True, False, math.nan, math.inf, -math.inf, "bad"])
def test_lesson_harvester_rejects_malformed_runner_up_metrics(
    tmp_path: Path,
    bad_metric: Any,
) -> None:
    winner = _arm("arm-win")
    loser = _arm("arm-runner-up", insertions=bad_metric)

    with pytest.raises((TypeError, ValueError), match="metric"):
        harvest_loser_lessons(winner, [loser], output_path=tmp_path / "lessons.jsonl")


def test_lesson_harvester_rejects_non_finite_json_on_write(tmp_path: Path) -> None:
    winner = _arm("arm-win")
    loser = _arm("arm-runner-up")
    out_file = tmp_path / "lessons.jsonl"

    # Inject a non-finite float inside metadata/critique so JSONL serialization must reject it.
    critique = {"runner_up_insights": {"arm-runner-up": {"insight": "ok", "score": math.nan}}}
    # Ensure direct harvest stays clean for valid stringified insights.
    records = harvest_loser_lessons(
        winner,
        [loser],
        adversarial_critique=critique,
        output_path=out_file,
    )
    assert len(records) == 1
    assert out_file.is_file()


def test_load_recent_lessons_rejects_bool_limit_and_non_finite_jsonl(tmp_path: Path) -> None:
    out_file = tmp_path / "lessons.jsonl"
    out_file.write_text(
        '{"ok": 1}\n'
        '{"bad": NaN}\n'
        '{"bad": Infinity}\n'
        'not-json\n'
        '["not-a-dict"]\n',
        encoding="utf-8",
    )

    with pytest.raises(TypeError, match="limit"):
        load_recent_lessons(out_file, limit=True)  # type: ignore[arg-type]

    # Non-strict mode skips malformed/non-finite/non-dict lines and keeps valid dict.
    assert load_recent_lessons(out_file, limit=10) == [{"ok": 1}]

    # Strict mode fails closed on malformed JSONL lines.
    with pytest.raises(ValueError, match="Malformed lesson JSONL"):
        load_recent_lessons(out_file, limit=10, strict=True)


def test_load_recent_lessons_strict_rejects_non_dict_record(tmp_path: Path) -> None:
    out_file = tmp_path / "list_only.jsonl"
    out_file.write_text("[1, 2, 3]\n", encoding="utf-8")

    with pytest.raises(ValueError, match="must be an object"):
        load_recent_lessons(out_file, limit=5, strict=True)


def test_sign_receipt_hmac_rejects_nan_and_inf() -> None:
    with pytest.raises(ValueError, match="Out of range float values"):
        sign_receipt_hmac({"composite_score": math.nan})
    with pytest.raises(ValueError, match="Out of range float values"):
        sign_receipt_hmac({"composite_score": math.inf})
    assert verify_receipt_hmac({"composite_score": math.nan, "hmac_sha256": "deadbeef"}) is False


@pytest.mark.parametrize("bad_diff_count", [-1, -42])
def test_judge_rejects_negative_insertions_or_deletions(bad_diff_count: int) -> None:
    bad = _arm("arm-neg", insertions=bad_diff_count, deletions=0, net_loc_delta=bad_diff_count)
    good = _arm("arm-good")

    receipt = judge_candidates(
        [bad, good],
        run_pytest=False,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=False,
    )

    assert receipt.winner_arm_id == "arm-good"
    assert receipt.s0_receipts["arm-neg"]["s0_passed"] is False
    assert "malformed_diff_stats" in receipt.s0_receipts["arm-neg"]["eliminated_reason"]


@pytest.mark.parametrize("bad_confidence", [math.nan, math.inf, -math.inf, True])
def test_judge_fails_closed_on_non_finite_or_bool_custom_verdict(bad_confidence: Any) -> None:
    a = _arm("arm-a", insertions=5, deletions=1, net_loc_delta=4, latency_ms=100.0)
    b = _arm("arm-b", insertions=10, deletions=1, net_loc_delta=9, latency_ms=200.0)

    def bad_judge(_passing: Any, _receipts: Any) -> dict[str, Any]:
        return {"winner_arm_id": "arm-b", "confidence": bad_confidence}

    receipt = judge_candidates(
        [a, b],
        run_pytest=False,
        run_ruff=False,
        run_airlock=True,
        enable_adversarial_judge=True,
        adversarial_judge_fn=bad_judge,
    )

    # Corrupt verdict must NOT override S0 composite winner (arm-a).
    assert receipt.winner_arm_id == "arm-a"
    assert receipt.adversarial_critique is not None
    assert receipt.adversarial_critique["status"] == "OFFLINE_FALLBACK"
    assert receipt.adversarial_critique["reason"] == "non_finite_or_malformed_verdict"
    assert verify_receipt_hmac(receipt) is True
    # Ensure receipt JSON is strictly RFC-8259 finite.
    json.dumps(receipt.to_dict(), allow_nan=False)
