"""Behavioral and adversarial falsification tests for FQ-2 (#9003)."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.hud.bandit_efficiency_leaderboard import (
    SCHEMA_VERSION,
    load_routing_outcomes_jsonl,
    synthesize_bandit_efficiency_leaderboard,
    synthesize_bandit_leaderboard_from_jsonl,
)
from fractalpus.hud.scale_readiness_scorecard import (
    REQUIRED_PILLARS,
    build_scale_readiness_scorecard,
)

UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
ETA_RE = re.compile(r"\bETA\b", re.IGNORECASE)
NOW = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def _fresh_pillars() -> dict[str, dict[str, str]]:
    ts = NOW.isoformat().replace("+00:00", "Z")
    return {
        pillar: {
            "status": "pass",
            "verified_at": ts,
            "detail": f"{pillar} passed cleanly.",
        }
        for pillar in REQUIRED_PILLARS
    }


def test_ranks_highest_efficiency_arm_first_with_exact_regret() -> None:
    outcomes = [
        # High-efficiency arm: mean_reward=0.9, mean_cost=0.01
        {"arm_id": "arm-alpha", "reward": 1.0, "cost_usd": 0.01, "latency_ms": 100.0},
        {"arm_id": "arm-alpha", "reward": 0.8, "cost_usd": 0.01, "latency_ms": 120.0},
        # High-invocation, low-reward arm: mean_reward=0.2, mean_cost=0.05
        {"arm_id": "arm-volume", "reward": 0.2, "cost_usd": 0.05, "latency_ms": 80.0},
        {"arm_id": "arm-volume", "reward": 0.2, "cost_usd": 0.05, "latency_ms": 90.0},
        {"arm_id": "arm-volume", "reward": 0.2, "cost_usd": 0.05, "latency_ms": 70.0},
        {"arm_id": "arm-volume", "reward": 0.2, "cost_usd": 0.05, "latency_ms": 110.0},
    ]

    board = synthesize_bandit_efficiency_leaderboard(outcomes, now=NOW)
    assert board.schema_version == SCHEMA_VERSION
    assert board.total_invocations == 6
    assert board.best_arm_id == "arm-alpha"
    assert board.best_mean_reward == pytest.approx(0.9)
    assert len(board.arms) == 2

    top, second = board.arms
    assert top.rank == 1
    assert top.arm_id == "arm-alpha"
    assert top.invocation_count == 2
    assert top.success_count == 2
    assert top.empirical_win_rate == pytest.approx(1.0)
    assert top.mean_reward == pytest.approx(0.9)
    assert top.total_reward == pytest.approx(1.8)
    assert top.total_cost_usd == pytest.approx(0.02)
    assert top.cost_per_success_usd == pytest.approx(0.01)
    assert top.mean_latency_ms == pytest.approx(110.0)
    assert top.median_latency_ms == pytest.approx(110.0)
    assert top.cumulative_regret == pytest.approx(0.0)

    assert second.rank == 2
    assert second.arm_id == "arm-volume"
    assert second.invocation_count == 4
    expected_regret = 0.9 * 4 - 0.8
    assert second.cumulative_regret == pytest.approx(expected_regret)
    assert board.total_cumulative_regret == pytest.approx(expected_regret)


def test_empty_input_is_honest() -> None:
    board = synthesize_bandit_efficiency_leaderboard([], now=NOW)
    assert board.total_invocations == 0
    assert board.best_arm_id is None
    assert board.best_mean_reward == 0.0
    assert board.total_cumulative_regret == 0.0
    assert board.total_cost_usd == 0.0
    assert board.arms == ()
    assert "No routing outcomes" in board.summary
    md = board.render_markdown()
    assert "No arms ranked yet." in md


def test_explicit_success_bool_and_zero_success_cost_per_success() -> None:
    outcomes = [
        {
            "arm_id": "arm-fail",
            "reward": 0.5,
            "cost_usd": 0.10,
            "latency_ms": 50.0,
            "success": False,
        }
    ]
    board = synthesize_bandit_efficiency_leaderboard(outcomes, now=NOW)
    arm = board.arms[0]
    assert arm.success_count == 0
    assert arm.empirical_win_rate == 0.0
    assert arm.cost_per_success_usd is None
    assert "n/a" in board.render_markdown()


def test_zero_uuid_and_zero_eta_scrubbing() -> None:
    raw_uuid = "123e4567-e89b-12d3-a456-426614174000"
    outcomes = [
        {
            "arm_id": f"arm-{raw_uuid}-ETA 5m",
            "reward": 1.0,
            "cost_usd": 0.01,
            "latency_ms": 25.0,
        }
    ]
    board = synthesize_bandit_efficiency_leaderboard(outcomes, now=NOW)
    rendered_md = board.render_markdown()
    serialized = json.dumps(board.to_dict())

    for text in (board.summary, rendered_md, serialized):
        assert UUID_RE.search(text) is None, f"UUID leaked in: {text}"
        assert ETA_RE.search(text) is None, f"ETA leaked in: {text}"


@pytest.mark.parametrize(
    "bad_row",
    [
        "not-a-mapping",
        {"arm_id": "", "reward": 1.0, "cost_usd": 0.01, "latency_ms": 10.0},
        {"arm_id": 123, "reward": 1.0, "cost_usd": 0.01, "latency_ms": 10.0},
        {"arm_id": "a", "reward": True, "cost_usd": 0.01, "latency_ms": 10.0},
        {"arm_id": "a", "reward": 1.0, "cost_usd": False, "latency_ms": 10.0},
        {"arm_id": "a", "reward": 1.0, "cost_usd": 0.01, "latency_ms": True},
        {"arm_id": "a", "reward": math.nan, "cost_usd": 0.01, "latency_ms": 10.0},
        {"arm_id": "a", "reward": math.inf, "cost_usd": 0.01, "latency_ms": 10.0},
        {"arm_id": "a", "reward": 1.0, "cost_usd": -0.01, "latency_ms": 10.0},
        {"arm_id": "a", "reward": 1.0, "cost_usd": 0.01, "latency_ms": -1.0},
        {"arm_id": "a", "reward": 1.0, "cost_usd": 0.01, "latency_ms": 10.0, "success": "yes"},
    ],
)
def test_malformed_inputs_fail_closed(bad_row: object) -> None:
    with pytest.raises(ValueError):
        synthesize_bandit_efficiency_leaderboard([bad_row], now=NOW)  # type: ignore[list-item]


def test_jsonl_ingestion(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    rows = [
        {"arm_id": "fast", "reward": 0.9, "cost_usd": 0.02, "latency_ms": 40.0},
        {"arm_id": "slow", "reward": 0.5, "cost_usd": 0.05, "latency_ms": 200.0},
    ]
    ledger.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n\n",
        encoding="utf-8",
    )

    loaded = load_routing_outcomes_jsonl(ledger)
    assert len(loaded) == 2

    board = synthesize_bandit_leaderboard_from_jsonl(ledger, now=NOW)
    assert board.best_arm_id == "fast"
    assert board.total_invocations == 2


def test_scorecard_integration_backwards_compatible() -> None:
    pillars = _fresh_pillars()

    plain_scorecard = build_scale_readiness_scorecard(pillars, now=NOW)
    assert plain_scorecard.ready is True
    assert plain_scorecard.bandit_leaderboard is None
    assert "bandit_leaderboard" not in plain_scorecard.to_dict()

    wired_scorecard = build_scale_readiness_scorecard(
        pillars,
        now=NOW,
        routing_outcomes=[
            {"arm_id": "winner", "reward": 1.0, "cost_usd": 0.01, "latency_ms": 30.0},
        ],
    )
    assert wired_scorecard.ready is True
    assert wired_scorecard.bandit_leaderboard is not None
    assert "Bandit Efficiency Leaderboard" in wired_scorecard.render_markdown()
    payload = wired_scorecard.to_dict()
    assert payload["bandit_leaderboard"]["best_arm_id"] == "winner"
