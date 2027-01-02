"""Tests for SING-5A #9722: trajectory_wal.jsonl ingestion, invoked gating, and S2 budget."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from hooks import session_end_octopus_hook as hook


def _init_ops(tmp_path: Path) -> Path:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    return ops_dir


def _write_jsonl(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in records),
        encoding="utf-8",
    )


def test_collect_and_promote_from_trajectory_wal(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    _write_jsonl(
        ops_dir / "trajectory_wal.jsonl",
        [
            {"tool": "run_command", "command": "pytest -q", "exit_code": 0, "is_error": False, "conversation_id": "conv-wal-1"},
            {"tool": "run_command", "command": "pytest -q", "exit_code": 0, "is_error": False, "conversation_id": "conv-wal-1"},
            {"tool": "run_command", "command": "pytest -q", "exit_code": 0, "is_error": False, "conversation_id": "other-conv"},
        ],
    )

    res = hook.run_stop_hook(
        {"hook_event_name": "Stop", "cwd": str(tmp_path), "conversation_id": "conv-wal-1"},
        budget_ms=15000.0,
    )
    assert res["decision"] == "allow"
    assert res["tier_a_promoted"] >= 1
    assert res["octopus_brain_invoked"] is True


def test_trajectory_wal_shard_fallback(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    _write_jsonl(
        ops_dir / "trajectory_wal" / "001.jsonl",
        [
            {"tool": "run_command", "command": "git status", "exit_code": 0, "conversation_id": "conv-shard"},
            {"tool": "run_command", "command": "git status", "exit_code": 0, "conversation_id": "conv-shard"},
        ],
    )
    deadline = time.monotonic() + 5.0
    cmds = hook._collect_trajectory_commands(ops_dir, {"conversation_id": "conv-shard"}, deadline)
    assert cmds == ["git status", "git status"]


def test_scar_harvest_from_trajectory_wal_exit_code_and_is_error(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    _write_jsonl(
        ops_dir / "trajectory_wal.jsonl",
        [
            {"tool": "run_command", "command": "pytest -q tests/a.py", "exit_code": 1, "is_error": True, "conversation_id": "conv-scar"},
            {"tool": "run_command", "command": "ruff check src", "exit_code": 0, "is_error": True, "conversation_id": "conv-scar"},
        ],
    )
    res = hook.run_stop_hook(
        {"hook_event_name": "Stop", "cwd": str(tmp_path), "conversation_id": "conv-scar"},
        budget_ms=5000.0,
    )
    assert res["scars_harvested"] == 2
    scars = [json.loads(line) for line in (ops_dir / "graveyard.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(scars) == 2


def test_empty_commands_does_not_mark_brain_invoked(tmp_path: Path) -> None:
    _init_ops(tmp_path)
    res = hook.run_stop_hook(
        {"hook_event_name": "Stop", "cwd": str(tmp_path), "conversation_id": "conv-empty"},
        budget_ms=5000.0,
    )
    assert res["decision"] == "allow"
    assert res["effective"] == 0
    assert res["octopus_brain_invoked"] is False


def test_s2_distillation_reachable_under_default_budget(tmp_path: Path, monkeypatch: Any) -> None:
    ops_dir = _init_ops(tmp_path)
    _write_jsonl(
        ops_dir / "trajectory_wal.jsonl",
        [
            {"tool": "run_command", "command": "pytest -q", "exit_code": 0, "conversation_id": "conv-s2"},
        ],
    )
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    monkeypatch.delenv("FRACTALPUS_STOP_ENABLE_S2", raising=False)

    captured: dict[str, Any] = {}

    class _FakeAcc:
        @staticmethod
        def distill_trace_candidates(traces: list[Any], **kwargs: Any) -> dict[str, Any]:
            captured["traces"] = traces
            captured["kwargs"] = kwargs
            return {"engine": "fake-s2", "arrival_tablets": [], "smartscripts": []}

    monkeypatch.setitem(sys.modules, "fractalpus.intel.hook_accelerators", _FakeAcc)

    deadline = time.monotonic() + (hook.DEFAULT_BUDGET_MS / 1000.0)
    res = hook._phase_s2_trace_distillation(
        ops_dir,
        {"conversation_id": "conv-s2"},
        "2027-01-01T00:00:00.000000Z",
        deadline,
    )
    assert res["invoked"] is True
    assert res["persisted"] is True
    assert res["engine"] == "fake-s2"
    assert len(captured["traces"]) == 1


def test_s2_distillation_skips_below_50ms(tmp_path: Path, monkeypatch: Any) -> None:
    ops_dir = _init_ops(tmp_path)
    monkeypatch.delenv("FRACTALPUS_DISABLE_EMBEDDED_LLM", raising=False)
    monkeypatch.delenv("FRACTALPUS_STOP_ENABLE_S2", raising=False)

    res = hook._phase_s2_trace_distillation(
        ops_dir,
        {"conversation_id": "conv-low"},
        "2027-01-01T00:00:00.000000Z",
        time.monotonic() + 0.01,
    )
    assert res == {"invoked": False, "persisted": False, "reason": "budget_below_50ms"}
