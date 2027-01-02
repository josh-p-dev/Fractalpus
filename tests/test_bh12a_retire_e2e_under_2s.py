"""BH-12A (#9540): End-to-end retire wall-time collapse (<2s) tests.

Verifies that:
- Default retire completes in <2s even when closed-loop outcome recording,
  cost-history scans, and expired-reservation sweeps are slow.
- Atomic budget lease release executes synchronously on the critical path.
- Deferred closed-loop outcome recording & sweeps execute cleanly in the
  background and can be joined via ``drain_deferred_retire_sweeps()``.
- Opt-in ``sync_sweeps=True`` preserves synchronous closed-loop outcomes.
- ``BusStateStore`` skips redundant ``PRAGMA journal_mode=WAL;`` and DDL on
  subsequent connections/event appends.
- Lease/archive errors are surfaced (not silently swallowed).
- Public symbol parity holds on ``fractalpus.bus.retire`` and
  ``fractalpus.bus_cells.retire_cell``.
"""
from __future__ import annotations

import argparse
import pathlib
import threading
import time
from typing import Any
from unittest.mock import patch

from fractalpus.bus import retire as retire_mod
from fractalpus.bus import state_store as state_store_mod
from fractalpus.bus_cells import retire_cell


class _FakeBudgetLedger:
    def __init__(self, *, reap_sleep_s: float = 0.0) -> None:
        self._reap_sleep_s = reap_sleep_s
        self.reap_finished = threading.Event()
        self.reap_count = 0
        self.finalized: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def _run_read(self, _fn: Any) -> dict[str, str]:
        return {"state": "RESERVED"}

    def reap_expired(self) -> None:
        if self._reap_sleep_s > 0.0:
            time.sleep(self._reap_sleep_s)
        with self._lock:
            self.reap_count += 1
        self.reap_finished.set()

    def close(self) -> None:
        return None


class _FakeOrgBus:
    def __init__(self, ledger: _FakeBudgetLedger) -> None:
        self._ledger = ledger
        self.finalized_ids: list[str] = []
        self._rsi_on_retire_closeout = None

    def get_budget_ledger(self, _ops_dir: pathlib.Path) -> _FakeBudgetLedger:
        return self._ledger

    def budget_finalize_launch(
        self,
        ledger: _FakeBudgetLedger,
        res_id: str,
        *,
        ok: bool,
        actual_usd: float | None = None,
        reason: str = "",
    ) -> None:
        self.finalized_ids.append(res_id)
        ledger.finalized.append(
            {
                "reservation_id": res_id,
                "ok": ok,
                "actual_usd": actual_usd,
                "reason": reason,
            }
        )

    def _resolve_retire_card_metadata(self, cid: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "conversation_id": cid,
            "level": "L3",
            "role": "builder",
            "budget_reservation_id": f"res-{cid}",
        }

    def _emit_retire_tier_outcome(self, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "conversation_id": kwargs.get("conversation_id")}


def test_post_retire_defers_closed_loop_outcomes_under_2s(tmp_path: pathlib.Path) -> None:
    """Default post-retire returns well under 2s even when outcomes & reap sleep 0.6s each."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = _FakeBudgetLedger(reap_sleep_s=0.6)
    ob = _FakeOrgBus(ledger)
    outcomes_started = threading.Event()
    outcomes_finished = threading.Event()

    def _slow_outcomes(**_kwargs: Any) -> dict[str, Any]:
        outcomes_started.set()
        time.sleep(0.6)
        outcomes_finished.set()
        return {"routing_ledger": {"recorded": True}}

    with (
        patch.object(retire_mod, "resolve_org_bus", return_value=ob),
        patch.object(retire_mod, "_record_closed_loop_retire_outcomes", side_effect=_slow_outcomes),
    ):
        t0 = time.monotonic()
        result = retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="bh12a",
            retired_cids=["cid-bh12a"],
            slot="bh12a-slot",
            context={"actual_usd": 0.12},
        )
        elapsed_s = time.monotonic() - t0

    assert elapsed_s < 2.0, f"expected <2s hot path, got {elapsed_s:.3f}s"
    assert result["ok"] is True
    assert result["deferred_sweeps"] is True
    assert result["closed_loop_outcomes"] == {"deferred": True, "scheduled": True}
    assert "res-cid-bh12a" in result["budget_settled"]
    assert ledger.finalized and ledger.finalized[0]["reservation_id"] == "res-cid-bh12a"

    joined = retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
    assert joined >= 1
    assert outcomes_started.is_set()
    assert outcomes_finished.is_set()
    assert ledger.reap_finished.is_set()


def test_post_retire_sync_sweeps_runs_closed_loop_outcomes_inline(tmp_path: pathlib.Path) -> None:
    """Explicit sync_sweeps=True keeps synchronous closed-loop outcome recording."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = _FakeBudgetLedger()
    ob = _FakeOrgBus(ledger)
    expected = {"routing_ledger": {"recorded": True}, "routing_economy": {"recorded": True}}

    with (
        patch.object(retire_mod, "resolve_org_bus", return_value=ob),
        patch.object(retire_mod, "_record_closed_loop_retire_outcomes", return_value=expected),
    ):
        result = retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="bh12a-sync",
            retired_cids=["cid-sync"],
            context={"sync_sweeps": True, "actual_usd": 0.05},
        )

    assert result["deferred_sweeps"] is False
    assert result["closed_loop_outcomes"] == expected


def test_cmd_retire_surfaces_errors_without_silent_swallowing(tmp_path: pathlib.Path) -> None:
    """Errors from run_cmd_retire propagate in non-JSON mode and return rc=1 in JSON mode."""
    args_raise = argparse.Namespace(
        conversation_id="cid-err",
        slot="s1",
        repo_root=str(tmp_path),
        ops_dir=str(tmp_path / ".ops"),
        archive=True,
        dry_run=False,
        json=False,
        preserve_daemons=True,
        kill_owned_pids=False,
        sync_sweeps=False,
    )
    with patch.object(retire_mod, "run_cmd_retire", side_effect=RuntimeError("archive boom")):
        try:
            retire_mod.cmd_retire(args_raise)
        except RuntimeError as exc:
            assert "archive boom" in str(exc)
        else:
            raise AssertionError("expected RuntimeError to propagate")

    args_json = argparse.Namespace(**{**vars(args_raise), "json": True})
    with patch.object(retire_mod, "run_cmd_retire", side_effect=RuntimeError("lease boom")):
        rc = retire_mod.cmd_retire(args_json)
    assert rc == 1


def test_state_store_skips_redundant_wal_init_on_event_append(tmp_path: pathlib.Path) -> None:
    """Repeated record_bus_event_safe calls reuse initialized DB without re-running DDL."""
    ops_dir = tmp_path / ".ops"
    db_path = ops_dir / "swarm_state.db"
    init_calls = 0
    orig_init = state_store_mod.BusStateStore.initialize

    def _counting_init(self: state_store_mod.BusStateStore) -> dict[str, Any]:
        nonlocal init_calls
        init_calls += 1
        return orig_init(self)

    with patch.object(state_store_mod.BusStateStore, "initialize", _counting_init):
        ev1 = state_store_mod.record_bus_event_safe("retire", conversation_id="c1", ops_dir=ops_dir)
        ev2 = state_store_mod.record_bus_event_safe("retire", conversation_id="c2", ops_dir=ops_dir)

    assert ev1 is not None and ev2 is not None and ev2 > ev1
    assert db_path.is_file()
    assert init_calls == 1


def test_retire_cell_public_symbol_parity() -> None:
    """fractalpus.bus_cells.retire_cell re-exports all expected helpers from bus.retire."""
    for name in retire_cell.__all__:
        assert hasattr(retire_mod, name)
        assert getattr(retire_cell, name) is getattr(retire_mod, name)
