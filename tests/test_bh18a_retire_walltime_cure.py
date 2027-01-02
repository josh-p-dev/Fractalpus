"""BH-18A (#9587): Real-profile cure for live 52s `fractalpus bus retire` wall-time hang.

Verifies that:
- Per-phase timings (``phase_timings_ms``) are emitted in ``--json`` stdout and stderr.
- Default retire bypasses heavy lazy ``org_bus`` import cascades
  (``_resolve_shifts_dir_for_manifest``, ``get_budget_ledger`` when no DB/reservation,
  ``_resolve_retire_card_metadata``) and does NOT run synchronous slow sweeps unless
  ``--sync-sweeps`` is explicitly passed.
- Atomic budget lease settlement (real SQLite ``BudgetLedger``) and shift-card archival
  (``shifts/active`` -> ``shifts/archive``) still complete synchronously before return.
- Live subprocess invocation wall-time stays strictly under 3,000ms.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import patch

from fractalpus.budget.ledger import BudgetLedger
from fractalpus.bus import retire as retire_mod
from fractalpus.bus.retire_cells import cmd_retire_modes as crm_mod
from fractalpus.bus.retire_cells import post_retire_stages as prs_mod


def _make_retire_args(
    *,
    cid: str,
    root: pathlib.Path,
    ops: pathlib.Path,
    shifts: pathlib.Path,
    sync_sweeps: bool = False,
    json_flag: bool = True,
    reservation_id: str = "",
    actual_usd: float | None = 0.01,
) -> argparse.Namespace:
    return argparse.Namespace(
        conversation_id=cid,
        slot="",
        manifest="",
        shifts_dir=str(shifts),
        repo_root=str(root),
        ops_dir=str(ops),
        wave_id="bh18a-wave",
        archive=True,
        recursive=False,
        cascade_active=False,
        exclude_cid=[],
        prefix="[SHIFT-ENDED]",
        dry_run=False,
        json=json_flag,
        verbose=False,
        no_jev=True,
        no_worktree_cleanup=True,
        rollback_budget=False,
        actual_usd=actual_usd,
        budget_reservation_id=reservation_id,
        preserve_daemons=True,
        kill_owned_pids=False,
        no_reap_orphans=False,
        reap_orphans=None,
        sync_sweeps=sync_sweeps,
    )


def _write_active_card(
    shifts: pathlib.Path,
    cid: str,
    *,
    budget_reservation_id: str = "",
) -> pathlib.Path:
    active_dir = shifts / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    card_path = active_dir / f"{cid}.json"
    card: dict[str, Any] = {
        "conversation_id": cid,
        "slot": "bh18a-slot",
        "level": "L3",
        "role": "builder",
        "retired": False,
        "active": True,
    }
    if budget_reservation_id:
        card["budget_reservation_id"] = budget_reservation_id
    card_path.write_text(json.dumps(card), encoding="utf-8")
    return card_path


def test_json_output_includes_phase_timings_ms(tmp_path: pathlib.Path, capsys: Any) -> None:
    """Both stdout JSON and stderr metadata include structured ``phase_timings_ms``."""
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    cid = "11111111-2222-3333-4444-555555555501"
    active_card = _write_active_card(shifts, cid)

    class _MinimalOb:
        pcp_engine = type("_Pcp", (), {"resolve_shifts_dir": staticmethod(lambda **_kw: shifts)})()

        def _warn_non_uuid_cid(self, _cid: str, **_kw: Any) -> None:
            return None

        def retire_conversation_tree(self, target_cid: str, **_kw: Any) -> dict[str, Any]:
            return {
                "conversation_id": target_cid,
                "archived": True,
                "retired_descendants": [],
                "descendant_errors": [],
            }

        def _make_stigmergic_bridge(self, *_args: Any, **_kw: Any) -> None:
            return None

        def _best_effort_reap_orphans(self, **_kw: Any) -> None:
            return None

        _rsi_on_retire_closeout = None

    args = _make_retire_args(cid=cid, root=tmp_path, ops=ops, shifts=shifts)
    with patch.object(retire_mod, "resolve_org_bus", return_value=_MinimalOb()):
        rc = retire_mod.cmd_retire(args)

    assert rc == 0
    captured = capsys.readouterr()
    stdout_payload = json.loads(captured.out.strip())
    stderr_payload = json.loads(captured.err.strip())

    for key in (
        "retire_tree_ms",
        "load_card_ms",
        "bridge_settle_ms",
        "post_retire_hooks_ms",
        "archive_cards_ms",
        "reap_orphans_ms",
        "total_ms",
    ):
        assert key in stdout_payload["phase_timings_ms"]
        assert isinstance(stdout_payload["phase_timings_ms"][key], (int, float))
        assert stdout_payload["phase_timings_ms"][key] >= 0.0

    for key in ("policy_ms", "resolve_level_ms", "run_cmd_retire_ms", "state_store_event_ms", "total_ms"):
        assert key in stderr_payload["phase_timings_ms"]
        assert isinstance(stderr_payload["phase_timings_ms"][key], (int, float))
        assert stderr_payload["phase_timings_ms"][key] >= 0.0

    # Shift-card archival still occurred synchronously.
    assert not active_card.exists()
    assert (shifts / "archive" / f"{cid}.json").is_file()
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
    prs_mod.flush_deferred_post_retire_tasks(timeout_s=5.0)


def test_default_retire_skips_heavy_lazy_lookups_and_slow_sweeps(tmp_path: pathlib.Path) -> None:
    """Default retire avoids heavy ``org_bus`` lazy imports and defers slow sweeps."""
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    cid = "11111111-2222-3333-4444-555555555502"
    _write_active_card(shifts, cid)

    class _StrictOb:
        pcp_engine = type("_Pcp", (), {"resolve_shifts_dir": staticmethod(lambda **_kw: shifts)})()
        _rsi_on_retire_closeout = None

        def _warn_non_uuid_cid(self, _cid: str, **_kw: Any) -> None:
            return None

        def retire_conversation_tree(self, target_cid: str, **_kw: Any) -> dict[str, Any]:
            return {
                "conversation_id": target_cid,
                "archived": True,
                "retired_descendants": [],
                "descendant_errors": [],
            }

        def _make_stigmergic_bridge(self, *_args: Any, **_kw: Any) -> None:
            return None

        def _best_effort_reap_orphans(self, **_kw: Any) -> None:
            raise AssertionError("default retire must preserve daemons and skip reap_orphans")

        def __getattr__(self, name: str) -> Any:
            if name in {
                "_resolve_shifts_dir_for_manifest",
                "_resolve_retire_card_metadata",
                "get_budget_ledger",
                "_load_shift_cards_map",
            }:
                raise AssertionError(f"default retire must NOT trigger lazy lookup: {name}")
            raise AttributeError(name)

    args = _make_retire_args(cid=cid, root=tmp_path, ops=ops, shifts=shifts, sync_sweeps=False)
    slow_sweep_started = threading.Event()

    def _slow_tier_outcome_rows(*_args: Any, **_kwargs: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        slow_sweep_started.set()
        time.sleep(0.5)
        return [], {}

    with (
        patch.object(retire_mod, "resolve_org_bus", return_value=_StrictOb()),
        patch("fractalpus.routing.thompson_bandit.tier_outcome_rows", side_effect=_slow_tier_outcome_rows),
    ):
        t0 = time.perf_counter()
        rc = retire_mod.cmd_retire(args)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert rc == 0
    assert elapsed_ms < 1000.0, f"default retire took {elapsed_ms:.1f}ms"
    assert not slow_sweep_started.is_set()
    assert (shifts / "archive" / f"{cid}.json").is_file()
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
    prs_mod.flush_deferred_post_retire_tasks(timeout_s=5.0)


def test_atomic_budget_lease_settlement_and_archival_via_direct_ledger(tmp_path: pathlib.Path) -> None:
    """Real SQLite BudgetLedger settles reservations atomically without lazy ``ob.get_budget_ledger``."""
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    ops.mkdir(parents=True, exist_ok=True)
    db_path = ops / "budget.sqlite"
    ledger = BudgetLedger(db_path, default_cap_usd=50.0)
    handle = ledger.reserve("bh18a-agent", "org_bus", 0.25, 300.0)
    res_id = handle.reservation_id
    ledger.close()

    cid = "11111111-2222-3333-4444-555555555503"
    active_card = _write_active_card(shifts, cid, budget_reservation_id=res_id)

    class _DirectLedgerOb:
        pcp_engine = type("_Pcp", (), {"resolve_shifts_dir": staticmethod(lambda **_kw: shifts)})()
        _rsi_on_retire_closeout = None

        def _warn_non_uuid_cid(self, _cid: str, **_kw: Any) -> None:
            return None

        def retire_conversation_tree(self, target_cid: str, **_kw: Any) -> dict[str, Any]:
            return {
                "conversation_id": target_cid,
                "archived": True,
                "retired_descendants": [],
                "descendant_errors": [],
            }

        def _make_stigmergic_bridge(self, *_args: Any, **_kw: Any) -> None:
            return None

        def budget_finalize_launch(
            self,
            b_ledger: BudgetLedger,
            r_id: str,
            *,
            ok: bool,
            actual_usd: float | None = None,
            reason: str = "",
        ) -> None:
            del ok, reason
            b_ledger.commit(r_id, float(actual_usd or 0.0))

        def __getattr__(self, name: str) -> Any:
            if name == "get_budget_ledger":
                raise AssertionError("must open BudgetLedger directly without lazy ob.get_budget_ledger")
            raise AttributeError(name)

    args = _make_retire_args(
        cid=cid,
        root=tmp_path,
        ops=ops,
        shifts=shifts,
        reservation_id=res_id,
        actual_usd=0.05,
    )
    with patch.object(retire_mod, "resolve_org_bus", return_value=_DirectLedgerOb()):
        rc = retire_mod.cmd_retire(args)

    assert rc == 0
    assert not active_card.exists()
    assert (shifts / "archive" / f"{cid}.json").is_file()
    retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
    prs_mod.flush_deferred_post_retire_tasks(timeout_s=5.0)

    verify_ledger = BudgetLedger(db_path, default_cap_usd=50.0)
    try:
        row = verify_ledger._run_read(
            lambda conn: conn.execute(
                "SELECT state FROM reservations WHERE reservation_id = ?",
                (res_id,),
            ).fetchone()
        )
        assert row is not None
        assert str(row[0]).upper() == "COMMITTED"
    finally:
        verify_ledger.close()
        retire_mod.drain_deferred_retire_sweeps(timeout=5.0)
        prs_mod.flush_deferred_post_retire_tasks(timeout_s=5.0)


def test_live_subprocess_retire_wall_time_under_3s(tmp_path: pathlib.Path) -> None:
    """Measure live subprocess `cmd_retire` wall-time and assert < 3,000ms."""
    ops = tmp_path / ".ops"
    shifts = ops / "shifts"
    cid = "11111111-2222-3333-4444-555555555504"
    _write_active_card(shifts, cid)

    script = (
        "import argparse, json, pathlib, time\n"
        "from unittest.mock import patch\n"
        "import fractalpus.bus.retire as r\n"
        f"root = pathlib.Path({str(tmp_path)!r})\n"
        f"ops = pathlib.Path({str(ops)!r})\n"
        f"shifts = pathlib.Path({str(shifts)!r})\n"
        f"cid = {cid!r}\n"
        "ob = r.resolve_org_bus()\n"
        "args = argparse.Namespace(\n"
        "    conversation_id=cid, slot='', manifest='',\n"
        "    shifts_dir=str(shifts), repo_root=str(root), ops_dir=str(ops),\n"
        "    wave_id='bh18a-live', archive=True, recursive=False,\n"
        "    cascade_active=False, exclude_cid=[], prefix='[SHIFT-ENDED]',\n"
        "    dry_run=False, json=True, verbose=False, no_jev=True,\n"
        "    no_worktree_cleanup=True, rollback_budget=False,\n"
        "    actual_usd=0.01, budget_reservation_id='',\n"
        "    preserve_daemons=True, kill_owned_pids=False,\n"
        "    no_reap_orphans=False, reap_orphans=None, sync_sweeps=False,\n"
        ")\n"
        "def fake_tree(tcid, **kw):\n"
        "    return {'conversation_id': tcid, 'archived': True, 'retired_descendants': [], 'descendant_errors': []}\n"
        "with patch.dict(ob.__dict__, {'retire_conversation_tree': fake_tree}):\n"
        "    t0 = time.perf_counter()\n"
        "    rc = r.cmd_retire(args)\n"
        "    wall_ms = (time.perf_counter() - t0) * 1000.0\n"
        "print('LIVE_WALL_MS=' + str(round(wall_ms, 2)) + ' RC=' + str(rc), flush=True)\n"
        "assert rc == 0\n"
    )
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    env = {**os.environ, "PYTHONPATH": str(repo_root)}
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    total_subproc_ms = (time.perf_counter() - t0) * 1000.0
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"

    lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    retire_json = json.loads(lines[0])
    meta_json = json.loads(proc.stderr.strip().splitlines()[-1])
    assert "phase_timings_ms" in retire_json
    assert "phase_timings_ms" in meta_json
    assert total_subproc_ms < 3000.0, (
        f"LIVE_RETIRE_BH18A_WALL_MS={total_subproc_ms:.1f}ms exceeded 3000ms target"
    )
    print(f"LIVE_RETIRE_BH18A_WALL_MS={total_subproc_ms:.1f}")
    assert crm_mod is not None
