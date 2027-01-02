"""Regression and adversarial tests for SING-39D (#10013): zero silent-zero bus cure.

Strictly scoped to the 9 owned ``fractalpus/bus/`` modules (zero overlap with
``scripts/exorcise_smartscript_shelfware.py`` owned by sibling #9998).
"""

from __future__ import annotations

import logging
import sqlite3
import types
from pathlib import Path

import pytest

from fractalpus.budget.ledger_cells.models import (
    BudgetLedgerError,
    ReservationStateError,
)
from fractalpus.bus import reap_orphans, rebind
from fractalpus.bus.retire_cells import common as retire_common
from fractalpus.bus.retire_cells import post_retire_stages
from fractalpus.vitals import zero_silent_zero_gate

REPO_ROOT = Path(__file__).resolve().parent.parent

def _discover_cured_bus_modules() -> tuple[str, ...]:
    bus_dir = REPO_ROOT / "fractalpus" / "bus"
    top_stems = {"reap_orphans", "close_wave", "rebind", "status", "worktree_pool"}
    retire_stems = {"common", "commands", "decision_effect", "post_retire_stages"}
    discovered = [
        p.relative_to(REPO_ROOT).as_posix()
        for p in sorted(bus_dir.glob("*.py"))
        if p.stem in top_stems
    ]
    discovered.extend(
        p.relative_to(REPO_ROOT).as_posix()
        for p in sorted((bus_dir / "retire_cells").glob("*.py"))
        if p.stem in retire_stems
    )
    return tuple(discovered)


OWNED_BUS_MODULES: tuple[str, ...] = _discover_cured_bus_modules()


def test_owned_bus_modules_pass_zero_silent_zero_gate() -> None:
    report = zero_silent_zero_gate.run_gate(
        repo_root=REPO_ROOT,
        files=OWNED_BUS_MODULES,
        strict=False,
    )
    assert report["scanned_files"] == len(OWNED_BUS_MODULES)
    assert report["parse_error_count"] == 0, f"Parse errors: {report['parse_errors']}"
    assert report["violation_count"] == 0, f"Violations remain: {report['violations']}"
    assert report["violations"] == []
    assert report["ok"] is True


def test_read_json_dict_safe_logs_corrupt_json_and_returns_empty_dict(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not valid json", encoding="utf-8")

    with caplog.at_level(logging.DEBUG, logger=retire_common.__name__):
        result = retire_common._read_json_dict_safe(corrupt)

    assert result == {}
    assert any("Failed reading JSON dict" in rec.message for rec in caplog.records)


def test_get_reservation_state_safe_logs_sqlite_error_and_returns_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class _BrokenLedger:
        def _run_read(self, _fn):
            raise sqlite3.OperationalError("database is locked")

    with caplog.at_level(logging.DEBUG, logger=retire_common.__name__):
        state = retire_common._get_reservation_state_safe(_BrokenLedger(), "res-123")

    assert state is None
    assert any("Failed reading reservation state" in rec.message for rec in caplog.records)


def test_finalize_budget_reservation_handles_expired_and_non_expired_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _ExpiredBus:
        @staticmethod
        def budget_finalize_launch(*_args, **_kwargs):
            raise ReservationStateError("reservation in state 'EXPIRED'")

    class _FailingBus:
        @staticmethod
        def budget_finalize_launch(*_args, **_kwargs):
            raise BudgetLedgerError("ledger write failure")

    assert (
        retire_common._finalize_budget_reservation_on_retire(
            _ExpiredBus(),
            object(),
            "res-exp",
            passed_flag=True,
            actual_usd=0.1,
            rollback_flag=False,
            target_ops=tmp_path,
        )
        is True
    )

    assert (
        retire_common._finalize_budget_reservation_on_retire(
            _FailingBus(),
            object(),
            "res-fail",
            passed_flag=False,
            actual_usd=0.2,
            rollback_flag=True,
            target_ops=tmp_path,
        )
        is False
    )
    captured = capsys.readouterr()
    assert "budget_finalize_launch" in captured.err


def test_reap_orphans_resolve_shifts_dirs_logs_error_and_returns_empty_list(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(**_kwargs):
        raise OSError("shifts dir inaccessible")

    fake_bus = types.SimpleNamespace(_resolve_shifts_dirs=_boom)
    with caplog.at_level(logging.DEBUG, logger=reap_orphans.__name__):
        dirs = reap_orphans._resolve_shifts_dirs_list(fake_bus)

    assert dirs == []
    assert any("_resolve_shifts_dirs failed" in rec.message for rec in caplog.records)


def test_reap_orphans_fetch_live_states_logs_and_falls_back_sequentially(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _broken_parallel(_items, _fn):
        raise RuntimeError("pool crashed")

    def _get_conv_state(cid: str) -> str:
        return "IDLE" if cid == "cid-1" else "RUNNING"

    fake_bus = types.SimpleNamespace(
        parallel_fetch_status=_broken_parallel,
        get_conv_state=_get_conv_state,
    )
    with caplog.at_level(logging.DEBUG, logger=reap_orphans.__name__):
        states = reap_orphans._fetch_live_states(fake_bus, ["cid-1", "cid-2"])

    assert states["cid-1"].run_state == "IDLE"
    assert states["cid-2"].run_state == "RUNNING"
    assert any("falling back to sequential query" in rec.message for rec in caplog.records)


def test_rebind_resolve_effective_shifts_dir_logs_and_falls_back_to_repo_root(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(*_args, **_kwargs):
        raise OSError("manifest resolution failed")

    fake_bus = types.SimpleNamespace(_resolve_shifts_dir_for_manifest=_boom)
    with caplog.at_level(logging.DEBUG, logger=rebind.__name__):
        resolved = rebind._resolve_effective_shifts_dir(
            fake_bus,
            shifts_dir="",
            repo_root=str(tmp_path),
        )

    assert resolved == tmp_path / ".ops" / "shifts"
    assert any("_resolve_shifts_dir_for_manifest failed" in rec.message for rec in caplog.records)


def test_defer_post_retire_task_records_degraded_hook_on_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def _failing_task() -> None:
        raise RuntimeError("deferred boom")

    thread = post_retire_stages._defer_post_retire_task(_failing_task, name="sing39d-test")
    thread.join(timeout=5.0)
    assert not thread.is_alive()

    captured = capsys.readouterr()
    assert "deferred_task:sing39d-test" in captured.err
    assert "deferred boom" in captured.err
