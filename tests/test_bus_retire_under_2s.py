"""Deterministic timing and durability regression tests for VR-2 (#7051).

Verifies that `run_post_retire_hooks()` and `execute_batch_retire()` return in
<2s even when non-critical telemetry/evolution/cleanup stages block for 5s+,
while critical durability/custody operations remain synchronous.
"""

from __future__ import annotations

import pathlib
import threading
import time
from typing import Any
from unittest.mock import patch

from fractalpus.bus.retire_cells.batch import execute_batch_retire
from fractalpus.bus.retire_cells.post_retire import run_post_retire_hooks
from fractalpus.bus.retire_cells.post_retire_stages import (
    flush_deferred_post_retire_tasks,
)


class _FakeBudgetLedger:
    def __init__(self) -> None:
        self.reaped = False
        self.closed = False

    def reap_expired(self) -> None:
        self.reaped = True

    def close(self) -> None:
        self.closed = True


class _FakeOrgBus:
    def __init__(self, *, ledger: _FakeBudgetLedger, rsi_started: threading.Event, rsi_sleep_s: float) -> None:
        self._ledger = ledger
        self._rsi_started = rsi_started
        self._rsi_sleep_s = rsi_sleep_s
        self.tier_outcomes: list[dict[str, Any]] = []

    def _rsi_on_retire_closeout(self, *, repo_root: pathlib.Path, ops_dir: pathlib.Path, wave_id: str | None) -> dict[str, Any]:
        self._rsi_started.set()
        if self._rsi_sleep_s > 0:
            time.sleep(self._rsi_sleep_s)
        return {"ok": True, "wave_id": wave_id}

    def get_budget_ledger(self, _ops_dir: pathlib.Path) -> _FakeBudgetLedger:
        return self._ledger

    def _resolve_retire_card_metadata(self, cid: str, **_kwargs: Any) -> dict[str, Any]:
        return {"conversation_id": cid, "level": "L3", "role": "builder"}

    def _emit_retire_tier_outcome(self, **kwargs: Any) -> dict[str, Any]:
        self.tier_outcomes.append(kwargs)
        return {"ok": True, "conversation_id": kwargs.get("conversation_id")}


def test_post_retire_hooks_returns_under_2s_with_slow_telemetry(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ledger = _FakeBudgetLedger()
    rsi_started = threading.Event()
    ob = _FakeOrgBus(ledger=ledger, rsi_started=rsi_started, rsi_sleep_s=5.0)
    custody_called: list[list[str]] = []

    def _slow_sleep(*_args: Any, **_kwargs: Any) -> Any:
        time.sleep(5.0)
        return {"blame_records_emitted": 0, "brier_outcomes_emitted": 0}

    def _sync_custody(*, target_ops: pathlib.Path, retired_cids: list[str], **_kwargs: Any) -> dict[str, Any]:
        custody_called.append(list(retired_cids))
        return {"ok": True, "transferred_count": len(retired_cids)}

    with (
        patch("fractalpus.bus.retire_cells.post_retire_stages._emit_cage_cal_telemetry_on_retire", _slow_sleep),
        patch("fractalpus.bus.retire_cells.post_retire_stages._attribute_and_record_causal_blame_on_retire", _slow_sleep),
        patch("fractalpus.bus.retire_cells.post_retire_stages._update_thompson_bandit_on_retire", _slow_sleep),
        patch("fractalpus.bus.retire_cells.post_retire_stages._update_pareto_bandit_on_retire", _slow_sleep),
        patch("fractalpus.bus.retire_cells.post_retire_stages._run_amortized_speciation_and_evolve", lambda **_kw: (time.sleep(5.0), False)[1:]),
        patch("fractalpus.bus.retire_cells.post_retire_stages._cleanup_retired_worktree_pool", _slow_sleep),
        patch("fractalpus.bus.retire_cells.post_retire_stages._prune_retired_card_hints", _slow_sleep),
        patch("fractalpus.bus.retire_cells.post_retire_stages._transfer_integration_backlog_custody_on_retire", _sync_custody),
    ):
        t0 = time.monotonic()
        res = run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="vr2-test",
            retired_cids=["cid-1"],
            slot="vr2",
            context={"force_rsi": True, "actual_usd": 0.0},
            resolve_org_bus_fn=lambda: ob,
        )
        elapsed = time.monotonic() - t0

    assert elapsed < 2.0, f"run_post_retire_hooks took {elapsed:.2f}s (expected < 2.0s)"
    assert res["ok"] is True
    assert res["deferred_telemetry"] is True
    assert res["rsi_deferred"] is True
    # Critical durability & custody receipts MUST complete synchronously.
    assert ledger.reaped is True
    assert ledger.closed is True
    assert len(ob.tier_outcomes) == 1
    assert custody_called == [["cid-1"]]
    assert res["backlog_transferred_count"] == 1
    # Deferred RSI thread was actually launched.
    assert rsi_started.wait(timeout=1.0) is True


def test_post_retire_hooks_sync_telemetry_opt_in(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ledger = _FakeBudgetLedger()
    rsi_started = threading.Event()
    ob = _FakeOrgBus(ledger=ledger, rsi_started=rsi_started, rsi_sleep_s=0.0)

    with (
        patch("fractalpus.bus.retire_cells.post_retire_stages._emit_cage_cal_telemetry_on_retire", return_value=True),
        patch(
            "fractalpus.bus.retire_cells.post_retire_stages._attribute_and_record_causal_blame_on_retire",
            return_value={"blame_records_emitted": 2, "brier_outcomes_emitted": 1},
        ),
        patch(
            "fractalpus.bus.retire_cells.post_retire_stages._run_amortized_speciation_and_evolve",
            return_value=(True, True),
        ),
        patch(
            "fractalpus.bus.retire_cells.post_retire_stages._transfer_integration_backlog_custody_on_retire",
            return_value={"ok": True, "transferred_count": 3},
        ),
        patch("fractalpus.bus.retire_cells.post_retire_stages._cleanup_retired_worktree_pool", return_value={"ok": True}),
        patch("fractalpus.bus.retire_cells.post_retire_stages._prune_retired_card_hints", return_value=4),
    ):
        res = run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="vr2-sync",
            retired_cids=["cid-sync"],
            slot="vr2",
            context={"force_rsi": True, "sync_telemetry": True},
            resolve_org_bus_fn=lambda: ob,
        )

    assert res["deferred_telemetry"] is False
    assert res["rsi"]["ok"] is True
    assert res["cage_cal_entries"] == 1
    assert res["causal_blame_records_emitted"] == 2
    assert res["brier_outcomes_emitted"] == 1
    assert res["auto_evolve_ran"] is True
    assert res["speciation_ran"] is True
    assert res["backlog_transferred_count"] == 3
    assert res["card_hints_pruned"] == 4
    assert flush_deferred_post_retire_tasks(timeout_s=0.1) == 0


def test_batch_retire_defers_slow_reap_orphans(tmp_path: pathlib.Path) -> None:
    reap_started = threading.Event()

    def _slow_reap() -> None:
        reap_started.set()
        time.sleep(5.0)

    t0 = time.monotonic()
    payload, rc = execute_batch_retire(
        ["cid-batch-1"],
        retire_one_fn=lambda cid: {"ok": True, "conversation_id": cid, "status": "retired"},
        post_retire_fn=lambda cids: {"ok": True, "retired_count": len(cids)},
        reap_orphans_fn=_slow_reap,
        archive=True,
        recursive=True,
    )
    elapsed = time.monotonic() - t0

    assert rc == 0
    assert elapsed < 2.0, f"execute_batch_retire took {elapsed:.2f}s (expected < 2.0s)"
    assert payload["retired_count"] == 1
    assert reap_started.wait(timeout=1.0) is True
