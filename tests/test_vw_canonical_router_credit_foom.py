"""VW-2 (#7074): Behavioral tests for O(1) incremental decision ledger,
intervention credit caching, and canonical router Triad S0/S1/S2 metrics.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from fractalpus.routing.canonical_router import (
    MODEL_SLUG_DEEPSEEK_FLOOR,
    CanonicalRouteRequest,
    build_default_router,
)
from fractalpus.routing.decision_ledger import (
    _LEDGER_CACHE,
    join_decision_ledger,
    record_decision_contract,
    record_decision_effect,
    reset_decision_ledger_cache,
)
from fractalpus.routing.intervention_credit import (
    WarningTrustState,
    load_escalations_incremental,
    load_trust_store,
    reset_intervention_credit_caches,
    save_trust_store,
)
from fractalpus.routing.subscription_arbitrage import (
    ArbitrageTaskSignal,
    SubstrateCapacitySignal,
)


def _seed_ledger(ledger: Path, count: int) -> None:
    for idx in range(count):
        did = f"d-{idx}"
        record_decision_contract(
            decision_id=did,
            race_key="rk",
            arm_id="arm-a",
            ledger_path=ledger,
        )
        record_decision_effect(
            decision_id=did,
            ci_passed=True,
            latency_ms=10.0,
            token_cost_usd=0.001,
            ledger_path=ledger,
        )


def test_decision_ledger_incremental_and_cached_reads(tmp_path: Path) -> None:
    ledger = tmp_path / "decision_ledger.jsonl"
    reset_decision_ledger_cache(ledger)
    _seed_ledger(ledger, 200)

    # First read: full scan
    t0 = time.perf_counter()
    first = join_decision_ledger(ledger_path=ledger)
    full_ms = (time.perf_counter() - t0) * 1000.0
    assert first["contracts_count"] == 200
    assert first["effects_count"] == 200
    assert first["joined_count"] == 200
    key = str(ledger.resolve(strict=False))
    assert _LEDGER_CACHE[key].last_read_mode == "full"

    # Unchanged second read: O(1) cached hit
    t1 = time.perf_counter()
    second = join_decision_ledger(ledger_path=ledger)
    cached_ms = (time.perf_counter() - t1) * 1000.0
    assert second["joined_count"] == 200
    assert _LEDGER_CACHE[key].last_read_mode == "cached"
    assert cached_ms <= full_ms + 5.0

    # Append 1 new contract + effect: incremental read only
    record_decision_contract(decision_id="d-new", race_key="rk", arm_id="arm-b", ledger_path=ledger)
    record_decision_effect(decision_id="d-new", ci_passed=True, ledger_path=ledger)
    third = join_decision_ledger(ledger_path=ledger)
    assert third["contracts_count"] == 201
    assert third["effects_count"] == 201
    assert third["joined_count"] == 201
    assert _LEDGER_CACHE[key].last_read_mode == "incremental"


def test_decision_ledger_truncation_and_rotation_reset(tmp_path: Path) -> None:
    ledger = tmp_path / "decision_ledger.jsonl"
    reset_decision_ledger_cache(ledger)
    _seed_ledger(ledger, 25)
    assert join_decision_ledger(ledger_path=ledger)["joined_count"] == 25

    # Truncate and write only 2 fresh records
    ledger.write_text("", encoding="utf-8")
    _seed_ledger(ledger, 2)
    after_truncate = join_decision_ledger(ledger_path=ledger)
    assert after_truncate["contracts_count"] == 2
    assert after_truncate["effects_count"] == 2
    assert after_truncate["joined_count"] == 2

    # Missing file clears cache cleanly
    ledger.unlink()
    after_delete = join_decision_ledger(ledger_path=ledger)
    assert after_delete["contracts_count"] == 0
    assert after_delete["joined_count"] == 0


def test_intervention_credit_trust_store_cache_and_escalations_incremental(tmp_path: Path) -> None:
    reset_intervention_credit_caches()
    trust_path = tmp_path / "trust_state.json"
    state = WarningTrustState(warning_id="scar-1", trust_weight=1.5, risk_priority=2.0)
    save_trust_store({"scar-1": state}, state_path=trust_path)

    loaded1 = load_trust_store(state_path=trust_path)
    loaded2 = load_trust_store(state_path=trust_path)
    assert loaded1["scar-1"].trust_weight == 1.5
    assert loaded2["scar-1"].trust_weight == 1.5
    # Mutating caller dict must not corrupt internal cache
    loaded1.pop("scar-1")
    assert "scar-1" in load_trust_store(state_path=trust_path)

    esc_path = tmp_path / "escalations.jsonl"
    with esc_path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": 1, "kind": "unheeded"}) + "\n")
    assert len(load_escalations_incremental(path=esc_path)) == 1
    assert len(load_escalations_incremental(path=esc_path)) == 1

    # Append a second record
    with esc_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": 2, "kind": "prevented"}) + "\n")
    assert [r["id"] for r in load_escalations_incremental(path=esc_path)] == [1, 2]

    # Truncate and replace
    with esc_path.open("w", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": 99, "kind": "rotated"}) + "\n")
    assert [r["id"] for r in load_escalations_incremental(path=esc_path)] == [99]


class _GoodAdvisor:
    def score_substrates(self, task: object, capacities: object) -> dict[str, float]:
        return {"sub-a": 0.95}


class _EmptyAdvisor:
    def score_substrates(self, task: object, capacities: object) -> None:
        return None


def test_canonical_router_triad_metrics_and_slug() -> None:
    assert "deepseek" in MODEL_SLUG_DEEPSEEK_FLOOR
    caps = [
        SubstrateCapacitySignal(
            substrate_id="sub-a",
            pricing_tier="subscription",
            quota_headroom_ratio=0.9,
        )
    ]
    task = ArbitrageTaskSignal(
        task_id="t-1",
        semantic_class="builder",
        complexity_bucket="medium",
        repo_stack="python",
    )

    router = build_default_router(s1_advisor=_GoodAdvisor())
    res = router.route(CanonicalRouteRequest(task=task, capacities=caps, level="L3", role="builder"))
    assert "S0" in res.layers_engaged
    assert "S2" in res.layers_engaged
    metrics = router.routing_metrics()
    assert metrics["total"] == 1
    assert metrics["s0"] == 1
    assert metrics["s2"] == 1
    assert metrics["s1"] == 1
    assert metrics["fallback"] == 0
    assert metrics["fallback_ratio"] == 0.0

    # Fallback advisor increments fallback metric cleanly
    fallback_router = build_default_router(s1_advisor=_EmptyAdvisor())
    fallback_router.route(
        CanonicalRouteRequest(task=task, capacities=caps, level="L3", role="builder")
    )
    fb_metrics = fallback_router.routing_metrics()
    assert fb_metrics["total"] == 1
    assert fb_metrics["fallback"] == 1
    assert fb_metrics["fallback_ratio"] == 1.0
