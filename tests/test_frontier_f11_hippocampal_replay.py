"""Red-team falsification & live integration tests for HippocampalReplayIndex (F11)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.stigmergic_board.board import StigmergicBoard
from fractalpus.stigmergic_board.hippocampal_replay_index import (
    ConsolidatedMotifV1,
    HippocampalReplayIndex,
    PrivacyAirlockError,
    ReplayEpisode,
    SCHEMA_VERSION_MOTIF,
    SCHEMA_VERSION_REPLAY,
    compute_priority,
    compute_surprise,
)
from fractalpus.stigmergic_board.memorag_clue_index import MemoRAGClueIndex


def _build_synthetic_secret() -> str:
    return "".join(("sk", "-", "live", "-", "a1b2c3d4e5f6g7h8i9j0k1l2"))


def _build_synthetic_gh_token() -> str:
    return "".join(("gh", "p_", "A1b2C3d4E5f6G7h8I9j0K1l2"))


def _build_synthetic_win_path() -> str:
    return "".join(("C:", "\\", "Users", "\\", "alice", "\\", "private", "\\", "secret.json"))


def _build_synthetic_posix_path() -> str:
    return "".join(("/", "home", "/", "alice", "/", ".ssh", "/", "id_rsa"))


def _build_synthetic_drive_path() -> str:
    return "".join(("D:", "\\", "work", "\\", "internal.env"))


def test_high_surprise_failure_outranks_routine_noise() -> None:
    now = 1_700_000_000.0
    index = HippocampalReplayIndex(half_life_hours=24.0, now_fn=lambda: now)

    routine = ReplayEpisode(
        episode_id="ep-routine",
        motif_key="routine_cache_hit",
        summary="Routine cache lookup succeeded",
        outcome="routine",
        expected_prob=0.5,
        observed_outcome=0.5,
        timestamp_epoch=now,
    )
    failure = ReplayEpisode(
        episode_id="ep-failure",
        motif_key="unexpected_rollback",
        summary="Unexpected rollback after preflight pass",
        outcome="failure",
        expected_prob=0.95,
        observed_outcome=0.0,
        timestamp_epoch=now,
    )
    index.ingest_episode(routine)
    index.ingest_episode(failure)

    ranked = index.ranked_episodes()
    assert len(ranked) == 2
    assert ranked[0]["episode_id"] == "ep-failure"
    assert ranked[0]["priority"] > ranked[1]["priority"]
    assert ranked[0]["surprise"] > ranked[1]["surprise"]

    # Even far in the future when decayed priority underflows to 0.0, surprise tie-breaks.
    future_ranked = index.ranked_episodes(now_epoch=now + 100_000 * 3600.0)
    assert future_ranked[0]["episode_id"] == "ep-failure"
    assert future_ranked[0]["priority"] == 0.0
    assert future_ranked[0]["surprise"] > future_ranked[1]["surprise"]


def test_temporal_recency_decay_ranks_fresher_above_stale() -> None:
    now = 1_700_000_000.0
    index = HippocampalReplayIndex(half_life_hours=12.0, now_fn=lambda: now)

    stale = ReplayEpisode(
        episode_id="ep-stale",
        motif_key="stale_issue",
        summary="Failure from 48 hours ago",
        outcome="failure",
        expected_prob=0.9,
        observed_outcome=0.0,
        timestamp_epoch=now - 48.0 * 3600.0,
    )
    fresh = ReplayEpisode(
        episode_id="ep-fresh",
        motif_key="fresh_issue",
        summary="Failure from 10 minutes ago",
        outcome="failure",
        expected_prob=0.9,
        observed_outcome=0.0,
        timestamp_epoch=now - 600.0,
    )
    index.ingest_episode(stale)
    index.ingest_episode(fresh)

    ranked = index.ranked_episodes()
    assert [r["episode_id"] for r in ranked] == ["ep-fresh", "ep-stale"]
    assert ranked[0]["priority"] > ranked[1]["priority"]
    assert compute_priority(2.0, 12.0 * 3600.0, half_life_hours=12.0) == pytest.approx(1.0)
    assert compute_surprise(0.95, 0.0, outcome="failure") > compute_surprise(0.5, 0.5)


def test_privacy_airlock_rejects_secrets_and_local_paths_fail_closed() -> None:
    now = 1_700_000_000.0
    index = HippocampalReplayIndex(half_life_hours=24.0, now_fn=lambda: now)

    bad_cases = [
        ("sk_summary", {"summary": f"token={_build_synthetic_secret()}"}),
        ("gh_tag", {"tags": (_build_synthetic_gh_token(),)}),
        ("win_summary", {"summary": f"path={_build_synthetic_win_path()}"}),
        ("posix_meta_val", {"metadata": {"nested": [{"file": _build_synthetic_posix_path()}]}}),
        ("drive_meta_key", {"metadata": {_build_synthetic_drive_path(): "value"}}),
    ]
    for label, overrides in bad_cases:
        ep = ReplayEpisode(
            episode_id=f"bad-{label}",
            motif_key=f"motif_{label}",
            summary=overrides.get("summary", "clean summary"),
            outcome="failure",
            expected_prob=0.9,
            observed_outcome=0.0,
            timestamp_epoch=now,
            tags=overrides.get("tags", ()),
            metadata=overrides.get("metadata", {}),
        )
        with pytest.raises(PrivacyAirlockError):
            index.ingest_episode(ep)

    assert index.status()["episode_count"] == 0
    assert index.status()["rejected_count"] == len(bad_cases)
    replay = index.run_sleep_replay()
    assert replay["motifs"] == []
    assert replay["ranked_episodes"] == []


def test_deterministic_motifs_provenance_and_round_trip(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    idx1 = HippocampalReplayIndex(half_life_hours=24.0, now_fn=lambda: now)
    idx2 = HippocampalReplayIndex(half_life_hours=24.0, now_fn=lambda: now)

    episodes = [
        ReplayEpisode(
            episode_id="ep-1",
            motif_key="Schema Drift",
            summary="First drift incident",
            outcome="failure",
            expected_prob=0.9,
            observed_outcome=0.0,
            timestamp_epoch=now - 120.0,
            wave_id="wave-1",
        ),
        ReplayEpisode(
            episode_id="ep-2",
            motif_key="  schema drift  ",
            summary="Second drift incident",
            outcome="failure",
            expected_prob=0.85,
            observed_outcome=0.0,
            timestamp_epoch=now - 60.0,
            wave_id="wave-2",
        ),
    ]
    for ep in episodes:
        idx1.ingest_episode(ep)
    for ep in reversed(episodes):
        idx2.ingest_episode(ep)

    # Duplicate ingestion is a deterministic no-op.
    dup = idx1.ingest_episode(episodes[0])
    assert dup["accepted"] is False
    assert dup["duplicate"] is True

    res1 = idx1.run_sleep_replay(min_support=2, now_epoch=now)
    res2 = idx2.run_sleep_replay(min_support=2, now_epoch=now)
    assert res1["schema_version"] == SCHEMA_VERSION_REPLAY
    assert res1["provenance_digest"] == res2["provenance_digest"]
    assert len(res1["motifs"]) == 1
    motif = ConsolidatedMotifV1.from_dict(res1["motifs"][0])
    assert motif.schema_version == SCHEMA_VERSION_MOTIF
    assert motif.support_count == 2
    assert motif.wave_ids == ("wave-1", "wave-2")
    assert motif.episode_ids == ("ep-1", "ep-2")
    assert motif.provenance_hash == res2["motifs"][0]["provenance_hash"]

    save_path = tmp_path / "replay_index.json"
    idx1.save(save_path)
    reloaded = HippocampalReplayIndex.load(save_path, now_fn=lambda: now)
    res3 = reloaded.run_sleep_replay(min_support=2, now_epoch=now)
    assert res3["provenance_digest"] == res1["provenance_digest"]
    assert res3["motifs"][0]["provenance_hash"] == motif.provenance_hash

    # Unknown schema JSON fails cleanly with ValueError.
    unknown = tmp_path / "unknown.json"
    unknown.write_text(json.dumps({"arbitrary": True}), encoding="utf-8")
    with pytest.raises(ValueError, match="schema_version"):
        HippocampalReplayIndex.load(unknown)


def test_load_revalidates_privacy_fail_closed(tmp_path: Path) -> None:
    tampered = tmp_path / "tampered.json"
    tampered.write_text(
        json.dumps(
            {
                "schema_version": SCHEMA_VERSION_REPLAY,
                "half_life_hours": 24.0,
                "episodes": [
                    {
                        "episode_id": "ep-tampered",
                        "motif_key": "tampered_key",
                        "summary": f"leaked {_build_synthetic_secret()}",
                        "outcome": "failure",
                        "expected_prob": 0.9,
                        "observed_outcome": 0.0,
                        "timestamp_epoch": 1_700_000_000.0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(PrivacyAirlockError):
        HippocampalReplayIndex.load(tampered)


def test_live_integration_with_stigmergic_board_and_memorag(tmp_path: Path) -> None:
    now = 1_700_000_000.0
    board = StigmergicBoard(board_dir=tmp_path / "board")
    board.post(
        kind="repel",
        scope="ci/flaky_step",
        summary="Retry storm caused CI timeout",
        strength=0.95,
        created_at=now,
        tags=("ci", "timeout"),
    )
    board.post(
        kind="attract",
        scope="ci/fast_cache",
        summary="Warm cache shaved 40s off build",
        strength=0.5,
        created_at=now,
        tags=("ci", "cache"),
    )

    clue_index = MemoRAGClueIndex(board=None)
    clue_index.record_dead_end(
        scope="db/migrations",
        hypothesis="Dropping index inline during peak traffic is safe",
        reason="Lock contention stalled writes for 18 seconds",
        tags=("db", "dead_end"),
        now=now,
    )

    index = HippocampalReplayIndex(half_life_hours=24.0, now_fn=lambda: now)
    assert index.ingest_from_board(board, wave_id="wave-board") == 2
    assert index.ingest_from_memorag(clue_index, wave_id="wave-memo") == 1
    # Re-ingesting the same board/clues is idempotent.
    assert index.ingest_from_board(board, wave_id="wave-board") == 0
    assert index.ingest_from_memorag(clue_index, wave_id="wave-memo") == 0

    replay = index.run_sleep_replay(top_k=10, min_support=1, now_epoch=now)
    assert replay["episode_count"] == 3
    top_ep = replay["ranked_episodes"][0]
    assert top_ep["outcome"] == "failure"
    assert replay["ranked_episodes"][-1]["motif_key"] == "ci/fast_cache"
