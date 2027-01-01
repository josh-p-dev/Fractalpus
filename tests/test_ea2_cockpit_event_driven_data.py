"""Tests for event-driven Mission Control snapshot caching (EA-2 #8690)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.mission_control import data as mc_data
from fractalpus.mission_control.data import (
    clear_snapshot_cache,
    collect_plain_english_summary,
    collect_snapshot,
)


@pytest.fixture(autouse=True)
def _reset_snapshot_cache() -> Any:
    clear_snapshot_cache()
    yield
    clear_snapshot_cache()


def _assert_no_eta_banner(obj: Any) -> None:
    if isinstance(obj, dict):
        sanitized = {k: v for k, v in obj.items() if k != "repo_root"}
    else:
        sanitized = obj
    serialized = json.dumps(sanitized, sort_keys=True, default=str).lower()
    assert "#8277" not in serialized
    assert "eta_banner" not in serialized


def test_snapshot_cold_miss_then_warm_hit_under_5ms(tmp_path: Path) -> None:
    (tmp_path / ".ops" / "shifts").mkdir(parents=True)

    first = collect_snapshot(tmp_path, include_prs=False)
    assert first["cache_hit"] is False
    assert first["cache_telemetry"]["cache_hit"] is False
    assert first["cache_telemetry"]["invalidation_reason"] == "cold"

    t0 = time.perf_counter()
    second = collect_snapshot(tmp_path, include_prs=False)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert second["cache_hit"] is True
    assert second["cache_telemetry"]["cache_hit"] is True
    assert second["cache_telemetry"]["invalidation_reason"] is None
    assert elapsed_ms < 5.0

    # Underlying payload matches exactly across cache hit.
    assert first["generated_utc"] == second["generated_utc"]
    assert first["schema_version"] == second["schema_version"]
    assert first["swarm"] == second["swarm"]
    assert first["handoffs"] == second["handoffs"]


def test_snapshot_invalidates_immediately_on_shift_file_mutation(tmp_path: Path) -> None:
    lane_dir = tmp_path / ".ops" / "shifts" / "lane1"
    lane_dir.mkdir(parents=True)
    card_path = lane_dir / "pcp_card.json"
    card_path.write_text(
        json.dumps({"level": "L2", "role": "builder", "status": "running", "conversation_id": "cid-1"}),
        encoding="utf-8",
    )

    first = collect_snapshot(tmp_path, include_prs=False)
    assert first["cache_hit"] is False
    assert first["cache_telemetry"]["invalidation_reason"] == "cold"

    warm = collect_snapshot(tmp_path, include_prs=False)
    assert warm["cache_hit"] is True

    # Mutate file content (size changes even within same coarse mtime tick).
    card_path.write_text(
        json.dumps(
            {
                "level": "L2",
                "role": "builder",
                "status": "completed_and_verified",
                "conversation_id": "cid-1",
                "note": "updated state payload",
            }
        ),
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    refreshed = collect_snapshot(tmp_path, include_prs=False)
    refresh_elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert refreshed["cache_hit"] is False
    assert refreshed["cache_telemetry"]["invalidation_reason"] == "state_changed"
    assert refresh_elapsed_ms < 50.0 or refreshed["cache_telemetry"]["refresh_ms"] < 50.0

    warm_again = collect_snapshot(tmp_path, include_prs=False)
    assert warm_again["cache_hit"] is True
    assert warm_again["generated_utc"] == refreshed["generated_utc"]


def test_snapshot_invalidates_immediately_on_sqlite_wal_commit(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    db_path = ops_dir / "swarm_state.db"

    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT)")
        writer.execute("INSERT INTO events (body) VALUES ('initial')")
        writer.commit()

        # Seed cache: cold miss then warm hit.
        first = collect_snapshot(tmp_path, include_prs=False)
        assert first["cache_hit"] is False
        assert first["cache_telemetry"]["invalidation_reason"] == "cold"

        second = collect_snapshot(tmp_path, include_prs=False)
        assert second["cache_hit"] is True

        # Commit from external connection without checkpointing WAL.
        writer.execute("INSERT INTO events (body) VALUES ('wal-commit-without-checkpoint')")
        writer.commit()

        after_wal = collect_snapshot(tmp_path, include_prs=False)
        assert after_wal["cache_hit"] is False
        assert after_wal["cache_telemetry"]["invalidation_reason"] == "state_changed"

        settled = collect_snapshot(tmp_path, include_prs=False)
        assert settled["cache_hit"] is True
    finally:
        writer.close()


def test_plain_english_summary_cache_lifecycle(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    first = collect_plain_english_summary(tmp_path)
    assert first["cache_hit"] is False
    assert first["cache_telemetry"]["invalidation_reason"] == "cold"

    second = collect_plain_english_summary(tmp_path)
    assert second["cache_hit"] is True
    assert second["cache_telemetry"]["invalidation_reason"] is None
    assert second["generated_utc"] == first["generated_utc"]

    # Mutate a direct file inside .ops/
    (ops_dir / "MISSION.json").write_text(
        json.dumps({"status": "active", "title": "updated mission"}),
        encoding="utf-8",
    )

    third = collect_plain_english_summary(tmp_path)
    assert third["cache_hit"] is False
    assert third["cache_telemetry"]["invalidation_reason"] == "state_changed"

    fourth = collect_plain_english_summary(tmp_path)
    assert fourth["cache_hit"] is True


def test_use_cache_bypass_and_clear_snapshot_cache(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)

    seeded = collect_snapshot(tmp_path, include_prs=False)
    assert seeded["cache_hit"] is False
    assert seeded["cache_telemetry"]["invalidation_reason"] == "cold"

    bypassed = collect_snapshot(tmp_path, include_prs=False, use_cache=False)
    assert bypassed["cache_hit"] is False
    assert bypassed["cache_telemetry"]["invalidation_reason"] == "bypassed"

    # Bypass does not prevent the existing cached entry from remaining warm.
    still_warm = collect_snapshot(tmp_path, include_prs=False)
    assert still_warm["cache_hit"] is True
    assert still_warm["generated_utc"] == seeded["generated_utc"]

    clear_snapshot_cache()
    after_clear = collect_snapshot(tmp_path, include_prs=False)
    assert after_clear["cache_hit"] is False
    assert after_clear["cache_telemetry"]["invalidation_reason"] == "cold"


def test_zero_eta_banner_fields_in_snapshot_and_summary(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    snapshot = collect_snapshot(tmp_path, include_prs=False)
    summary = collect_plain_english_summary(tmp_path)

    _assert_no_eta_banner(snapshot)
    _assert_no_eta_banner(summary)


def test_returned_snapshot_non_aliasing_and_thread_safety(tmp_path: Path) -> None:
    (tmp_path / ".ops").mkdir(parents=True)

    first = collect_snapshot(tmp_path, include_prs=False)
    original_schema = first["schema_version"]
    first["schema_version"] = "mutated-by-caller"
    first["injected_key"] = "should-not-persist"

    second = collect_snapshot(tmp_path, include_prs=False)
    assert second["cache_hit"] is True
    assert second["schema_version"] == original_schema
    assert "injected_key" not in second

    errors: list[BaseException] = []
    hits: list[bool] = []
    lock = threading.Lock()

    def _worker() -> None:
        try:
            for _ in range(10):
                snap = collect_snapshot(tmp_path, include_prs=False)
                snap["local_mutation"] = True
                with lock:
                    hits.append(bool(snap["cache_hit"]))
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:  # pragma: no cover
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert all(hits)
    assert "local_mutation" not in collect_snapshot(tmp_path, include_prs=False)
    assert callable(mc_data.clear_snapshot_cache)
