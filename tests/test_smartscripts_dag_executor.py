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


# ---------------------------------------------------------------------------
# 7. Procedural Cerebellum Auto-Compiler & CLI contract (W10-4)
# ---------------------------------------------------------------------------


def _build_safe_cli_trajectory(
    trajectory_id: str,
    *,
    workflow_name: str = "safe_build_workflow",
    target_arg: str = "alpha",
    count: int = 1,
    verified: bool = True,
    extra_steps: list[Any] | None = None,
) -> Any:
    from fractalpus.smartscripts.trajectory_cerebellum import (
        ActionTrajectory,
        BrowserAnchor,
        CliAnchor,
        TrajectoryStep,
    )

    steps = [
        TrajectoryStep(
            step_index=0,
            modality="cli",
            action="exec",
            params={"target": target_arg, "count": count},
            cli_anchor=CliAnchor(
                argv=["python", "-m", "pytest", target_arg],
                cwd_pattern="repo",
                expected_exit_code=0,
            ),
            succeeded=True,
        ),
        TrajectoryStep(
            step_index=1,
            modality="browser",
            action="click",
            params={"label": target_arg},
            browser_anchor=BrowserAnchor(
                url_pattern="https://example.local/runs",
                css_selector="#refresh-btn",
                data_testid="refresh-runs",
            ),
            succeeded=True,
        ),
    ]
    if extra_steps:
        for offset, st in enumerate(extra_steps, start=len(steps)):
            st.step_index = offset
            steps.append(st)
    return ActionTrajectory(
        trajectory_id=trajectory_id,
        workflow_name=workflow_name,
        steps=steps,
        inputs={"target": target_arg, "count": count},
        outputs={"ok": True},
        verified=verified,
        session_id=f"sess-{trajectory_id}",
        provenance="synthetic",
    )


def _write_ghost_trace_jsonl(path: Path, traces: list[dict[str, Any]]) -> Path:
    path.write_text(
        "\n".join(json.dumps(t) for t in traces) + "\n",
        encoding="utf-8",
    )
    return path


def _make_ghost_trace_dict(
    trace_id: str,
    *,
    plan_id: str = "deploy_check",
    env_name: str = "staging",
    status: str = "SUCCEEDED",
    verified: bool = True,
    session_id: str | None = None,
) -> dict[str, Any]:
    return {
        "trace_id": trace_id,
        "plan_id": plan_id,
        "session_id": session_id or f"ghost-{trace_id}",
        "verified": verified,
        "status": status,
        "inputs": {"env": env_name},
        "outputs": {"healthy": status == "SUCCEEDED"},
        "provenance": "synthetic",
        "steps": [
            {
                "step_index": 0,
                "modality": "cli",
                "action": "exec",
                "status": status,
                "succeeded": status == "SUCCEEDED",
                "params": {"env": env_name},
                "cli_anchor": {
                    "argv": ["python", "-m", "pytest", "-q", env_name],
                    "cwd_pattern": "workspace",
                    "expected_exit_code": 0,
                },
            },
            {
                "step_index": 1,
                "modality": "browser",
                "action": "click",
                "status": "SUCCEEDED",
                "succeeded": True,
                "params": {"env": env_name},
                "browser_anchor": {
                    "url_pattern": "https://status.example.local/health",
                    "css_selector": "#recheck",
                    "data_testid": "recheck-status",
                },
            },
        ],
    }


def test_cerebellum_multi_source_ingestion_and_outcome_filtering(tmp_path: Path) -> None:
    from fractalpus.smartscripts import cerebellum_compiler as cc

    outcomes_path = tmp_path / "outcomes.jsonl"
    outcomes_path.write_text(
        "\n".join(
            [
                json.dumps({"session_id": "cog-ok", "succeeded": True, "verified": True}),
                json.dumps({"session_id": "cog-rolled-back", "succeeded": True, "verified": True, "rolled_back": True}),
                json.dumps({"session_id": "ghost-failed-label", "succeeded": False, "verified": False}),
                json.dumps({"session_id": "ghost-ok", "status": "verified", "reward_scalar": 1.0}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    labels = cc.load_outcome_labels(outcomes_path)
    assert labels["cog-ok"].verified is True
    assert labels["cog-rolled-back"].verified is False
    assert labels["cog-rolled-back"].succeeded is False
    assert labels["ghost-failed-label"].verified is False
    assert labels["ghost-ok"].verified is True

    ghost_traces = [
        _make_ghost_trace_dict("ok", session_id="ghost-ok", env_name="staging"),
        _make_ghost_trace_dict("bad-step", session_id="ghost-bad-step", status="FAILED"),
        _make_ghost_trace_dict("unverified-flag", session_id="ghost-unv", verified=False),
        _make_ghost_trace_dict("failed-label", session_id="ghost-failed-label", status="SUCCEEDED"),
    ]
    ingested_ghost = cc.ingest_ghost_trace_v2(
        ghost_traces, outcome_labels=labels, require_verified=True
    )
    assert [t.session_id for t in ingested_ghost] == ["ghost-ok"]
    assert ingested_ghost[0].steps[0].cli_anchor is not None
    assert ingested_ghost[0].steps[1].browser_anchor is not None
    assert ingested_ghost[0].steps[1].browser_anchor.data_testid == "recheck-status"

    cog_events = [
        {"session_id": "cog-ok", "tool_name": "run_command", "command_skeleton": "pytest -q", "exit_code": 0, "status": "ok"},
        {"session_id": "cog-ok", "tool_name": "read_file", "signature": "read_config", "exit_code": 0, "status": "ok"},
        {"session_id": "cog-rolled-back", "tool_name": "run_command", "command_skeleton": "pytest -q", "exit_code": 0, "status": "ok"},
        {"session_id": "cog-rolled-back", "tool_name": "read_file", "signature": "read_config", "exit_code": 0, "status": "ok"},
        {"session_id": "cog-step-err", "tool_name": "run_command", "command_skeleton": "pytest -q", "exit_code": 1, "status": "error"},
        {"session_id": "cog-step-err", "tool_name": "read_file", "signature": "read_config", "exit_code": 0, "status": "ok"},
    ]
    ingested_cog = cc.ingest_cognitive_traces(
        cog_events, outcome_labels=labels, require_verified=True, min_steps=2
    )
    assert [t.session_id for t in ingested_cog] == ["cog-ok"]

    combined = cc.ingest_multi_source_traces(
        ghost_traces=ghost_traces,
        cognitive_traces=cog_events,
        outcome_labels=outcomes_path,
        require_verified=True,
    )
    assert {t.session_id for t in combined} == {"ghost-ok", "cog-ok"}


@pytest.mark.parametrize(
    "category,step_kwargs",
    [
        (
            "payment",
            {"modality": "browser", "action": "click", "params": {"label": "submit_payment checkout"}},
        ),
        (
            "login_password",
            {"modality": "browser", "action": "type", "params": {"field": "password", "value": "hunter2"}},
        ),
        (
            "mfa_captcha",
            {"modality": "browser", "action": "click", "params": {"label": "verify recaptcha mfa code"}},
        ),
        (
            "external_email",
            {"modality": "cli", "action": "exec", "params": {"action": "send_email", "to": "ops@example.com"}},
        ),
        (
            "external_post",
            {"modality": "browser", "action": "click", "params": {"action": "post_tweet"}},
        ),
        (
            "destructive_rm_rf",
            {"modality": "cli", "action": "exec", "params": {"command": "rm -rf /tmp/build"}},
        ),
        (
            "destructive_force_push",
            {"modality": "cli", "action": "exec", "params": {"command": "git push --force origin main"}},
        ),
        (
            "secret_sk",
            {"modality": "cli", "action": "exec", "params": {"env": "sk-1234567890abcdef"}},
        ),
        (
            "secret_ghp",
            {"modality": "cli", "action": "exec", "params": {"env": "ghp_1234567890abcdef"}},
        ),
        (
            "host_path",
            {"modality": "cli", "action": "exec", "params": {"path": "C:\\" + "Users\\" + "alice\\secret\\key.pem"}},
        ),
    ],
)
def test_cerebellum_fail_closed_tier_b_compilation_gate(
    category: str, step_kwargs: dict[str, Any]
) -> None:
    from fractalpus.smartscripts import cerebellum_compiler as cc
    from fractalpus.smartscripts.trajectory_cerebellum import ActionTrajectory, TrajectoryStep

    step = TrajectoryStep(step_index=0, succeeded=True, **step_kwargs)
    blocked, reason = cc.check_tier_b_compilation_safety(step)
    assert blocked is True, f"expected Tier-B block for {category}"
    assert reason

    traj = ActionTrajectory(
        trajectory_id=f"tier-b-{category}",
        workflow_name="unsafe_wf",
        steps=[step],
        verified=True,
        session_id=f"s-{category}",
    )
    with pytest.raises(cc.TierBCompilationBlockedError):
        cc.assert_trajectory_compilation_safe(traj)

    compiler = cc.CerebellumAutoCompiler(min_support=1, require_live_provenance=False)
    with pytest.raises(cc.TierBCompilationBlockedError):
        compiler.compile(trajectories=[traj], raise_on_tier_b=True)


def test_cerebellum_clustering_motif_factoring_cycle_and_deep_dag(tmp_path: Path) -> None:
    from fractalpus.smartscripts import cerebellum_compiler as cc
    from fractalpus.smartscripts.subplaybook import detect_call_graph_cycles
    from fractalpus.smartscripts.trajectory_cerebellum import (
        CliAnchor,
        TrajectoryStep,
        cluster_trajectories,
    )

    # 1. Repeated workflows with varying literal args cluster & infer typed InputParamSpecs
    t1 = _build_safe_cli_trajectory("c1", target_arg="alpha", count=1)
    t2 = _build_safe_cli_trajectory("c2", target_arg="beta", count=2)
    compiler = cc.CerebellumAutoCompiler(
        store_dir=tmp_path / "store", min_support=2, require_live_provenance=False, factor_motifs=False
    )
    report = compiler.compile(trajectories=[t1, t2], persist=False)
    assert len(report.compiled_dags) == 1
    dag = report.compiled_dags[0]
    param_names = {p.name for p in dag.input_schema}
    assert "target" in param_names or "count" in param_names
    seal_ok, _ = dag.verify_seal()
    assert seal_ok is True

    # 2. Shared multi-step motif across two distinct clusters factors into FactoredSubPlaybook
    def _motif() -> list[TrajectoryStep]:
        return [
            TrajectoryStep(
                step_index=0,
                modality="cli",
                action="exec",
                params={"cmd": "lint"},
                cli_anchor=CliAnchor(argv=["ruff", "check", "."], cwd_pattern="repo", expected_exit_code=0),
                succeeded=True,
            ),
            TrajectoryStep(
                step_index=1,
                modality="cli",
                action="exec",
                params={"cmd": "typecheck"},
                cli_anchor=CliAnchor(argv=["mypy", "fractalpus"], cwd_pattern="repo", expected_exit_code=0),
                succeeded=True,
            ),
        ]

    cluster_a = [
        _build_safe_cli_trajectory(
            f"a{i}",
            workflow_name="wf_a",
            target_arg=f"mod_{i}",
            extra_steps=_motif(),
        )
        for i in range(2)
    ]
    cluster_b = [
        _build_safe_cli_trajectory(
            f"b{i}",
            workflow_name="wf_b",
            target_arg=f"pkg_{i}",
            extra_steps=_motif()
            + [
                TrajectoryStep(
                    step_index=4,
                    modality="cli",
                    action="exec",
                    params={"cmd": "verify_pkg"},
                    cli_anchor=CliAnchor(argv=["python", "-c", "print('ok')"], expected_exit_code=0),
                    succeeded=True,
                )
            ],
        )
        for i in range(2)
    ]
    clusters = cluster_trajectories(
        cluster_a + cluster_b, min_support=2, require_live_provenance=False
    )
    assert len(clusters) >= 2
    subplaybooks, factored_step_lists = cc.factor_repeated_motifs(
        clusters, min_motif_len=2, min_motif_occurrences=2
    )
    assert len(subplaybooks) >= 1
    assert any(
        step.sub_playbook_anchor is not None and step.sub_playbook_anchor.max_recursion_depth is None
        for steps in factored_step_lists
        for step in steps
    )
    for sp in subplaybooks.values():
        sp_ok, sp_reason = sp.verify_seal()
        assert sp_ok is True, sp_reason

    # 3. Cycle detection raises SubPlaybookCycleError
    cyclic_graph = {"sp_a": ("sp_b",), "sp_b": ("sp_a",)}
    cycles = detect_call_graph_cycles(cyclic_graph)
    assert cycles
    with pytest.raises(cc.SubPlaybookCycleError):
        # Validate via SubPlaybookComposer or direct cycle rejection
        composer = __import__(
            "fractalpus.smartscripts.subplaybook", fromlist=["SubPlaybookComposer"]
        ).SubPlaybookComposer()
        sha_a = _sha256_hex("sp_a")
        sha_b = _sha256_hex("sp_b")
        composer.register("sp_a", lambda i: i, sha256=sha_a, child_refs=("sp_b",))
        composer.register("sp_b", lambda i: i, sha256=sha_b, child_refs=("sp_a",))
        composer.validate_graph()

    # 4. Deep acyclic DAG (> 12 levels, 15 levels) compiles and validates with no shallow cap
    deep_steps = [
        TrajectoryStep(
            step_index=idx,
            modality="cli",
            action="exec",
            params={"stage": idx},
            cli_anchor=CliAnchor(argv=["python", "-c", f"print({idx})"], expected_exit_code=0),
            succeeded=True,
        )
        for idx in range(15)
    ]
    from fractalpus.smartscripts.trajectory_cerebellum import ActionTrajectory

    deep_trajs = [
        ActionTrajectory(
            trajectory_id=f"deep-{run}",
            workflow_name="deep_15_stage",
            steps=deep_steps,
            verified=True,
            session_id=f"deep-s-{run}",
        )
        for run in range(2)
    ]
    deep_report = cc.CerebellumAutoCompiler(
        min_support=2, require_live_provenance=False, factor_motifs=False
    ).compile(trajectories=deep_trajs, persist=False)
    assert len(deep_report.compiled_dags) == 1
    deep_dag = deep_report.compiled_dags[0]
    assert len(deep_steps) > 12
    assert len(deep_dag.dag_plan["nodes"]) == len(deep_steps)
    assert deep_dag.verify_seal()[0] is True


def test_cerebellum_sha256_tamper_rejection(tmp_path: Path) -> None:
    from fractalpus.smartscripts import cerebellum_compiler as cc

    compiler = cc.CerebellumAutoCompiler(
        store_dir=tmp_path / "store", min_support=2, require_live_provenance=False
    )
    report = compiler.compile(
        trajectories=[
            _build_safe_cli_trajectory("tamper-1", target_arg="one"),
            _build_safe_cli_trajectory("tamper-2", target_arg="two"),
        ],
        persist=True,
    )
    dag = report.compiled_dags[0]
    assert dag.verify_seal()[0] is True

    # Mutate node in memory -> verify_seal fails AND runner raises PlaybookIntegrityError
    dag.dag_plan["nodes"][0]["id"] = "tampered_node_id"
    ok, reason = dag.verify_seal()
    assert ok is False
    assert reason

    with pytest.raises(cc.PlaybookIntegrityError):
        cc.CerebellumDagRunner().replay(dag, {"target": "one"})


def test_cerebellum_three_tier_execution_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    from fractalpus.smartscripts import cerebellum_compiler as cc

    compiler = cc.CerebellumAutoCompiler(min_support=2, require_live_provenance=False)
    report = compiler.compile(
        trajectories=[
            _build_safe_cli_trajectory("tier-1", target_arg="svc_a"),
            _build_safe_cli_trajectory("tier-2", target_arg="svc_b"),
        ],
        persist=False,
    )
    dag = report.compiled_dags[0]
    runner = cc.CerebellumDagRunner()

    # Tier 1: local_code steady-state deterministic replay ($0, 0 tokens, hosted_jev_used=False)
    r1 = runner.replay(dag, {"target": "svc_a", "count": 1})
    assert r1.status in ("ok", "succeeded")
    assert r1.execution_tier == cc.TIER_LOCAL_CODE
    assert r1.estimated_cost_usd == 0.0
    assert r1.tokens_used == 0
    assert r1.hosted_jev_used is False
    assert r1.under_50ms_sla is True

    # Tier 2: controlled drift triggers hosted Jev ask_pack_fn with verifiable receipt
    in_tok, out_tok = 200, 40
    expected_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0

    def _heal_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": "jev-drift-heal-001",
            "answered_model": HOSTED_JEV_MODEL_ID,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "answer": {"heal_strategy": "reanchor", "heal_confidence": 0.92},
        }

    r2 = runner.replay(
        dag,
        {"target": "svc_a", "count": 1},
        auto_heal=True,
        inject_drift={"step_index": 1, "drift_kind": "missing_selector", "reason": "dom changed"},
        ask_pack_fn=_heal_ask_pack,
    )
    assert r2.status == "healed"
    assert r2.execution_tier == cc.TIER_SYSTEM1_JEV
    assert r2.hosted_jev_used is True
    assert r2.jev_call_id == "jev-drift-heal-001"
    assert r2.estimated_cost_usd == pytest.approx(expected_cost)

    # Unkeyed / unavailable Jev escalates cleanly to Tier 3 (never claims local/$0 Jev)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    r_unkeyed = runner.replay(
        dag,
        {"target": "svc_a", "count": 1},
        auto_heal=True,
        inject_drift={"step_index": 1, "drift_kind": "missing_selector", "reason": "dom changed"},
    )
    assert r_unkeyed.status == "escalated"
    assert r_unkeyed.execution_tier == cc.TIER_SYSTEM2_ESCALATE
    assert r_unkeyed.hosted_jev_used is False

    # Tier 3: low-confidence / escalate strategy emits structured escalation_handoff
    expected_route = resolve_escalate_s2_route()

    def _escalate_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "status": "ok",
            "call_id": "jev-drift-esc-002",
            "answered_model": HOSTED_JEV_MODEL_ID,
            "input_tokens": 100,
            "output_tokens": 20,
            "answer": {"heal_strategy": "escalate", "heal_confidence": 0.2},
        }

    r3 = runner.replay(
        dag,
        {"target": "svc_a", "count": 1},
        auto_heal=True,
        inject_drift={"step_index": 1, "drift_kind": "missing_selector", "reason": "unknown layout"},
        ask_pack_fn=_escalate_ask_pack,
    )
    assert r3.status == "escalated"
    assert r3.execution_tier == cc.TIER_SYSTEM2_ESCALATE
    assert r3.escalation_handoff is not None
    handoff_route = r3.escalation_handoff.get("route") or r3.escalation_handoff
    assert handoff_route["tier"] == expected_route["tier"]


def test_cerebellum_cli_roundtrip_compile_inspect_tamper_replay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from fractalpus.smartscripts.__main__ import main as ss_main

    ghost_path = _write_ghost_trace_jsonl(
        tmp_path / "ghost_traces.jsonl",
        [
            _make_ghost_trace_dict("t1", session_id="s1", env_name="staging"),
            _make_ghost_trace_dict("t2", session_id="s2", env_name="staging"),
        ],
    )
    outcomes_path = tmp_path / "outcomes.jsonl"
    outcomes_path.write_text(
        "\n".join(
            [
                json.dumps({"session_id": "s1", "succeeded": True, "verified": True}),
                json.dumps({"session_id": "s2", "succeeded": True, "verified": True}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    store_dir = tmp_path / "cerebellum_store"

    # 1. compile
    rc_compile = ss_main(
        [
            "cerebellum",
            "compile",
            "--ghost-trace",
            str(ghost_path),
            "--outcomes",
            str(outcomes_path),
            "--store-dir",
            str(store_dir),
            "--min-support",
            "2",
            "--allow-synthetic",
            "--json",
        ]
    )
    assert rc_compile == 0
    compile_env = json.loads(capsys.readouterr().out)
    assert compile_env["ok"] is True
    compiled_dags = compile_env.get("compiled_dags") or compile_env.get("data", {}).get("compiled_dags")
    assert compiled_dags and len(compiled_dags) >= 1
    dag_id = compiled_dags[0]["dag_id"]

    # 2. inspect valid
    rc_inspect = ss_main(
        [
            "cerebellum",
            "inspect",
            dag_id,
            "--store-dir",
            str(store_dir),
            "--json",
        ]
    )
    assert rc_inspect == 0
    inspect_env = json.loads(capsys.readouterr().out)
    inspect_data = inspect_env.get("data", inspect_env)
    assert inspect_data["seal_ok"] is True

    # 3. tamper saved bundle -> inspect fails non-zero with seal_ok=False
    bundle_files = list(store_dir.glob("*.json"))
    assert bundle_files, "expected persisted bundle JSON in store_dir"
    tampered_path = tmp_path / "tampered.json"
    tampered_obj = json.loads(bundle_files[0].read_text(encoding="utf-8"))
    tampered_obj["workflow_name"] = "tampered_workflow"
    tampered_path.write_text(json.dumps(tampered_obj, indent=2), encoding="utf-8")

    rc_tamper = ss_main(
        [
            "cerebellum",
            "inspect",
            str(tampered_path),
            "--json",
        ]
    )
    assert rc_tamper != 0
    tamper_env = json.loads(capsys.readouterr().out)
    tamper_data = tamper_env.get("data", tamper_env)
    assert tamper_data["seal_ok"] is False

    # 4. replay valid
    rc_replay = ss_main(
        [
            "cerebellum",
            "replay",
            dag_id,
            "--store-dir",
            str(store_dir),
            "--input",
            "env=staging",
            "--json",
        ]
    )
    assert rc_replay == 0
    replay_env = json.loads(capsys.readouterr().out)
    assert replay_env["ok"] is True
    replay_data = replay_env.get("data", replay_env)
    assert replay_data["estimated_cost_usd"] == 0.0
    assert replay_data["tokens_used"] == 0
