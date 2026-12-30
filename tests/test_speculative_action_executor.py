"""Behavioral tests for SpeculativeActionExecutor and SpeculativeConflictClient."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric
from fractalpus.ghost_hands.speculative_executor import (
    ConflictDecision,
    OptimisticLeaseRequest,
    SpeculativeActionExecutor,
    SpeculativeConflictClient,
)


def _default_native_binary() -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    exe = "speculative_conflict_detector.exe" if os.name == "nt" else "speculative_conflict_detector"
    return repo_root / "native" / "speculative_conflict_detector" / "target" / "release" / exe


def test_prewarm_hit_cuts_latency_and_blocks_focus_steal() -> None:
    """Concurrent speculative bursts: pre-warmed hits beat cold paths, zero focus steal."""
    with (
        SharedWorldStateFabric(prefer_native=False) as fabric,
        SpeculativeActionExecutor(fabric=fabric, prefer_native=False) as executor,
    ):
        surface_state: dict[str, str] = {}
        state_lock = threading.Lock()
        resolve_delay_s = 0.025

        def slow_resolve(surface_id: str, control_key: str) -> dict[str, str]:
            time.sleep(resolve_delay_s)
            return {"surface_id": surface_id, "control_key": control_key, "selector": f"#{control_key}"}

        def fast_resolve(surface_id: str, control_key: str) -> dict[str, str]:
            return {"surface_id": surface_id, "control_key": control_key, "selector": f"#{control_key}"}

        def apply_action(target: dict[str, str]) -> str:
            with state_lock:
                surface_state[target["control_key"]] = target["selector"]
            return f"applied:{target['control_key']}"

        # Cold burst: no pre-warmed entries, every request pays resolve_delay_s
        cold_keys = [f"cold_ctrl_{i}" for i in range(4)]
        with ThreadPoolExecutor(max_workers=4) as pool:
            cold_futures = [
                pool.submit(
                    executor.execute_speculative,
                    OptimisticLeaseRequest(
                        surface_id="desktop_2_uia",
                        control_key=key,
                        agent_id=f"agent-{i}",
                        expected_epoch=0,
                    ),
                    resolve_fn=slow_resolve,
                    action_fn=apply_action,
                )
                for i, key in enumerate(cold_keys)
            ]
            cold_results = [fut.result() for fut in cold_futures]

        assert all(r.ok and r.decision == ConflictDecision.COMMIT for r in cold_results)
        assert all(not r.prewarm_hit for r in cold_results)
        avg_cold_ms = sum(r.latency_ms for r in cold_results) / len(cold_results)

        # Pre-warmed burst: pre-warm target payloads first, then run with slow_resolve
        warm_keys = [f"warm_ctrl_{i}" for i in range(4)]
        for key in warm_keys:
            executor.prewarm_target(
                "desktop_2_uia",
                key,
                resolve_fn=fast_resolve,
                source="burst_prewarm",
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            warm_futures = [
                pool.submit(
                    executor.execute_speculative,
                    OptimisticLeaseRequest(
                        surface_id="desktop_2_uia",
                        control_key=key,
                        agent_id=f"agent-warm-{i}",
                        expected_epoch=0,
                    ),
                    resolve_fn=slow_resolve,
                    action_fn=apply_action,
                )
                for i, key in enumerate(warm_keys)
            ]
            warm_results = [fut.result() for fut in warm_futures]

        assert all(r.ok and r.decision == ConflictDecision.COMMIT for r in warm_results)
        assert all(r.prewarm_hit for r in warm_results)
        avg_warm_ms = sum(r.latency_ms for r in warm_results) / len(warm_results)

        # Pre-warmed hits must skip resolve_delay_s and be measurably faster
        assert avg_warm_ms < avg_cold_ms

        # Zero human focus steal guard: reject allow_focus_steal=True and isolated_surface=False
        steal_res = executor.execute_speculative(
            OptimisticLeaseRequest(
                surface_id="desktop_1_visible",
                control_key="submit_btn",
                agent_id="agent-bad",
                expected_epoch=0,
                allow_focus_steal=True,
            ),
            resolve_fn=fast_resolve,
            action_fn=apply_action,
        )
        assert not steal_res.ok
        assert steal_res.decision == ConflictDecision.ROLLBACK
        assert steal_res.rolled_back is True
        assert steal_res.error == "focus_steal_disallowed"

        non_iso_res = executor.execute_speculative(
            OptimisticLeaseRequest(
                surface_id="desktop_1_visible",
                control_key="submit_btn",
                agent_id="agent-bad-2",
                expected_epoch=0,
                isolated_surface=False,
            ),
            resolve_fn=fast_resolve,
            action_fn=apply_action,
        )
        assert not non_iso_res.ok
        assert non_iso_res.decision == ConflictDecision.ROLLBACK
        assert non_iso_res.error == "non_isolated_surface_disallowed"

        metrics = executor.metrics()
        assert metrics.focus_steal_count == 0
        assert metrics.focus_steal_blocked >= 2
        assert metrics.prewarm_hits >= 4
        assert metrics.prewarm_misses >= 4


def test_overlapping_conflicting_leases_commit_serialize_rollback() -> None:
    """Deterministic COMMIT/SERIALIZE/ROLLBACK with state integrity and cache invalidation."""
    with (
        SharedWorldStateFabric(prefer_native=False) as fabric,
        SpeculativeConflictClient(prefer_native=False) as client,
        SpeculativeActionExecutor(fabric=fabric, conflict_client=client) as executor,
    ):
        surface_id = "smartscript_surface"
        control_key = "invoice_total"
        state = {"value": "100.00"}
        rollback_calls: list[str] = []

        # Seed a pre-warmed entry at epoch 0
        executor.prewarm_target(
            surface_id,
            control_key,
            resolve_fn=lambda s, c: {"surface_id": s, "control_key": c, "value": "100.00"},
        )

        # Agent A acquires lease at epoch 0 -> COMMIT
        req_a = OptimisticLeaseRequest(
            surface_id=surface_id,
            control_key=control_key,
            agent_id="agent-A",
            expected_epoch=0,
            ttl_ms=5000,
        )
        acq_a = client.acquire(req_a)
        assert acq_a.decision == ConflictDecision.COMMIT

        # Agent B tries to acquire same control while A holds it -> SERIALIZE
        req_b = OptimisticLeaseRequest(
            surface_id=surface_id,
            control_key=control_key,
            agent_id="agent-B",
            expected_epoch=0,
            ttl_ms=5000,
        )
        ser_res = executor.execute_speculative(
            req_b,
            resolve_fn=lambda s, c: {"surface_id": s, "control_key": c},
            action_fn=lambda _t: state.update({"value": "CORRUPTED"}),
            max_serialize_retries=1,
            retry_delay_s=0.0,
        )
        assert not ser_res.ok
        assert ser_res.decision == ConflictDecision.SERIALIZE
        assert ser_res.serialized_retries == 1
        assert state["value"] == "100.00"

        # Agent A commits its change -> epoch advances to 1
        state["value"] = "250.00"
        req_a_commit = OptimisticLeaseRequest(
            surface_id=surface_id,
            control_key=control_key,
            agent_id="agent-A",
            expected_epoch=0,
            lease_id=acq_a.lease_id,
        )
        commit_a = client.commit(req_a_commit)
        assert commit_a.decision == ConflictDecision.COMMIT
        assert commit_a.current_epoch == 1

        # Agent C runs with stale expected_epoch=0 -> ROLLBACK, invokes rollback_fn, invalidates cache
        prior_value = state["value"]

        def rollback_handler(_target: object, reason: str) -> None:
            rollback_calls.append(reason)
            state["value"] = prior_value

        stale_req = OptimisticLeaseRequest(
            surface_id=surface_id,
            control_key=control_key,
            agent_id="agent-C",
            expected_epoch=0,
        )
        rb_res = executor.execute_speculative(
            stale_req,
            resolve_fn=lambda s, c: {"surface_id": s, "control_key": c},
            action_fn=lambda _t: state.update({"value": "STALE_WRITE"}),
            rollback_fn=rollback_handler,
        )
        assert not rb_res.ok
        assert rb_res.decision == ConflictDecision.ROLLBACK
        assert rb_res.rolled_back is True
        assert state["value"] == "250.00"
        assert len(rollback_calls) == 1
        assert (surface_id, control_key) not in executor._prewarm_cache


def test_python_parity_fallback_on_missing_env_binary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Missing/invalid FRACTALPUS_SPECULATIVE_CONFLICT_DETECTOR_BIN falls back fail-closed."""
    monkeypatch.setenv(
        "FRACTALPUS_SPECULATIVE_CONFLICT_DETECTOR_BIN",
        str(Path("Z:/nonexistent/speculative_conflict_detector.exe")),
    )
    with SpeculativeConflictClient() as client:
        assert client.used_native is False
        assert client.fallback_reason != ""

        req_a = OptimisticLeaseRequest(
            surface_id="s1",
            control_key="k1",
            agent_id="a1",
            expected_epoch=0,
        )
        req_b = OptimisticLeaseRequest(
            surface_id="s1",
            control_key="k1",
            agent_id="a2",
            expected_epoch=0,
        )

        # COMMIT on acquire
        acq_a = client.acquire(req_a)
        assert acq_a.decision == ConflictDecision.COMMIT
        assert acq_a.used_native is False

        # SERIALIZE on overlapping agent
        chk_b = client.check(req_b)
        assert chk_b.decision == ConflictDecision.SERIALIZE
        assert chk_b.holder_agent_id == "a1"

        # COMMIT advances epoch
        cmt = client.commit(
            OptimisticLeaseRequest(
                surface_id="s1",
                control_key="k1",
                agent_id="a1",
                expected_epoch=0,
                lease_id=acq_a.lease_id,
            )
        )
        assert cmt.decision == ConflictDecision.COMMIT
        assert cmt.current_epoch == 1

        # ROLLBACK on stale epoch
        stale = client.acquire(req_b)
        assert stale.decision == ConflictDecision.ROLLBACK
        assert stale.current_epoch == 1


def test_native_binary_when_compiled(monkeypatch: pytest.MonkeyPatch) -> None:
    """When the compiled native binary exists, verify used_native=True and fast checks."""
    binary = _default_native_binary()
    if not binary.is_file():
        pytest.skip(f"native binary not built at {binary}")

    monkeypatch.delenv("FRACTALPUS_SPECULATIVE_CONFLICT_DETECTOR_BIN", raising=False)
    with SpeculativeConflictClient(binary_path=binary) as client:
        assert client.used_native is True
        assert client.fallback_reason == ""
        client.reset()

        req_a = OptimisticLeaseRequest(
            surface_id="native_s1",
            control_key="native_k1",
            agent_id="native-a1",
            expected_epoch=0,
        )
        acq = client.acquire(req_a)
        assert acq.decision == ConflictDecision.COMMIT
        assert acq.used_native is True
        assert acq.latency_ms < 50.0

        chk_conflict = client.check(
            OptimisticLeaseRequest(
                surface_id="native_s1",
                control_key="native_k1",
                agent_id="native-a2",
                expected_epoch=0,
            )
        )
        assert chk_conflict.decision == ConflictDecision.SERIALIZE

        cmt = client.commit(
            OptimisticLeaseRequest(
                surface_id="native_s1",
                control_key="native_k1",
                agent_id="native-a1",
                expected_epoch=0,
                lease_id=acq.lease_id,
            )
        )
        assert cmt.decision == ConflictDecision.COMMIT
        assert cmt.current_epoch == 1

        stale = client.acquire(
            OptimisticLeaseRequest(
                surface_id="native_s1",
                control_key="native_k1",
                agent_id="native-a2",
                expected_epoch=0,
            )
        )
        assert stale.decision == ConflictDecision.ROLLBACK


def test_transition_prediction_and_fabric_atlas_prewarm() -> None:
    """Transition history predicts next targets and pre-warms them into SharedWorldStateFabric."""
    with (
        SharedWorldStateFabric(prefer_native=False) as fabric,
        SpeculativeActionExecutor(fabric=fabric, prefer_native=False) as executor,
    ):
        # Record repeated UIA/SmartScript transitions
        for _ in range(3):
            executor.record_transition("form_a", "next_btn", "form_b", "confirm_btn")
        for _ in range(1):
            executor.record_transition("form_a", "next_btn", "form_c", "cancel_btn")

        predicted = executor.predict_next_targets("form_a", "next_btn", top_k=2)
        assert predicted == [("form_b", "confirm_btn"), ("form_c", "cancel_btn")]

        resolved_targets: list[tuple[str, str]] = []

        def resolve(surface_id: str, control_key: str) -> dict[str, str]:
            resolved_targets.append((surface_id, control_key))
            return {"surface_id": surface_id, "control_key": control_key, "ready": "true"}

        warmed = executor.prewarm_predicted("form_a", "next_btn", resolve_fn=resolve, top_k=2)
        assert len(warmed) == 2
        assert resolved_targets == [("form_b", "confirm_btn"), ("form_c", "cancel_btn")]

        # Verify subsequent execution on predicted target is a pre-warm hit
        res = executor.execute_speculative(
            OptimisticLeaseRequest(
                surface_id="form_b",
                control_key="confirm_btn",
                agent_id="agent-pred",
                expected_epoch=0,
            ),
            resolve_fn=lambda s, c: (_ for _ in ()).throw(AssertionError("should hit prewarm")),
            action_fn=lambda target: target["ready"],
        )
        assert res.ok
        assert res.prewarm_hit is True
        assert res.result == "true"

        # Invalidating removes pre-warm cache entry cleanly
        removed = executor.invalidate_prewarm("form_c", "cancel_btn")
        assert removed == 1
