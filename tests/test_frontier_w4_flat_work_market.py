"""Hostile red-team behavioral tests for Anti-Fractalpus #1396 Flat Work-Market & Replay Parity."""

from __future__ import annotations

import json
import subprocess
import sys

from fractalpus.frontier.work_market.flat_work_market import (
    ConflictRejected,
    FlatWorkMarket,
    LeaseClaimed,
    LeaseExpired,
    WorkCompleted,
    benchmark_vs_hierarchy,
    globs_overlap,
)
from fractalpus.frontier.work_market.typed_effect_replay import (
    ClockEffect,
    EffectExecutor,
    EffectLogEntry,
    EmitEffect,
    LeaseEffect,
    ReadEffect,
    ReplayState,
    WriteEffect,
    compute_entry_hash,
    verify_replay_parity,
)


def test_overlapping_glob_race_rejects_second_worker_and_preserves_hash_chain() -> None:
    """Two workers racing for overlapping file globs never double-acquire."""
    assert globs_overlap("src/a/*.py", "src/a/foo.py")
    assert globs_overlap("src/**", "src/b/bar.py")
    assert not globs_overlap("src/a/*.py", "src/b/*.py")

    market = FlatWorkMarket(initial_time=10.0)
    market.post_task("task-1", ["src/a/*.py"], value=50.0, cost=5.0)
    market.post_task("task-2", ["src/a/foo.py"], value=40.0, cost=4.0)
    market.post_task("task-3", ["src/b/*.py"], value=30.0, cost=3.0)

    ev_w1 = market.claim_lease(worker_id="worker-1", task_id="task-1", ttl=20.0)
    ev_w2 = market.claim_lease(worker_id="worker-2", task_id="task-2", ttl=20.0)
    ev_w3 = market.claim_lease(worker_id="worker-3", task_id="task-3", ttl=20.0)

    assert isinstance(ev_w1, LeaseClaimed)
    assert isinstance(ev_w2, ConflictRejected)
    assert ev_w2.conflicting_lease_id == ev_w1.lease_id
    assert isinstance(ev_w3, LeaseClaimed)

    chain = market.verify_chain()
    assert chain.valid
    assert chain.event_count == len(market.events)

    # Tampering with an event in the log must fail closed
    tampered = ConflictRejected(
        seq=ev_w2.seq,
        prev_hash=ev_w2.prev_hash,
        event_hash=ev_w2.event_hash,
        task_id=ev_w2.task_id,
        worker_id="attacker",
        requested_globs=ev_w2.requested_globs,
        conflicting_lease_id=ev_w2.conflicting_lease_id,
        conflicting_globs=ev_w2.conflicting_globs,
        reason=ev_w2.reason,
        timestamp=ev_w2.timestamp,
    )
    market._events[ev_w2.seq] = tampered
    bad_chain = market.verify_chain()
    assert not bad_chain.valid
    assert bad_chain.failed_seq == ev_w2.seq


def test_crashed_worker_lease_expires_and_reclaims_deterministically() -> None:
    """Crashed worker lease expires cleanly and is reclaimed with zero lost tasks."""
    def _run_scenario() -> str:
        market = FlatWorkMarket(initial_time=0.0)
        market.post_task("t-alpha", ["pkg/alpha/**"], value=100.0, cost=4.0)
        lease_1 = market.claim_lease(worker_id="worker-crashed", task_id="t-alpha", ttl=15.0)
        assert isinstance(lease_1, LeaseClaimed)

        # Advance clock past TTL -> worker-crashed never completes
        expired_events = market.advance_clock(20.0)
        assert len(expired_events) == 1
        assert isinstance(expired_events[0], LeaseExpired)
        assert expired_events[0].lease_id == lease_1.lease_id

        # Another worker reclaims and completes cleanly
        lease_2 = market.claim_lease(worker_id="worker-healthy", task_id="t-alpha", ttl=15.0)
        assert isinstance(lease_2, LeaseClaimed)
        done = market.complete_work(
            worker_id="worker-healthy",
            lease_id=lease_2.lease_id,
            result_hash="sha256:alpha-done",
        )
        assert isinstance(done, WorkCompleted)
        assert market.verify_chain().valid
        return market.state_hash()

    hash_run_1 = _run_scenario()
    hash_run_2 = _run_scenario()
    assert hash_run_1 == hash_run_2


def test_typed_effect_replay_parity_and_tamper_injection_detection() -> None:
    """Deterministic replay reproduces identical SHA-256 state root and fails closed on tampering."""
    initial = ReplayState(kv_store={"init": "ready"}, clock_ms=1000)
    effects = [
        WriteEffect(key="job:1", value={"status": "leased"}, actor="w1"),
        LeaseEffect(
            action="acquire",
            resource="src/x/*.py",
            holder="w1",
            lease_id="L-1",
            actor="w1",
        ),
        ReadEffect(key="job:1", expected_value={"status": "leased"}, actor="w1"),
        ClockEffect(delta_ms=250, actor="w1"),
        EmitEffect(topic="job.done", payload_data={"job": "1"}, actor="w1"),
        LeaseEffect(
            action="release",
            resource="src/x/*.py",
            holder="w1",
            lease_id="L-1",
            actor="w1",
        ),
    ]
    executor = EffectExecutor()
    live = executor.execute_live(initial, effects)

    # Repeated replays produce identical SHA-256 state root
    rep1 = verify_replay_parity(initial, live.effect_log, live.state_hash)
    rep2 = verify_replay_parity(initial, live.effect_log, live.state_hash)
    assert rep1.parity_ok
    assert rep2.parity_ok
    assert rep1.replay_state_hash == live.state_hash == rep2.replay_state_hash

    # 1. Tampered payload fails closed
    tampered_entry = EffectLogEntry(
        seq=live.effect_log[0].seq,
        prev_hash=live.effect_log[0].prev_hash,
        entry_hash=live.effect_log[0].entry_hash,
        effect_type=live.effect_log[0].effect_type,
        payload={"key": "job:1", "value": {"status": "forged"}, "actor": "w1"},
    )
    tamper_res = verify_replay_parity(
        initial,
        (tampered_entry, *live.effect_log[1:]),
        live.state_hash,
    )
    assert not tamper_res.parity_ok

    # 2. Non-deterministic ReadEffect drift fails closed
    drifted_initial = ReplayState(kv_store={"init": "ready", "job:1": {"status": "other"}}, clock_ms=1000)
    # Remove the initial write and re-chain read so read observes wrong state
    read_payload = dict(live.effect_log[2].payload)
    read_hash = compute_entry_hash(0, "0" * 64, "read", read_payload)
    read_only_entry = EffectLogEntry(
        seq=0,
        prev_hash="0" * 64,
        entry_hash=read_hash,
        effect_type="read",
        payload=read_payload,
    )
    drift_res = verify_replay_parity(drifted_initial, (read_only_entry,), live.state_hash)
    assert not drift_res.parity_ok
    assert any("read_observation_mismatch" in v for v in drift_res.violations)

    # 3. Unauthorized side-effect injection fails closed
    unauth_payload = {"cmd": "echo pwned"}
    unauth_hash = compute_entry_hash(
        len(live.effect_log),
        live.effect_log[-1].entry_hash,
        "network_call",
        unauth_payload,
    )
    unauth_entry = EffectLogEntry(
        seq=len(live.effect_log),
        prev_hash=live.effect_log[-1].entry_hash,
        entry_hash=unauth_hash,
        effect_type="network_call",
        payload=unauth_payload,
    )
    unauth_res = verify_replay_parity(
        initial,
        (*live.effect_log, unauth_entry),
        live.state_hash,
    )
    assert not unauth_res.parity_ok
    assert any("unauthorized_effect_type" in v for v in unauth_res.violations)


def test_benchmark_vs_hierarchy_honest_tradeoffs() -> None:
    """Flat Work-Market wins disjoint pools; Hierarchical L0->L3 wins coupled shared-glob DAGs."""
    bench = benchmark_vs_hierarchy(worker_count=4)
    data = bench.to_dict()
    assert {"disjoint", "coupled", "flat_wins_disjoint", "hierarchy_wins_coupled"} <= set(data.keys())
    assert bench.flat_wins_disjoint
    assert bench.hierarchy_wins_coupled
    assert bench.disjoint.flat_dispatch_overhead_ms < bench.disjoint.hierarchy_dispatch_overhead_ms
    assert bench.coupled.flat_conflicts > 0
    assert bench.coupled.hierarchy_conflicts == 0


def test_cli_verify_and_long_inline_input_json() -> None:
    """Live CLI verify exits 0 and simulate/replay-verify handle >300-char inline --input-json."""
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-work-market",
            "verify",
            "--json",
            "--fail-on-violation",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    parsed = json.loads(proc.stdout)
    assert parsed["ok"] is True
    assert {"checks", "benchmark"} <= set(parsed.keys())

    # >300-char inline JSON must not trigger Linux ENAMETOOLONG
    long_payload = json.dumps(
        {
            "workers": ["w1", "w2", "w3", "w4"],
            "tasks": [
                {
                    "task_id": f"inline-long-task-{i:02d}",
                    "globs": [f"packages/service_{i:02d}/module_{i:02d}.py"],
                    "value": 10.0 + i,
                    "cost": 2.0,
                }
                for i in range(8)
            ],
        }
    )
    assert len(long_payload) > 300
    sim_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "frontier-work-market",
            "simulate",
            "--input-json",
            long_payload,
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sim_proc.returncode == 0, f"stderr={sim_proc.stderr}\nstdout={sim_proc.stdout}"
    sim_parsed = json.loads(sim_proc.stdout)
    assert sim_parsed["ok"] is True
    assert sim_parsed["cleared_count"] == 4
