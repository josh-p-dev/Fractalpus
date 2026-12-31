"""Focused edge-case tests for hippocampal replay and MemoRAG clue indexes."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.stigmergic_board.hippocampal_replay_index import (
    SCHEMA_VERSION_MOTIF,
    SCHEMA_VERSION_REPLAY,
    ConsolidatedMotifV1,
    HippocampalReplayIndex,
    ReplayEpisode,
)
from fractalpus.stigmergic_board.memorag_clue_index import (
    DeadEndClue,
    MemoRAGClueIndex,
)

_INVALID_FINITE_VALUES = (
    math.nan,
    math.inf,
    -math.inf,
    True,
    False,
)


def _base_episode_dict(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "episode_id": "ep-1",
        "motif_key": "mod/router",
        "summary": "unexpected retry storm",
        "outcome": "failure",
        "expected_prob": 0.9,
        "observed_outcome": 0.0,
        "surprise_override": None,
        "timestamp_epoch": 1000.0,
        "wave_id": "wave-1",
        "source": "stigmergic_board",
        "tags": ["retry"],
        "metadata": {"component": "router"},
    }
    payload.update(overrides)
    return payload


def _base_motif_dict(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema_version": SCHEMA_VERSION_MOTIF,
        "motif_id": "motif-0123456789abcdef",
        "motif_key": "mod/router",
        "signature": "mod/router|failure",
        "support_count": 2,
        "mean_surprise": 1.25,
        "max_priority": 0.75,
        "wave_ids": ["wave-1"],
        "episode_ids": ["ep-1", "ep-2"],
        "provenance_hash": "a" * 64,
        "consolidated_at_epoch": 1000.0,
    }
    payload.update(overrides)
    return payload


def _base_clue_dict(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "clue_id": "clue-1",
        "scope": "svc/auth",
        "coupled_scopes": ["svc/gateway"],
        "hypothesis": "cache miss caused timeout",
        "reason": "reproduced with warm cache",
        "author_cid": "agent-a",
        "pheromone_id": "ph-1",
        "created_at": 1000.0,
        "superseded_by": None,
        "tags": ["memorag", "dead_end", "falsified"],
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize(
    "field_name",
    ("expected_prob", "observed_outcome", "surprise_override", "timestamp_epoch"),
)
@pytest.mark.parametrize("bad_value", _INVALID_FINITE_VALUES)
def test_replay_episode_from_dict_rejects_non_finite_and_bool_floats(
    field_name: str,
    bad_value: object,
) -> None:
    with pytest.raises(ValueError):
        ReplayEpisode.from_dict(_base_episode_dict(**{field_name: bad_value}))


@pytest.mark.parametrize(
    "field_name",
    ("mean_surprise", "max_priority", "consolidated_at_epoch"),
)
@pytest.mark.parametrize("bad_value", (math.nan, math.inf, -math.inf))
def test_consolidated_motif_from_dict_rejects_non_finite_floats(
    field_name: str,
    bad_value: float,
) -> None:
    with pytest.raises(ValueError):
        ConsolidatedMotifV1.from_dict(_base_motif_dict(**{field_name: bad_value}))


@pytest.mark.parametrize("bad_count", (-1, -100, True, False))
def test_consolidated_motif_from_dict_rejects_negative_or_bool_support_count(
    bad_count: object,
) -> None:
    with pytest.raises(ValueError):
        ConsolidatedMotifV1.from_dict(_base_motif_dict(support_count=bad_count))


@pytest.mark.parametrize("bad_ts", (math.nan, math.inf, -math.inf))
def test_replay_index_ingest_rejects_non_finite_timestamp(bad_ts: float) -> None:
    index = HippocampalReplayIndex(now_fn=lambda: 1000.0)
    episode = ReplayEpisode(
        episode_id="ep-nonfinite-ts",
        motif_key="mod/a",
        summary="bad timestamp",
        timestamp_epoch=bad_ts,
    )
    with pytest.raises(ValueError):
        index.ingest_episode(episode)
    assert index.status()["episode_count"] == 0


@pytest.mark.parametrize("bad_id", ("", " ", "\t\n"))
def test_replay_index_ingest_rejects_empty_or_whitespace_episode_id(
    bad_id: str,
) -> None:
    index = HippocampalReplayIndex(now_fn=lambda: 1000.0)
    episode = ReplayEpisode(
        episode_id=bad_id,
        motif_key="mod/a",
        summary="empty id",
        timestamp_epoch=1000.0,
    )
    with pytest.raises(ValueError):
        index.ingest_episode(episode)
    assert index.status()["episode_count"] == 0


@pytest.mark.parametrize("bad_now", (math.nan, math.inf, -math.inf))
def test_replay_index_query_methods_reject_non_finite_now_epoch(
    bad_now: float,
) -> None:
    index = HippocampalReplayIndex(now_fn=lambda: 1000.0)
    index.ingest_episode(
        ReplayEpisode(
            episode_id="ep-valid",
            motif_key="mod/a",
            summary="valid episode",
            timestamp_epoch=1000.0,
        )
    )
    with pytest.raises(ValueError):
        index.ranked_episodes(now_epoch=bad_now)
    with pytest.raises(ValueError):
        index.consolidate_motifs(now_epoch=bad_now)
    with pytest.raises(ValueError):
        index.run_sleep_replay(now_epoch=bad_now)


@pytest.mark.parametrize("bad_rejected", (-1, -5, True, False))
def test_replay_index_load_rejects_negative_or_bool_rejected_count(
    tmp_path: Path,
    bad_rejected: object,
) -> None:
    state_file = tmp_path / "replay_bad_rejected.json"
    payload = {
        "schema_version": SCHEMA_VERSION_REPLAY,
        "half_life_hours": 24.0,
        "rejected_count": bad_rejected,
        "episodes": [_base_episode_dict()],
    }
    state_file.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ValueError):
        HippocampalReplayIndex.load(state_file)


def test_replay_index_load_preserves_valid_state(tmp_path: Path) -> None:
    index = HippocampalReplayIndex(half_life_hours=12.0, now_fn=lambda: 1200.0)
    index.ingest_episode(
        ReplayEpisode(
            episode_id="ep-keep-1",
            motif_key="mod/keep",
            summary="valid persisted episode",
            outcome="failure",
            expected_prob=0.9,
            observed_outcome=0.0,
            timestamp_epoch=1000.0,
            wave_id="wave-2",
        )
    )
    index.rejected_count = 3
    saved = index.save(tmp_path / "replay_valid.json")

    loaded = HippocampalReplayIndex.load(saved, now_fn=lambda: 1200.0)
    status = loaded.status()
    assert status["episode_count"] == 1
    assert status["rejected_count"] == 3
    assert status["half_life_hours"] == 12.0
    ranked = loaded.ranked_episodes()
    assert [entry["episode_id"] for entry in ranked] == ["ep-keep-1"]


@pytest.mark.parametrize("bad_created_at", _INVALID_FINITE_VALUES)
def test_dead_end_clue_from_dict_rejects_non_finite_and_bool_created_at(
    bad_created_at: object,
) -> None:
    with pytest.raises(ValueError):
        DeadEndClue.from_dict(_base_clue_dict(created_at=bad_created_at))


@pytest.mark.parametrize("bad_strength", (-0.01, -1.0, math.nan, math.inf, -math.inf))
def test_memorag_record_dead_end_rejects_invalid_strength(
    bad_strength: float,
) -> None:
    index = MemoRAGClueIndex()
    with pytest.raises(ValueError):
        index.record_dead_end(
            scope="svc/auth",
            hypothesis="bad strength",
            reason="testing validation",
            strength=bad_strength,
            now=1000.0,
        )


@pytest.mark.parametrize("bad_ttl", (0.0, -1.0, math.nan, math.inf, -math.inf))
def test_memorag_record_dead_end_rejects_invalid_ttl_seconds(
    bad_ttl: float,
) -> None:
    index = MemoRAGClueIndex()
    with pytest.raises(ValueError):
        index.record_dead_end(
            scope="svc/auth",
            hypothesis="bad ttl",
            reason="testing validation",
            ttl_seconds=bad_ttl,
            now=1000.0,
        )


def test_memorag_query_coupled_and_active_clues_tie_break_by_id() -> None:
    index = MemoRAGClueIndex()
    created_clues: list[DeadEndClue] = []
    created_pheromone_ids: list[str] = []

    for i in range(6):
        clue, pheromones = index.record_dead_end(
            scope="svc/tie",
            hypothesis=f"hypothesis {i}",
            reason=f"reason {i}",
            strength=0.8,
            ttl_seconds=3600.0,
            now=1000.0,
        )
        created_clues.append(clue)
        created_pheromone_ids.extend(ph.pheromone_id for ph in pheromones)

    active = index.active_clues(scopes="svc/tie", now=1000.0)
    assert [c.clue_id for c in active] == sorted(c.clue_id for c in created_clues)

    coupled = index.query_coupled(scopes="svc/tie", min_strength=0.0, now=1000.0)
    assert [ph.pheromone_id for ph in coupled] == sorted(created_pheromone_ids)
