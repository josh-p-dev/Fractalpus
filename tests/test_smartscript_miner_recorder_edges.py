"""Edge-case hardening tests for SmartScript v2 miner and recorder (#6438)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts.miner import (
    CURSOR_FILENAME,
    _atomic_write_json,
    mine_traces,
)
from fractalpus.smartscripts.recorder import (
    TrajectoryRecorder,
    _save_session_data,
    atomic_append_jsonl,
)


def test_miner_atomic_write_json_rejects_non_finite_floats(tmp_path: Path) -> None:
    target = tmp_path / "payload.json"
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            _atomic_write_json(target, {"score": bad})
    assert not target.exists()


def test_mine_traces_resets_corrupted_cursor_types(tmp_path: Path) -> None:
    traces = tmp_path / "traces.jsonl"
    cursor = tmp_path / CURSOR_FILENAME
    rows = [
        {
            "schema_version": "2.0",
            "session_id": f"s{i}",
            "tool_name": "read_file",
            "command_skeleton": "read_file a.py",
            "exit_code": 0,
        }
        for i in range(3)
    ]
    traces.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    cursor.write_text(json.dumps({"byte_offset": True, "inode": "bad"}), encoding="utf-8")

    result = mine_traces(traces, cursor_path=cursor, min_support=3, no_jev=True)
    assert result["cursor_reset"] is True
    assert result["byte_offset_start"] == 0
    assert result["events_read"] == 3


def test_recorder_atomic_append_jsonl_rejects_non_finite_floats(tmp_path: Path) -> None:
    wal = tmp_path / "wal.jsonl"
    for bad in (math.nan, math.inf, -math.inf):
        with pytest.raises(ValueError):
            atomic_append_jsonl(wal, {"metric": bad})
    assert not wal.exists()


def test_recorder_run_shell_rejects_invalid_numeric_args(tmp_path: Path) -> None:
    rec = TrajectoryRecorder("edge_test", wal_path=tmp_path / "wal.jsonl")
    for bad_timeout in (0.0, -1.0, math.nan, math.inf, True):
        with pytest.raises(ValueError, match="timeout_s"):
            rec.run_shell(["python", "--version"], timeout_s=bad_timeout)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="expected_exit_code"):
        rec.run_shell(["python", "--version"], expected_exit_code=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tokens_used"):
        rec.run_shell(["python", "--version"], tokens_used=-1)


def test_recorder_gh_action_rejects_non_finite_latency_and_bad_tokens(tmp_path: Path) -> None:
    rec = TrajectoryRecorder("edge_test", wal_path=tmp_path / "wal.jsonl")
    for bad_lat in (math.nan, math.inf, -math.inf, -0.1, True):
        with pytest.raises(ValueError, match="latency_ms"):
            rec.record_gh_action("click", {"x": 1}, latency_ms=bad_lat)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tokens_used"):
        rec.record_gh_action("click", {"x": 1}, tokens_used=-5)


def test_recorder_finish_rejects_non_finite_total_latency(tmp_path: Path) -> None:
    rec = TrajectoryRecorder("edge_test", wal_path=tmp_path / "wal.jsonl")
    rec.record_assertion("ok", True)
    for bad in (math.nan, math.inf, -math.inf, -1.0, True):
        with pytest.raises(ValueError, match="total_latency_ms"):
            rec.finish(total_latency_ms=bad)  # type: ignore[arg-type]


def test_recorder_save_session_data_rejects_non_finite_floats(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _save_session_data(tmp_path, "sess-bad", {"latency_ms": math.nan})
    assert not (tmp_path / "sess-bad.session.json").exists()
