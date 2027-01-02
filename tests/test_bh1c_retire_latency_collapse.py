"""Behavioral latency and durability tests for BH-1C (#9470).

Verifies that default retire defers synchronous cost-history scans
(``_load_prior_costs``) and expired-reservation sweeps (``budget_ledger.reap_expired``)
off the critical path while preserving atomic budget lease release and full
opt-in synchronous parity.
"""
from __future__ import annotations

import pathlib
import threading
import time
from typing import Any
from unittest.mock import patch

from fractalpus.bus import retire as retire_mod
from fractalpus.bus_cells import retire_cell


class _SlowBudgetLedger:
    """Fake BudgetLedger with configurable sleep in ``reap_expired()``."""

    def __init__(self, *, reap_sleep_s: float = 0.0) -> None:
        self._reap_sleep_s = reap_sleep_s
        self.reap_started = threading.Event()
        self.reap_finished = threading.Event()
        self.reap_count = 0
        self.close_count = 0
        self.finalized: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def _run_read(self, _fn: Any) -> dict[str, str]:
        return {"state": "RESERVED"}

    def reap_expired(self) -> None:
        self.reap_started.set()
        if self._reap_sleep_s > 0.0:
            time.sleep(self._reap_sleep_s)
        with self._lock:
            self.reap_count += 1
        self.reap_finished.set()

    def close(self) -> None:
        with self._lock:
            self.close_count += 1


class _FakeOrgBus:
    def __init__(self, ledger: _SlowBudgetLedger) -> None:
        self._ledger = ledger
        self.tier_outcomes: list[dict[str, Any]] = []
        self.finalized_ids: list[str] = []
        self._rsi_on_retire_closeout = None

    def get_budget_ledger(self, _ops_dir: pathlib.Path) -> _SlowBudgetLedger:
        return self._ledger

    def budget_finalize_launch(
        self,
        ledger: _SlowBudgetLedger,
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
        self.tier_outcomes.append(kwargs)
        return {"ok": True, "conversation_id": kwargs.get("conversation_id")}


def test_default_retire_under_150ms_with_slow_cost_and_reap_scans(
    tmp_path: pathlib.Path,
) -> None:
    """Default retire completes in <150ms even when cost scan and reap sleep 0.5s each."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = _SlowBudgetLedger(reap_sleep_s=0.5)
    ob = _FakeOrgBus(ledger)
    prior_costs_started = threading.Event()
    prior_costs_finished = threading.Event()

    def _slow_tier_outcome_rows(
        _target_ops: pathlib.Path,
        *_args: Any,
        **_kwargs: Any,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        prior_costs_started.set()
        time.sleep(0.5)
        prior_costs_finished.set()
        return (
            [
                {
                    "conversation_id": "cid-bh1c",
                    "outcome_verified": True,
                    "retirement_only": False,
                    "actual_usd": 0.42,
                }
            ],
            {},
        )

    # Measure unmocked baseline with 0ms scans so NTFS fsync overhead does not mask
    # the deferred-sweep critical path latency.
    warmup_ops = tmp_path / ".ops-warmup"
    warmup_ops.mkdir(parents=True)
    warmup_ob = _FakeOrgBus(_SlowBudgetLedger(reap_sleep_s=0.0))
    with patch.object(retire_mod, "resolve_org_bus", return_value=warmup_ob):
        retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=warmup_ops,
            wave_id="bh1c-warmup",
            retired_cids=["cid-warmup"],
            slot="bh1c",
            context={"skip_worktree_cleanup": True},
        )
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)

    baseline_ops = tmp_path / ".ops-baseline"
    baseline_ops.mkdir(parents=True)
    baseline_ob = _FakeOrgBus(_SlowBudgetLedger(reap_sleep_s=0.0))
    with patch.object(retire_mod, "resolve_org_bus", return_value=baseline_ob):
        b0 = time.perf_counter()
        retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=baseline_ops,
            wave_id="bh1c-baseline",
            retired_cids=["cid-baseline"],
            slot="bh1c",
            context={"skip_worktree_cleanup": True},
        )
        baseline_ms = (time.perf_counter() - b0) * 1000.0
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)

    before_stats = retire_mod.deferred_retire_sweep_stats()

    with (
        patch.object(retire_mod, "resolve_org_bus", return_value=ob),
        patch(
            "fractalpus.routing.thompson_bandit.tier_outcome_rows",
            side_effect=_slow_tier_outcome_rows,
        ),
    ):
        t0 = time.perf_counter()
        result = retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="bh1c-wave",
            retired_cids=["cid-bh1c"],
            slot="bh1c",
            context={"skip_worktree_cleanup": True},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Critical path added <150ms over baseline despite 1.0s of combined scan latency,
    # and stayed strictly faster than either single 500ms scan.
    delta_ms = elapsed_ms - baseline_ms
    assert delta_ms < 150.0, (
        f"retire added {delta_ms:.1f}ms over baseline ({baseline_ms:.1f}ms -> {elapsed_ms:.1f}ms)"
    )
    assert elapsed_ms < 500.0, f"retire took {elapsed_ms:.1f}ms (expected < 500ms)"
    assert result["ok"] is True
    assert result["deferred_sweeps"] is True
    assert result["prior_costs_deferred"] is True
    assert result["reap_expired_deferred"] is True

    # Atomic budget lease release MUST have completed synchronously before return.
    assert result["budget_settled"] == ["res-cid-bh1c"]
    assert ob.finalized_ids == ["res-cid-bh1c"]
    assert ledger.finalized == [
        {
            "reservation_id": "res-cid-bh1c",
            "ok": True,
            "actual_usd": None,
            "reason": "",
        }
    ]
    assert ledger.reap_count == 0

    # Deferred sweep was scheduled and finishes cleanly when drained.
    after_schedule_stats = retire_mod.deferred_retire_sweep_stats()
    assert after_schedule_stats["scheduled"] >= before_stats["scheduled"] + 1
    assert prior_costs_started.wait(timeout=1.5) is True
    joined = retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
    assert joined >= 1
    assert prior_costs_finished.is_set() is True
    assert ledger.reap_finished.is_set() is True
    assert ledger.reap_count == 1
    after_drain_stats = retire_mod.deferred_retire_sweep_stats()
    assert after_drain_stats["completed"] >= before_stats["completed"] + 1


def test_explicit_reservation_id_released_atomically_without_cids(
    tmp_path: pathlib.Path,
) -> None:
    """Explicit reservation_id still releases synchronously when retired_cids is empty."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = _SlowBudgetLedger(reap_sleep_s=0.5)
    ob = _FakeOrgBus(ledger)

    baseline_ops = tmp_path / ".ops-baseline"
    baseline_ops.mkdir(parents=True)
    baseline_ob = _FakeOrgBus(_SlowBudgetLedger(reap_sleep_s=0.0))
    with patch.object(retire_mod, "resolve_org_bus", return_value=baseline_ob):
        b0 = time.perf_counter()
        retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=baseline_ops,
            wave_id="bh1c-explicit-baseline",
            retired_cids=[],
            slot="bh1c",
            context={"reservation_id": "res-explicit-base", "skip_worktree_cleanup": True},
        )
        baseline_ms = (time.perf_counter() - b0) * 1000.0
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)

    with patch.object(retire_mod, "resolve_org_bus", return_value=ob):
        t0 = time.perf_counter()
        result = retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="bh1c-explicit",
            retired_cids=[],
            slot="bh1c",
            context={"reservation_id": "res-explicit-1", "skip_worktree_cleanup": True},
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    delta_ms = elapsed_ms - baseline_ms
    assert delta_ms < 150.0, (
        f"retire added {delta_ms:.1f}ms over baseline ({baseline_ms:.1f}ms -> {elapsed_ms:.1f}ms)"
    )
    assert elapsed_ms < 500.0, f"retire took {elapsed_ms:.1f}ms (expected < 500ms)"
    assert result["budget_settled"] == ["res-explicit-1"]
    assert ob.finalized_ids == ["res-explicit-1"]
    assert result["reap_expired_deferred"] is True
    assert ledger.reap_count == 0
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
    assert ledger.reap_count == 1


def test_sync_sweeps_and_reap_orphans_opt_in_run_synchronously(
    tmp_path: pathlib.Path,
) -> None:
    """Explicit opt-in flags run cost-history and reap_expired synchronously."""
    for flag in ("sync_sweeps", "reap_orphans"):
        ops_dir = tmp_path / f".ops-{flag}"
        ops_dir.mkdir(parents=True)
        ledger = _SlowBudgetLedger(reap_sleep_s=0.0)
        ob = _FakeOrgBus(ledger)
        prior_costs_calls: list[pathlib.Path] = []

        def _track_tier_outcome_rows(
            target_ops: pathlib.Path,
            *_args: Any,
            _calls: list[pathlib.Path] = prior_costs_calls,
            **_kwargs: Any,
        ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            _calls.append(target_ops)
            return (
                [
                    {
                        "conversation_id": "cid-sync",
                        "outcome_verified": True,
                        "retirement_only": False,
                        "actual_usd": 0.11,
                    }
                ],
                {},
            )

        with (
            patch.object(retire_mod, "resolve_org_bus", return_value=ob),
            patch(
                "fractalpus.routing.thompson_bandit.tier_outcome_rows",
                side_effect=_track_tier_outcome_rows,
            ),
        ):
            result = retire_mod._run_post_retire_hooks(
                repo_root=tmp_path,
                ops_dir=ops_dir,
                wave_id=f"bh1c-{flag}",
                retired_cids=["cid-sync"],
                slot="bh1c",
                context={flag: True, "skip_worktree_cleanup": True},
            )

        assert result["deferred_sweeps"] is False
        assert result["budget_settled"] == ["res-cid-sync"]
        assert prior_costs_calls == [ops_dir]
        assert ledger.reap_count == 1
        assert ledger.close_count == 1


def test_run_deferred_retire_sweeps_explicit_trigger(tmp_path: pathlib.Path) -> None:
    """Explicit trigger helper runs cost scan + reap_expired and returns structured summary."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    ledger = _SlowBudgetLedger(reap_sleep_s=0.0)
    ob = _FakeOrgBus(ledger)

    summary = retire_cell.run_deferred_retire_sweeps(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        wave_id="bh1c-manual",
        retired_cids=["cid-manual"],
        slot="bh1c",
        resolve_org_bus_fn=lambda: ob,
        load_prior_costs_fn=lambda _ops: {"a": 0.1, "b": 0.2},
    )
    assert summary["ok"] is True
    assert summary["prior_costs_count"] == 2
    assert summary["reaped_expired"] is True
    assert summary["errors"] == []
    assert ledger.reap_count == 1
    assert ledger.close_count == 1


def test_retire_cell_reexports_and_hygiene_invariants() -> None:
    """Verify retire_cell exports, zero invented caps, and Python 3.10+ UTC usage."""
    expected_exports = {
        "execute_batch_retire",
        "parse_batch_cids",
        "resolve_retire_targets",
        "deferred_retire_sweep_stats",
        "drain_deferred_retire_sweeps",
        "run_deferred_retire_sweeps",
        "schedule_deferred_retire_sweeps",
    }
    assert expected_exports.issubset(set(retire_cell.__all__))
    assert retire_cell.drain_deferred_retire_sweeps is retire_mod.drain_deferred_retire_sweeps
    assert retire_cell.schedule_deferred_retire_sweeps is retire_mod.schedule_deferred_retire_sweeps
    assert retire_cell.run_deferred_retire_sweeps is retire_mod.run_deferred_retire_sweeps

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    checked_paths = (
        repo_root / "fractalpus" / "bus" / "retire.py",
        repo_root / "fractalpus" / "bus_cells" / "retire_cell.py",
        pathlib.Path(__file__).resolve(),
    )
    forbidden_utc = "from datetime import " + "UTC"
    forbidden_caps = ("MAX_" + "WORKERS", "HARD_" + "CAP_", "MAX_" + "TABS")
    for path in checked_paths:
        text = path.read_text(encoding="utf-8")
        assert forbidden_utc not in text, f"Forbidden Python 3.11+ UTC import in {path}"
        for cap in forbidden_caps:
            assert cap not in text, f"Forbidden invented cap {cap!r} in {path}"
