"""Behavioral and adversarial falsification tests for the 1,000-session chaos crucible."""

from __future__ import annotations

import json
from pathlib import Path

from fractalpus.chaos import gauntlet_runner
from fractalpus.crucibles.chaos_1k_session_crucible import (
    run_chaos_1k_session_crucible,
    verify_crucible_state,
)


def test_run_chaos_1k_session_crucible_full_1000() -> None:
    receipt = run_chaos_1k_session_crucible(session_count=1000)

    assert receipt.sessions_completed == 1000
    assert receipt.orphaned_locks == 0
    assert receipt.utf8_bom_files == 0
    assert receipt.memory_delta_bounded is True
    assert receipt.active_registry_size == 0
    assert receipt.passed is True
    assert receipt.to_dict()["passed"] is True


def test_verify_crucible_state_fails_on_orphaned_lock_file(tmp_path: Path) -> None:
    session_dir = tmp_path / "session-0001"
    session_dir.mkdir(parents=True)
    (session_dir / "state.json").write_text('{"status": "done"}', encoding="utf-8")
    (session_dir / "state.lock.lock").write_text("stale", encoding="utf-8")

    receipt = verify_crucible_state(
        tmp_path,
        session_count=1,
        sessions_completed=1,
        sessions_recovered=1,
        memory_delta_bytes=0,
        memory_peak_bytes=1024,
        active_registry_size=0,
        duration_ms=1.0,
        concurrency=1,
    )

    assert receipt.passed is False
    assert receipt.orphaned_locks == 1


def test_verify_crucible_state_fails_on_utf8_bom_json(tmp_path: Path) -> None:
    session_dir = tmp_path / "session-0002"
    session_dir.mkdir(parents=True)
    (session_dir / "state.json").write_bytes(b"\xef\xbb\xbf" + b'{"status": "done"}')

    receipt = verify_crucible_state(
        tmp_path,
        session_count=1,
        sessions_completed=1,
        sessions_recovered=0,
        memory_delta_bytes=0,
        memory_peak_bytes=1024,
        active_registry_size=0,
        duration_ms=1.0,
        concurrency=1,
    )

    assert receipt.passed is False
    assert receipt.utf8_bom_files == 1


def test_verify_crucible_state_fails_on_nonzero_active_registry(tmp_path: Path) -> None:
    session_dir = tmp_path / "session-0003"
    session_dir.mkdir(parents=True)
    (session_dir / "state.json").write_text('{"status": "done"}', encoding="utf-8")

    receipt = verify_crucible_state(
        tmp_path,
        session_count=1,
        sessions_completed=1,
        sessions_recovered=0,
        memory_delta_bytes=0,
        memory_peak_bytes=1024,
        active_registry_size=1,
        duration_ms=1.0,
        concurrency=1,
    )

    assert receipt.passed is False
    assert receipt.memory_delta_bounded is False


def test_gauntlet_runner_run_1k_session_crucible() -> None:
    payload = gauntlet_runner.run_1k_session_crucible(session_count=100)

    assert isinstance(payload, dict)
    assert payload["passed"] is True
    assert payload["sessions_completed"] == 100


def test_gauntlet_runner_main_1k_session_chaos_json(capsys) -> None:
    rc = gauntlet_runner.main(["--suite", "1k-session-chaos", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    data = json.loads(captured.out)
    assert data["passed"] is True
