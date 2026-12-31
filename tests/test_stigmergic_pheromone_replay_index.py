"""Behavioral tests for stigmergic pheromone decay bounds and hippocampal replay index."""

from __future__ import annotations

import math
import pytest

from fractalpus.stigmergic_board.hippocampal_replay_index import (
    HippocampalReplayIndex,
    PrivacyAirlockError,
    ReplayEpisode,
    compute_priority,
    compute_surprise,
)
from fractalpus.stigmergic_board.pheromone import (
    Pheromone,
    _compute_decay_python,
    compute_decay_s0,
)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -0.1])
def test_decay_rejects_invalid_strength(bad_value: float) -> None:
    with pytest.raises(ValueError):
        _compute_decay_python(bad_value, 100.0, 3600.0, 0, 110.0)
    with pytest.raises(ValueError):
        compute_decay_s0(bad_value, 100.0, 3600.0, 0, 110.0)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, 0.0, -10.0])
def test_decay_rejects_invalid_ttl(bad_value: float) -> None:
    with pytest.raises(ValueError):
        _compute_decay_python(1.0, 100.0, bad_value, 0, 110.0)
    with pytest.raises(ValueError):
        compute_decay_s0(1.0, 100.0, bad_value, 0, 110.0)


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -1e-6])
def test_decay_rejects_invalid_lambda_and_alpha(bad_value: float) -> None:
    with pytest.raises(ValueError):
        _compute_decay_python(1.0, 100.0, 3600.0, 0, 110.0, decay_lambda=bad_value)
    with pytest.raises(ValueError):
        _compute_decay_python(1.0, 100.0, 3600.0, 0, 110.0, reinforce_alpha=bad_value)
    with pytest.raises(ValueError):
        compute_decay_s0(1.0, 100.0, 3600.0, 0, 110.0, decay_lambda=bad_value)
    with pytest.raises(ValueError):
        compute_decay_s0(1.0, 100.0, 3600.0, 0, 110.0, reinforce_alpha=bad_value)


def test_pheromone_post_init_and_reinforce_reject_non_finite() -> None:
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            Pheromone.create(
                kind="attract",
                scope="mod/a",
                summary="valid",
                created_at=bad,
            )
        with pytest.raises(ValueError):
            Pheromone.create(
                kind="attract",
                scope="mod/a",
                summary="valid",
                ttl_seconds=bad,
            )

    ph = Pheromone.create(kind="attract", scope="mod/a", summary="valid", created_at=100.0)
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            ph.reinforce(now=bad)
        with pytest.raises(ValueError):
            ph.reinforce(ttl_seconds=bad)
        with pytest.raises(ValueError):
            ph.reinforce(strength_boost=bad)
    with pytest.raises(ValueError):
        ph.reinforce(ttl_seconds=0.0)
    with pytest.raises(ValueError):
        ph.reinforce(ttl_seconds=-5.0)


def test_decay_is_monotone_and_bounded() -> None:
    created = 1000.0
    ttl = 3600.0
    strength = 0.85
    dts = [0.0, 10.0, 60.0, 300.0, 1200.0, 3599.0, 3600.0, 5000.0]
    values = [
        _compute_decay_python(strength, created, ttl, 2, created + dt, decay_lambda=0.002)[0]
        for dt in dts
    ]
    for v in values:
        assert math.isfinite(v)
        assert 0.0 <= v <= strength
        assert 0.0 <= v <= 1.0
    for prev, curr in zip(values, values[1:]):
        assert curr <= prev
    assert values[-2] == 0.0
    assert values[-1] == 0.0


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf, -0.01])
def test_replay_scoring_rejects_invalid_inputs(bad_value: float) -> None:
    with pytest.raises(ValueError):
        compute_surprise(0.5, 0.5, surprise_override=bad_value)
    with pytest.raises(ValueError):
        compute_priority(bad_value, 10.0, half_life_hours=24.0)
    with pytest.raises(ValueError):
        compute_priority(1.0, bad_value, half_life_hours=24.0)


@pytest.mark.parametrize("bad_hl", [math.nan, math.inf, -math.inf, 0.0, -1.0])
def test_priority_rejects_invalid_half_life(bad_hl: float) -> None:
    with pytest.raises(ValueError):
        compute_priority(1.0, 10.0, half_life_hours=bad_hl)


def test_deterministic_topk_tie_breaking() -> None:
    index = HippocampalReplayIndex(half_life_hours=24.0)
    for ep_id in ("ep-c", "ep-a", "ep-b"):
        index.ingest_episode(
            ReplayEpisode(
                episode_id=ep_id,
                motif_key="shared/motif",
                summary=f"obs {ep_id}",
                surprise_override=1.0,
                timestamp_epoch=1000.0,
                wave_id="wave-1",
            )
        )
    ranked_1 = index.ranked_episodes(top_k=2, now_epoch=1100.0)
    ranked_2 = index.ranked_episodes(top_k=2, now_epoch=1100.0)
    assert [e["episode_id"] for e in ranked_1] == ["ep-a", "ep-b"]
    assert ranked_1 == ranked_2

    replay_1 = index.run_sleep_replay(top_k=2, now_epoch=1100.0)
    replay_2 = index.run_sleep_replay(top_k=2, now_epoch=1100.0)
    assert replay_1 == replay_2


def test_evict_expired_and_evict_lowest_salience() -> None:
    index = HippocampalReplayIndex(half_life_hours=24.0)
    episodes = [
        ReplayEpisode(
            episode_id="old",
            motif_key="k/old",
            summary="old ep",
            surprise_override=0.5,
            timestamp_epoch=100.0,
        ),
        ReplayEpisode(
            episode_id="mid",
            motif_key="k/mid",
            summary="mid ep",
            surprise_override=2.0,
            timestamp_epoch=900.0,
        ),
        ReplayEpisode(
            episode_id="new-low",
            motif_key="k/low",
            summary="low ep",
            surprise_override=0.1,
            timestamp_epoch=990.0,
        ),
    ]
    for ep in episodes:
        index.ingest_episode(ep)

    evicted_exp = index.evict_expired(max_age_seconds=500.0, now_epoch=1000.0)
    assert evicted_exp == 1
    assert index.status()["episode_count"] == 2

    evicted_sal = index.evict_lowest_salience(keep_count=1, now_epoch=1000.0)
    assert evicted_sal == 1
    remaining = index.ranked_episodes(now_epoch=1000.0)
    assert [e["episode_id"] for e in remaining] == ["mid"]

    with pytest.raises(ValueError):
        index.evict_expired(max_age_seconds=-1.0, now_epoch=1000.0)
    with pytest.raises(ValueError):
        index.evict_lowest_salience(keep_count=-1, now_epoch=1000.0)


def test_privacy_airlock_rejects_local_paths() -> None:
    index = HippocampalReplayIndex()
    synthetic_win_path = "C:" + "\\Users\\" + "someone\\secret.txt"
    synthetic_posix_path = "/ho" + "me/someone/secret.txt"

    for idx, bad_path in enumerate((synthetic_win_path, synthetic_posix_path)):
        ep = ReplayEpisode(
            episode_id=f"leak-{idx}",
            motif_key="sec/test",
            summary=f"saw {bad_path}",
            surprise_override=0.5,
            timestamp_epoch=1000.0,
        )
        with pytest.raises(PrivacyAirlockError):
            index.ingest_episode(ep)

    assert index.rejected_count == 2
    assert index.status()["episode_count"] == 0
