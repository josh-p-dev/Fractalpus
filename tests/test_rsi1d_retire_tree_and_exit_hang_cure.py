"""Adversarial falsification tests for RSI-1D (#9658): --no-recursive fast-path & non-blocking exit."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch

import fractalpus.bus.retire as retire_mod


def _make_retire_args(
    *,
    cid: str,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path,
    recursive: bool = False,
    sync_sweeps: bool = False,
    archive: bool = True,
) -> argparse.Namespace:
    return argparse.Namespace(
        conversation_id=cid,
        positional_cids=[],
        cids=None,
        slot="",
        manifest="",
        shifts_dir=str(ops_dir / "shifts"),
        repo_root=str(repo_root),
        ops_dir=str(ops_dir),
        wave_id="wave-rsi1d",
        archive=archive,
        recursive=recursive,
        cascade_active=False,
        exclude_cid=[],
        prefix="[SHIFT-ENDED]",
        dry_run=False,
        json=True,
        verbose=False,
        no_jev=True,
        no_worktree_cleanup=True,
        no_reap_orphans=True,
        reap_orphans=False,
        preserve_daemons=True,
        kill_owned_pids=False,
        sync_sweeps=sync_sweeps,
        rollback_budget=False,
        actual_usd=None,
        budget_reservation_id="",
        handoff="",
        message="",
    )


def test_slow_deferred_sweep_cannot_delay_cli_exit() -> None:
    """A sleeping deferred sweep (time.sleep(10)) MUST NOT stall subprocess exit past 500ms."""
    code = (
        "import pathlib, tempfile, time\n"
        "import fractalpus.bus.retire as r\n"
        "def _slow(ops_dir):\n"
        "    time.sleep(10)\n"
        "    return {'x': 1.0}\n"
        "with tempfile.TemporaryDirectory() as td:\n"
        "    root = pathlib.Path(td)\n"
        "    ops = root / '.ops'\n"
        "    ops.mkdir()\n"
        "    r.schedule_deferred_retire_sweeps(\n"
        "        repo_root=root, ops_dir=ops, retired_cids=['c1'],\n"
        "        load_prior_costs_fn=_slow, defer_prior_costs=True, defer_reap_expired=False,\n"
        "    )\n"
        "print('JSON_DONE', flush=True)\n"
    )
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline()
    t_json_done = time.perf_counter()
    proc.wait(timeout=10.0)
    post_json_exit_ms = (time.perf_counter() - t_json_done) * 1000.0
    total_ms = (time.perf_counter() - t0) * 1000.0
    stderr = proc.stderr.read() if proc.stderr is not None else ""
    assert proc.returncode == 0, stderr
    assert "JSON_DONE" in line
    assert post_json_exit_ms < 500.0, (
        f"subprocess stalled {post_json_exit_ms:.1f}ms after JSON_DONE (total={total_ms:.1f}ms)"
    )


def test_deferred_sweep_prior_costs_import_error_does_not_log_degraded(
    tmp_path: pathlib.Path,
) -> None:
    """ImportError in prior_costs loader is captured cleanly without noisy degraded-organ spam."""
    ops = tmp_path / ".ops"
    ops.mkdir()

    def _boom(_ops: pathlib.Path) -> dict[str, float]:
        raise ImportError("cannot import name 'normalize_complexity_bucket'")

    with patch.object(retire_mod, "_log_degraded_hook") as mock_log:
        res = retire_mod.run_deferred_retire_sweeps(
            repo_root=tmp_path,
            ops_dir=ops,
            retired_cids=["cid-1"],
            load_prior_costs_fn=_boom,
            defer_prior_costs=True,
            defer_reap_expired=False,
        )
    assert res["ok"] is False
    assert any("ImportError" in e for e in res["errors"])
    mock_log.assert_not_called()


def test_sync_sweeps_runs_synchronously_when_requested(tmp_path: pathlib.Path) -> None:
    """--sync-sweeps (context.sync_sweeps=True) executes run_post_retire_hooks synchronously."""
    ops = tmp_path / ".ops"
    (ops / "shifts" / "active").mkdir(parents=True)
    cid = "00000000-0000-0000-0000-000000000099"
    (ops / "shifts" / "active" / f"{cid}.json").write_text(
        json.dumps({"conversation_id": cid, "level": "L2", "status": "active", "slot": "s99"}),
        encoding="utf-8",
    )

    called: dict[str, object] = {}

    def _fake_sync_hooks(**kwargs: object) -> dict[str, object]:
        called["kwargs"] = kwargs
        return {"ok": True, "budget_settled": []}

    with (
        patch.object(retire_mod, "run_post_retire_hooks", side_effect=_fake_sync_hooks),
        patch.object(retire_mod, "_record_closed_loop_retire_outcomes", return_value={"ok": True}),
    ):
        res = retire_mod._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops,
            retired_cids=[cid],
            context={"sync_sweeps": True},
        )
    assert res.get("deferred_sweeps") is False
    assert "kwargs" in called


def test_no_recursive_not_overridden_and_fast_paths_single_cid(
    tmp_path: pathlib.Path,
) -> None:
    """Explicit --no-recursive on an L2 card MUST stay non-recursive and skip retire_conversation_tree."""
    ops = tmp_path / ".ops"
    active = ops / "shifts" / "active"
    active.mkdir(parents=True)
    target = "00000000-0000-0000-0000-000000000001"
    for i in range(500):
        cid = f"00000000-0000-0000-0000-{i:012d}"
        (active / f"{cid}.json").write_text(
            json.dumps({"conversation_id": cid, "level": "L2", "status": "active", "slot": f"s{i}"}),
            encoding="utf-8",
        )

    tree_called = False

    def _forbidden_tree(*_args: object, **_kwargs: object) -> dict[str, object]:
        nonlocal tree_called
        tree_called = True
        raise AssertionError("retire_conversation_tree MUST NOT be called when --no-recursive")

    fake_ob = SimpleNamespace(
        retire_conversation_tree=_forbidden_tree,
        _warn_non_uuid_cid=lambda *_a, **_kw: None,
        _load_shift_cards_map=lambda *_a, **_kw: {},
        _safe_dict=lambda v: v if isinstance(v, dict) else {},
        _make_stigmergic_bridge=lambda *_a, **_kw: None,
        _is_budget_or_leakage_error=lambda _e: False,
        _best_effort_reap_orphans=lambda *_a, **_kw: None,
        _rsi_on_retire_closeout=None,
        pcp_engine=SimpleNamespace(resolve_shifts_dir=lambda ws_root, explicit_shifts_dir=None: ops / "shifts"),
        call_cs=lambda *_a, **_kw: {"ok": True},
    )

    fast_calls: list[str] = []

    def _fake_fast(cid: str, **_kwargs: object) -> dict[str, object]:
        fast_calls.append(cid)
        return {"conversation_id": cid, "archived": True, "ok": True, "retired_descendants": []}

    args = _make_retire_args(cid=target, repo_root=tmp_path, ops_dir=ops, recursive=False)
    t0 = time.perf_counter()
    with (
        patch.object(retire_mod, "resolve_org_bus", return_value=fake_ob),
        patch.object(retire_mod, "_fast_retire_conversation_impl", side_effect=_fake_fast),
        patch.object(retire_mod, "run_cmd_retire", wraps=retire_mod.run_cmd_retire),
    ):
        rc = retire_mod.cmd_retire(args)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert rc == 0
    assert args.recursive is False
    assert tree_called is False
    assert fast_calls == [target]
    assert elapsed_ms < 3000.0, f"--no-recursive took {elapsed_ms:.1f}ms on 500 cards"
