"""Cellular CLI command: ``fractalpus frontier-work-market``.

Provides lazy-loaded CLI access to the Anti-Fractalpus #1396 Flat Event-Sourced
Work-Market Pilot & Typed-Effect Replay Parity Harness:
- ``fractalpus.frontier.work_market.flat_work_market``
- ``fractalpus.frontier.work_market.typed_effect_replay``
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _load_input_json(raw: str | None) -> dict[str, Any]:
    """Load inline JSON or JSON file path safely across OSes (guards Linux ENAMETOOLONG)."""
    if not raw:
        return {}
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return {"items": parsed}
        return parsed
    try:
        path = Path(raw)
        if path.is_file():
            parsed = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(parsed, dict):
                return {"items": parsed}
            return parsed
    except OSError:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return {"items": parsed}
        return parsed
    raise FileNotFoundError(f"Input JSON file not found: {raw}")


def _lazy_import() -> tuple[Any, Any]:
    from fractalpus.frontier.work_market import flat_work_market, typed_effect_replay

    return flat_work_market, typed_effect_replay


def _run_simulate(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    market_mod, _ = _lazy_import()
    cfg = _load_input_json(getattr(args, "input_json", None))

    market = market_mod.FlatWorkMarket(initial_time=float(cfg.get("initial_time", 0.0)))
    tasks = cfg.get("tasks") or [
        {"task_id": "t1", "globs": ["src/a/*.py"], "value": 30.0, "cost": 3.0},
        {"task_id": "t2", "globs": ["src/b/*.py"], "value": 20.0, "cost": 4.0},
    ]
    for task in tasks:
        market.post_task(
            task_id=str(task["task_id"]),
            globs=list(task["globs"]),
            value=float(task["value"]),
            cost=float(task["cost"]),
            dependencies=list(task.get("dependencies", ())),
        )
    workers = cfg.get("workers") or ["worker-1", "worker-2"]
    ttl = float(cfg.get("ttl", 30.0))
    auction_results = market.clear_auction(workers, ttl=ttl)
    chain = market.verify_chain()
    payload = {
        "ok": chain.valid,
        "command": "simulate",
        "cleared_count": len(auction_results),
        "events": [ev.to_dict() for ev in market.events],
        "chain": chain.to_dict(),
        "state_hash": market.state_hash(),
    }
    _emit(payload, as_json=as_json)
    return 0 if chain.valid else 1


def _run_replay_verify(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    _, replay_mod = _lazy_import()
    cfg = _load_input_json(getattr(args, "input_json", None))

    initial_raw = cfg.get("initial_state") or {}
    initial_state = replay_mod.ReplayState(
        kv_store=dict(initial_raw.get("kv_store", {})),
        active_leases=dict(initial_raw.get("active_leases", {})),
        emitted_events=list(initial_raw.get("emitted_events", [])),
        clock_ms=int(initial_raw.get("clock_ms", 0)),
    )
    if "effect_log" in cfg and "expected_state_hash" in cfg:
        entries = [replay_mod.EffectLogEntry.from_dict(e) for e in cfg["effect_log"]]
        parity = replay_mod.verify_replay_parity(
            initial_state=initial_state,
            effect_log=entries,
            expected_state_hash=str(cfg["expected_state_hash"]),
        )
    else:
        executor = replay_mod.EffectExecutor()
        effects = [
            replay_mod.WriteEffect(key="task:1", value="open", actor="market"),
            replay_mod.LeaseEffect(
                action="acquire",
                resource="src/a/*.py",
                holder="worker-1",
                lease_id="lease-1",
                actor="worker-1",
            ),
            replay_mod.ClockEffect(delta_ms=150, actor="clock"),
            replay_mod.ReadEffect(key="task:1", expected_value="open", actor="worker-1"),
            replay_mod.WriteEffect(key="task:1", value="done", actor="worker-1"),
            replay_mod.EmitEffect(
                topic="work.completed",
                payload_data={"task_id": "1"},
                actor="worker-1",
            ),
            replay_mod.LeaseEffect(
                action="release",
                resource="src/a/*.py",
                holder="worker-1",
                lease_id="lease-1",
                actor="worker-1",
            ),
        ]
        live = executor.execute_live(initial_state, effects)
        parity = replay_mod.verify_replay_parity(
            initial_state=initial_state,
            effect_log=live.effect_log,
            expected_state_hash=live.state_hash,
        )

    payload = {
        "ok": parity.parity_ok,
        "command": "replay-verify",
        **parity.to_dict(),
    }
    _emit(payload, as_json=as_json)
    return 0 if parity.parity_ok else 1


def _run_benchmark(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    market_mod, _ = _lazy_import()
    cfg = _load_input_json(getattr(args, "input_json", None))

    res = market_mod.benchmark_vs_hierarchy(
        disjoint_tasks=cfg.get("disjoint_tasks"),
        coupled_tasks=cfg.get("coupled_tasks"),
        worker_count=int(cfg.get("worker_count", 4)),
    )
    payload = {
        "ok": True,
        "command": "benchmark-vs-hierarchy",
        **res.to_dict(),
    }
    _emit(payload, as_json=as_json)
    return 0


def _run_verify(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    market_mod, replay_mod = _lazy_import()

    checks: dict[str, bool] = {}

    # 1. Race conflict rejection & hash chain integrity
    m_race = market_mod.FlatWorkMarket(initial_time=0.0)
    m_race.post_task("t-a", ["src/core/*.py"], value=40.0, cost=2.0)
    m_race.post_task("t-b", ["src/core/engine.py"], value=30.0, cost=2.0)
    ev1 = m_race.claim_lease("worker-1", "t-a", ttl=30.0)
    ev2 = m_race.claim_lease("worker-2", "t-b", ttl=30.0)
    checks["race_conflict_rejected"] = (
        isinstance(ev1, market_mod.LeaseClaimed)
        and isinstance(ev2, market_mod.ConflictRejected)
        and m_race.verify_chain().valid
    )

    # 2. Stale lease expiry reclamation
    expired = m_race.advance_clock(35.0)
    reclaimed = m_race.claim_lease("worker-2", "t-a", ttl=30.0)
    completed = m_race.complete_work("worker-2", reclaimed.lease_id, "sha256:ok")
    checks["lease_expiry_reclamation"] = (
        len(expired) == 1
        and isinstance(reclaimed, market_mod.LeaseClaimed)
        and isinstance(completed, market_mod.WorkCompleted)
        and m_race.verify_chain().valid
    )

    # 3. Typed-effect deterministic replay parity + tamper & unauthorized injection detection
    init_state = replay_mod.ReplayState(kv_store={"seed": 1}, clock_ms=100)
    executor = replay_mod.EffectExecutor()
    live = executor.execute_live(
        init_state,
        [
            replay_mod.WriteEffect(key="k", value="v1", actor="w1"),
            replay_mod.ReadEffect(key="k", expected_value="v1", actor="w1"),
            replay_mod.ClockEffect(delta_ms=50, actor="w1"),
        ],
    )
    ok_parity = replay_mod.verify_replay_parity(init_state, live.effect_log, live.state_hash)
    tampered_entry = replay_mod.EffectLogEntry(
        seq=live.effect_log[0].seq,
        prev_hash=live.effect_log[0].prev_hash,
        entry_hash=live.effect_log[0].entry_hash,
        effect_type=live.effect_log[0].effect_type,
        payload={"key": "k", "value": "tampered", "actor": "w1"},
    )
    tamper_res = replay_mod.verify_replay_parity(
        init_state,
        (tampered_entry, *live.effect_log[1:]),
        live.state_hash,
    )
    unauth_hash = replay_mod.compute_entry_hash(
        len(live.effect_log),
        live.effect_log[-1].entry_hash,
        "shell_exec",
        {"cmd": "whoami"},
    )
    unauth_entry = replay_mod.EffectLogEntry(
        seq=len(live.effect_log),
        prev_hash=live.effect_log[-1].entry_hash,
        entry_hash=unauth_hash,
        effect_type="shell_exec",
        payload={"cmd": "whoami"},
    )
    unauth_res = replay_mod.verify_replay_parity(
        init_state,
        (*live.effect_log, unauth_entry),
        live.state_hash,
    )
    checks["replay_parity_and_tamper_detection"] = (
        ok_parity.parity_ok and not tamper_res.parity_ok and not unauth_res.parity_ok
    )

    # 4. Head-to-head benchmark honesty
    bench = market_mod.benchmark_vs_hierarchy()
    checks["benchmark_honesty"] = bench.flat_wins_disjoint and bench.hierarchy_wins_coupled

    all_passed = all(checks.values())
    payload = {
        "ok": all_passed,
        "command": "verify",
        "checks": checks,
        "benchmark": bench.to_dict(),
    }
    _emit(payload, as_json=as_json)
    if not all_passed and fail_on_violation:
        return 1
    return 0 if all_passed else 1


def cmd_frontier_work_market(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "fwm_cmd", None)
    try:
        if subcmd == "simulate":
            return _run_simulate(args)
        if subcmd == "replay-verify":
            return _run_replay_verify(args)
        if subcmd == "benchmark-vs-hierarchy":
            return _run_benchmark(args)
        if subcmd == "verify":
            return _run_verify(args)
        print("Usage: fractalpus frontier-work-market {simulate,replay-verify,benchmark-vs-hierarchy,verify}", file=sys.stderr)
        return 2
    except (ValueError, KeyError, LookupError, PermissionError, OSError, json.JSONDecodeError) as exc:
        _emit({"ok": False, "error": str(exc), "error_type": type(exc).__name__}, as_json=bool(getattr(args, "json", False)))
        return 1


def register_parser(subparsers: argparse._SubParsersAction[Any]) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-work-market",
        help="Anti-Fractalpus #1396 Flat Event-Sourced Work-Market & Typed-Effect Replay Parity",
    )
    sub = p_root.add_subparsers(dest="fwm_cmd", metavar="SUBCOMMAND")

    p_sim = sub.add_parser("simulate", help="Simulate flat work-market auction clearing.")
    p_sim.add_argument("--input-json", default=None, help="Inline JSON or path to JSON config.")
    p_sim.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_sim.set_defaults(func=cmd_frontier_work_market, fwm_cmd="simulate")

    p_rep = sub.add_parser("replay-verify", help="Verify typed-effect deterministic replay parity.")
    p_rep.add_argument("--input-json", default=None, help="Inline JSON or path to JSON payload.")
    p_rep.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_rep.set_defaults(func=cmd_frontier_work_market, fwm_cmd="replay-verify")

    p_bench = sub.add_parser(
        "benchmark-vs-hierarchy",
        help="Run head-to-head Flat Work-Market vs Hierarchical L0->L3 benchmark.",
    )
    p_bench.add_argument("--input-json", default=None, help="Inline JSON or path to JSON config.")
    p_bench.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_bench.set_defaults(func=cmd_frontier_work_market, fwm_cmd="benchmark-vs-hierarchy")

    p_ver = sub.add_parser("verify", help="Run full end-to-end self-verification suite.")
    p_ver.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 1 if any verification check fails.",
    )
    p_ver.add_argument("--json", action="store_true", help="Emit formatted JSON output.")
    p_ver.set_defaults(func=cmd_frontier_work_market, fwm_cmd="verify")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-work-market",
    help="Anti-Fractalpus #1396 Flat Event-Sourced Work-Market & Typed-Effect Replay Parity",
    register_parser=register_parser,
    handler=cmd_frontier_work_market,
    group="frontier",
)
