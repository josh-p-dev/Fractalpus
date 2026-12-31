"""Behavioral tests for Stop-hook pheromone WAL hygiene."""

from __future__ import annotations

import json
from pathlib import Path

from hooks.session_end_octopus_hook import run_stop_hook


def _init_repo(tmp_path: Path, *, older_valid_from: str | None = None) -> Path:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    if older_valid_from is not None:
        rollup = {
            "schema_version": "1.0",
            "valid_from_utc": older_valid_from,
            "observed_at_utc": older_valid_from,
            "updated_at_utc": older_valid_from,
            "counts": {
                "total_rollups": 1,
                "tier_a_promoted": 0,
                "tier_b_queued": 0,
                "scars_harvested": 0,
            },
            "recent": [],
        }
        (ops_dir / "memory_rollup.json").write_text(
            json.dumps(rollup, indent=2) + "\n", encoding="utf-8"
        )
    return ops_dir


def test_zero_delta_stop_does_not_write_pheromone(tmp_path: Path) -> None:
    older_ts = "2020-01-01T00:00:00.000000Z"
    ops_dir = _init_repo(tmp_path, older_valid_from=older_ts)

    res = run_stop_hook(
        {
            "hook_event_name": "Stop",
            "cwd": str(tmp_path),
            "session_id": "sess-zero-delta",
        },
        budget_ms=5000.0,
    )

    assert res["decision"] == "allow"
    assert res["effective"] == 0
    assert res["rollup_updated"] is True
    assert not (ops_dir / "pheromones.jsonl").exists()

    rollup = json.loads((ops_dir / "memory_rollup.json").read_text(encoding="utf-8"))
    assert rollup["valid_from_utc"] == older_ts
    assert rollup["counts"]["total_rollups"] == 2


def test_delta_stop_appends_pheromone_with_fresh_valid_from(tmp_path: Path) -> None:
    older_ts = "2020-01-01T00:00:00.000000Z"
    ops_dir = _init_repo(tmp_path, older_valid_from=older_ts)

    res = run_stop_hook(
        {
            "hook_event_name": "Stop",
            "cwd": str(tmp_path),
            "session_id": "sess-delta-scar",
            "errors": ["ValueError: boom in worker"],
        },
        budget_ms=5000.0,
    )

    assert res["scars_harvested"] == 1
    assert res["rollup_updated"] is True

    pheromone_path = ops_dir / "pheromones.jsonl"
    assert pheromone_path.is_file()
    lines = [
        line for line in pheromone_path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["scars_harvested"] == 1
    assert rec["valid_from_utc"] == rec["observed_at_utc"]
    assert rec["valid_from_utc"] != older_ts


def test_delta_then_zero_delta_produces_single_pheromone_line(tmp_path: Path) -> None:
    ops_dir = _init_repo(tmp_path)

    first = run_stop_hook(
        {
            "hook_event_name": "Stop",
            "cwd": str(tmp_path),
            "session_id": "sess-two-step",
            "commands": ["pytest -q", "pytest -q"],
        },
        budget_ms=5000.0,
    )
    assert first["tier_a_promoted"] >= 1

    second = run_stop_hook(
        {
            "hook_event_name": "Stop",
            "cwd": str(tmp_path),
            "session_id": "sess-two-step",
        },
        budget_ms=5000.0,
    )
    assert second["effective"] == 0
    assert second["rollup_updated"] is True

    lines = [
        line
        for line in (ops_dir / "pheromones.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["valid_from_utc"] == rec["observed_at_utc"]
