"""Behavioral tests for Hybrid ``smartscript.v2`` DAG execution, breakers, and composition."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

import pytest

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import InputParamSpec, TraceAbortTracker, _sha256_hex
from fractalpus.smartscripts.breakers import check_g4_author_loop
from fractalpus.smartscripts.dag import (
    lift_plan,
    resolve_adaptive_concurrency,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.dag_executor import (
    BreakerTrippedError,
    HybridDagExecutor,
    SmartScriptDagReceipt,
    TierBBlockedError,
    compute_execution_waves,
)
from fractalpus.smartscripts.subplaybook import (
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookContractError,
    SubPlaybookCycleError,
    SubPlaybookReceipt,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    PlaybookIntegrityError,
    SubPlaybookAnchor,
)


# ---------------------------------------------------------------------------
# 1. Multi-wave parallel smartscript.v2 DAG execution
# ---------------------------------------------------------------------------


def test_multi_wave_parallel_det_branch_map_try_fallback() -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "multi-wave-behavioral",
            "nodes": [
                {"id": "det_a", "kind": "det", "depends_on": [], "spec": {"callable": "fn_a"}},
                {"id": "det_b", "kind": "det", "depends_on": [], "spec": {"callable": "fn_b"}},
                {
                    "id": "router",
                    "kind": "branch",
                    "depends_on": ["det_a", "det_b"],
                    "spec": {
                        "condition": "route_key",
                        "routes": {"left": "target_left", "right": "target_right"},
                    },
                },
                {
                    "id": "target_left",
                    "kind": "det",
                    "depends_on": ["router"],
                    "spec": {"callable": "left_fn"},
                },
                {
                    "id": "target_right",
                    "kind": "det",
                    "depends_on": ["router"],
                    "spec": {"callable": "right_fn"},
                },
                {
                    "id": "mapper",
                    "kind": "map",
                    "depends_on": ["det_a"],
                    "spec": {"items_key": "numbers", "callable": "double"},
                },
                {
                    "id": "resilient",
                    "kind": "try_fallback",
                    "depends_on": ["det_b"],
                    "spec": {"primary": "boom", "fallback": "recover"},
                },
            ],
        }
    )

    waves = compute_execution_waves(plan)
    assert len(waves) >= 3
    assert {n.id for n in waves[0]} == {"det_a", "det_b"}

    def _boom() -> Any:
        raise RuntimeError("primary failed")

    executor = HybridDagExecutor(
        callables={
            "fn_a": lambda: {"v": 1},
            "fn_b": lambda: {"v": 2},
            "left_fn": lambda: {"side": "left"},
            "right_fn": lambda: {"side": "right"},
            "double": lambda x: x * 2,
            "boom": _boom,
            "recover": lambda: "recovered",
        }
    )
    receipt = executor.execute(plan, context={"route_key": "left", "numbers": [2, 3, 5]})

    assert receipt.status == "ok"
    assert receipt.wave_count == len(waves)
    assert receipt.adaptive_concurrency["effective_concurrency"] >= 1
    assert receipt.total_tokens_used == 0
    assert receipt.total_estimated_cost_usd == 0.0

    by_id = {r.node_id: r for r in receipt.node_receipts}
    for det_id in ("det_a", "det_b", "target_left"):
        assert by_id[det_id].status == "ok"
        assert by_id[det_id].tokens_used == 0
        assert by_id[det_id].estimated_cost_usd == 0.0

    assert by_id["target_right"].status == "skipped"
    assert by_id["mapper"].output["items"] == [4, 6, 10]
    assert by_id["resilient"].output["branch"] == "fallback"
    assert by_id["resilient"].output["value"] == "recovered"

    live_conc = resolve_adaptive_concurrency(requested=None)
    assert live_conc["effective_concurrency"] >= 1
    assert live_conc["adaptive"] is True


# ---------------------------------------------------------------------------
# 2. G1–G6 hard breaker trips & fail-closed gates
# ---------------------------------------------------------------------------


def test_g1_missing_worktree_trips_preflight(tmp_path: Path) -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "g1-missing-wt",
            "nodes": [{"id": "n1", "kind": "det", "depends_on": [], "spec": {"ref": "noop"}}],
        }
    )
    executor = HybridDagExecutor(worktree_path=tmp_path / "missing-worktree")
    receipt = executor.execute(plan)
    assert receipt.status == "blocked"
    assert any(b["breaker"] == "G1" and b["status"] == "TRIP" for b in receipt.breaker_results)


def test_tier_b_force_push_blocked_and_raises_when_enabled() -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "tier-b-block",
            "nodes": [
                {
                    "id": "danger",
                    "kind": "det",
                    "depends_on": [],
                    "spec": {"command": "git push --force origin main"},
                }
            ],
        }
    )
    soft = HybridDagExecutor(raise_on_block=False).execute(plan)
    assert soft.status == "blocked"
    assert soft.node_receipts[0].status == "blocked"

    with pytest.raises(TierBBlockedError):
        HybridDagExecutor(raise_on_block=True).execute(plan)


def test_g2_retry_cause_loop_trips() -> None:
    tracker = TraceAbortTracker()
    for _ in range(5):
        tracker.record_abort()

    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "g2-loop",
            "nodes": [
                {
                    "id": "n1",
                    "kind": "det",
                    "depends_on": [],
                    "spec": {"ref": "noop", "cause_signature": "same-cause"},
                }
            ],
        }
    )
    receipt = HybridDagExecutor(
        tracker=tracker,
        cause_counts={"same-cause": 5},
        max_same_cause=2,
    ).execute(plan)
    assert receipt.status == "blocked"
    assert any(b["breaker"] == "G2" and b["status"] == "TRIP" for b in receipt.breaker_results)


def test_g4_already_satisfied_emits_verified_noop_and_repeated_hashes_trip() -> None:
    noop_plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "g4-noop",
            "nodes": [
                {
                    "id": "noop_node",
                    "kind": "det",
                    "depends_on": [],
                    "spec": {"ref": "noop", "already_satisfied": True},
                }
            ],
        }
    )
    noop_receipt = HybridDagExecutor().execute(noop_plan)
    assert noop_receipt.status == "ok"
    assert noop_receipt.node_receipts[0].status == "verified_noop"

    g4_trip = check_g4_author_loop(diff_hashes=("abc", "abc", "abc"), max_repeats=2)
    assert g4_trip.status == "TRIP"


def test_g6_protected_branch_and_invalid_payload_trip() -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "g6-gate",
            "nodes": [{"id": "n1", "kind": "det", "depends_on": [], "spec": {"ref": "noop"}}],
        }
    )
    receipt = HybridDagExecutor(
        branch_name="main",
        disallowed_branches=("main", "master"),
        raw_payload="{invalid-json",
    ).execute(plan)
    assert receipt.status == "blocked"
    assert any(b["breaker"] == "G6" and b["status"] == "TRIP" for b in receipt.breaker_results)

    with pytest.raises(BreakerTrippedError):
        HybridDagExecutor(
            branch_name="main",
            disallowed_branches=("main", "master"),
            raise_on_block=True,
        ).execute(plan)


def test_budget_ledger_spend_cap_blocks_jev_s1_node(tmp_path: Path) -> None:
    ledger = BudgetLedger(tmp_path / "budget.db")
    try:
        ledger.set_cap("daily_jev", 0.0001)
        handle = ledger.reserve("test-agent", "daily_jev", 0.0001)
        ledger.commit(handle.reservation_id, 0.0001)

        plan = lift_plan(
            {
                "schema_version": "smartscript.v2",
                "plan_id": "budget-block",
                "nodes": [
                    {
                        "id": "jev_node",
                        "kind": "jev_s1",
                        "depends_on": [],
                        "spec": {
                            "wire_type": "noul",
                            "questions": [{"id": "ok", "type": "noul", "prompt": "Proceed?"}],
                        },
                    }
                ],
            }
        )

        def _should_not_run(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise AssertionError("ask_pack_fn must not run when BudgetLedger is exhausted")

        receipt = HybridDagExecutor(
            budget_ledger=ledger,
            budget_scope="daily_jev",
            ask_pack_fn=_should_not_run,
        ).execute(plan, context={"state": {"k": "v"}})
        assert receipt.status == "blocked"
        assert receipt.node_receipts[0].status == "blocked"
        assert "InsufficientBudgetError" in (receipt.node_receipts[0].error or "")
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 3. Recursive SubPlaybookAnchor composition (macro -> mid -> leaf)
# ---------------------------------------------------------------------------


def _build_macro_mid_leaf_composer() -> tuple[SubPlaybookComposer, dict[str, str]]:
    composer = SubPlaybookComposer()
    shas = {
        "leaf": _sha256_hex("leaf-v1"),
        "mid": _sha256_hex("mid-v1"),
        "macro": _sha256_hex("macro-v1"),
    }

    composer.register(
        "leaf",
        lambda inputs: {"doubled": inputs["x"] * 2},
        contract=SubPlaybookContract(
            playbook_id="leaf",
            version=1,
            sha256=shas["leaf"],
            inputs=(InputParamSpec(name="x", param_type="int", required=True),),
            outputs=(InputParamSpec(name="doubled", param_type="int", required=True),),
        ),
        version=1,
        sha256=shas["leaf"],
    )

    def _mid_runner(
        inputs: Mapping[str, Any],
        invoke_child: Callable[..., SubPlaybookReceipt],
    ) -> dict[str, Any]:
        child = invoke_child(
            SubPlaybookAnchor(
                target_playbook_id="leaf",
                target_version=1,
                target_sha256=shas["leaf"],
                input_bindings={"x": "{{value}}"},
            )
        )
        return {"result": child.outputs["doubled"] + 1}

    composer.register(
        "mid",
        _mid_runner,
        contract=SubPlaybookContract(
            playbook_id="mid",
            version=1,
            sha256=shas["mid"],
            inputs=(InputParamSpec(name="value", param_type="int", required=True),),
            outputs=(InputParamSpec(name="result", param_type="int", required=True),),
        ),
        version=1,
        sha256=shas["mid"],
        child_refs=("leaf",),
    )

    def _macro_runner(
        inputs: Mapping[str, Any],
        invoke_child: Callable[..., SubPlaybookReceipt],
    ) -> dict[str, Any]:
        child = invoke_child(
            SubPlaybookAnchor(
                target_playbook_id="mid",
                target_version=1,
                target_sha256=shas["mid"],
                input_bindings={"value": "{{seed}}"},
            )
        )
        return {"final": child.outputs["result"] * 10}

    composer.register(
        "macro",
        _macro_runner,
        contract=SubPlaybookContract(
            playbook_id="macro",
            version=1,
            sha256=shas["macro"],
            inputs=(InputParamSpec(name="seed", param_type="int", required=True),),
            outputs=(InputParamSpec(name="final", param_type="int", required=True),),
        ),
        version=1,
        sha256=shas["macro"],
        child_refs=("mid",),
    )
    return composer, shas


def test_recursive_subplaybook_binding_cache_cycle_and_integrity() -> None:
    composer, shas = _build_macro_mid_leaf_composer()
    anchor = SubPlaybookAnchor(
        target_playbook_id="macro",
        target_version=1,
        target_sha256=shas["macro"],
        input_bindings={"seed": "{{nested.cfg.seed}}"},
    )

    first = composer.invoke(anchor, {"nested": {"cfg": {"seed": 4}}})
    assert first.status == "ok"
    assert first.cache_hit is False
    assert first.outputs["final"] == 90  # ((4 * 2) + 1) * 10

    second = composer.invoke(anchor, {"nested": {"cfg": {"seed": 4}}})
    assert second.status == "ok"
    assert second.cache_hit is True
    assert second.estimated_cost_usd == 0.0
    assert second.outputs == first.outputs

    # Contract error: wrong type & missing required field
    bad_type = SubPlaybookAnchor(
        target_playbook_id="leaf",
        target_version=1,
        target_sha256=shas["leaf"],
        input_bindings={"x": "not-an-int"},
    )
    with pytest.raises(SubPlaybookContractError):
        composer.invoke(bad_type, {})

    missing_req = SubPlaybookAnchor(
        target_playbook_id="leaf",
        target_version=1,
        target_sha256=shas["leaf"],
        input_bindings={},
    )
    with pytest.raises(SubPlaybookContractError):
        composer.invoke(missing_req, {})

    # SHA-256 mismatch
    bad_sha = SubPlaybookAnchor(
        target_playbook_id="leaf",
        target_version=1,
        target_sha256="0" * 64,
        input_bindings={"x": 2},
    )
    with pytest.raises(PlaybookIntegrityError):
        composer.invoke(bad_sha, {})

    # Cycle rejection
    cyc = SubPlaybookComposer()
    cyc_sha = _sha256_hex("cyc")
    cyc.register(
        "cyc",
        lambda inputs, invoke_child: invoke_child(
            SubPlaybookAnchor(target_playbook_id="cyc", target_sha256=cyc_sha)
        ).outputs,
        sha256=cyc_sha,
        child_refs=("cyc",),
    )
    with pytest.raises(SubPlaybookCycleError):
        cyc.validate_graph()


# ---------------------------------------------------------------------------
# 4. dag_executor delegating a `call` node to SubPlaybookComposer
# ---------------------------------------------------------------------------


def test_dag_executor_call_node_delegates_to_subplaybook_composer_and_caches() -> None:
    composer, shas = _build_macro_mid_leaf_composer()
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "call-subplaybook",
            "nodes": [
                {
                    "id": "call_leaf",
                    "kind": "call",
                    "depends_on": [],
                    "spec": {
                        "ref": f"leaf@sha256:{shas['leaf']}",
                        "input_bindings": {"x": "{{input.x}}"},
                    },
                }
            ],
        }
    )

    executor = HybridDagExecutor(subplaybook_composer=composer)
    r1 = executor.execute(plan, context={"input": {"x": 7}})
    assert r1.status == "ok"
    assert r1.node_receipts[0].cache_hit is False
    assert r1.node_receipts[0].output["outputs"]["doubled"] == 14

    r2 = executor.execute(plan, context={"input": {"x": 7}})
    assert r2.status == "ok"
    assert r2.node_receipts[0].cache_hit is True
    assert r2.node_receipts[0].estimated_cost_usd == 0.0
    assert r2.node_receipts[0].output["outputs"]["doubled"] == 14


# ---------------------------------------------------------------------------
# 5. Hosted Jev System-1 receipt & Tier-3 escalation fallback
# ---------------------------------------------------------------------------


def test_hosted_jev_s1_receipt_and_escalate_s2_fallback() -> None:
    in_tok = 120
    out_tok = 30
    expected_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0

    def _ok_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "answer": {"ok": True},
            "call_id": "jev-test-call-001",
            "answered_model": HOSTED_JEV_MODEL_ID,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "confidence": 0.99,
        }

    ok_plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "jev-ok",
            "nodes": [
                {
                    "id": "jev_ok",
                    "kind": "jev_s1",
                    "depends_on": [],
                    "spec": {
                        "wire_type": "noul",
                        "questions": [{"id": "ok", "type": "noul", "prompt": "Ready?"}],
                    },
                }
            ],
        }
    )
    ok_receipt = HybridDagExecutor(ask_pack_fn=_ok_ask_pack).execute(
        ok_plan, context={"state": {"check": 1}}
    )
    node_r = ok_receipt.node_receipts[0]
    assert node_r.status == "ok"
    assert node_r.jev_call_id == "jev-test-call-001"
    assert node_r.estimated_cost_usd == pytest.approx(expected_cost)
    assert node_r.input_tokens == in_tok
    assert node_r.output_tokens == out_tok

    # Error / unkeyed path escalates cleanly using resolve_escalate_s2_route()
    expected_route = resolve_escalate_s2_route(tier="peer_sniper")

    def _err_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("hosted jev unavailable")

    esc_plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "jev-escalate",
            "nodes": [
                {
                    "id": "jev_err",
                    "kind": "jev_s1",
                    "depends_on": [],
                    "spec": {
                        "wire_type": "noul",
                        "tier": "peer_sniper",
                        "questions": [{"id": "ok", "type": "noul", "prompt": "Ready?"}],
                    },
                },
                {
                    "id": "s2",
                    "kind": "escalate_s2",
                    "depends_on": ["jev_err"],
                    "spec": {"tier": "peer_sniper"},
                },
            ],
        }
    )
    esc_receipt = HybridDagExecutor(ask_pack_fn=_err_ask_pack).execute(
        esc_plan, context={"state": {"check": 2}}
    )
    assert esc_receipt.status == "escalated"
    assert esc_receipt.tier3_escalations >= 1
    assert esc_receipt.node_receipts[0].status == "escalated"
    assert esc_receipt.node_receipts[1].output["route"]["tier"] == expected_route["tier"]


# ---------------------------------------------------------------------------
# 6. SmartScriptDagReceipt JSONL write & parse-back verification
# ---------------------------------------------------------------------------


def test_receipt_jsonl_roundtrip(tmp_path: Path) -> None:
    plan = lift_plan(
        {
            "schema_version": "smartscript.v2",
            "plan_id": "receipt-roundtrip",
            "nodes": [
                {"id": "step_one", "kind": "det", "depends_on": [], "spec": {"callable": "ok_fn"}}
            ],
        }
    )
    receipt_file = tmp_path / "receipts.jsonl"
    receipt = HybridDagExecutor(
        callables={"ok_fn": lambda: {"done": True}},
        receipt_path=receipt_file,
    ).execute(plan)

    assert isinstance(receipt, SmartScriptDagReceipt)
    lines = [line for line in receipt_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1

    parsed = json.loads(lines[0])
    assert parsed["schema_version"] == receipt.schema_version
    assert parsed["plan_id"] == "receipt-roundtrip"
    assert parsed["plan_hash"] == receipt.plan_hash
    assert parsed["pricing_basis"] == HOSTED_JEV_PRICING_BASIS
    assert len(parsed["node_receipts"]) == 1
    assert parsed["node_receipts"][0]["node_id"] == "step_one"
    assert parsed["node_receipts"][0]["output"] == {"done": True}
