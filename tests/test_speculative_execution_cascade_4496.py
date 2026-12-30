"""Behavioral tests for the 4-System Speculative Execution Cascade & Pareto Meter (#4496)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands.cli_cells import discover_cli_cells
from fractalpus.routing.speculative_cascade import (
    ALL_SUBSTRATES,
    RISK_TIERS,
    SUBSTRATE_BLOOD_S0,
    SUBSTRATE_DEEPSEEK_S2A,
    SUBSTRATE_GEMINI_S2B,
    SUBSTRATE_JEV_S1,
    SUBSTRATE_RANK,
    CascadeRequest,
    CascadeResult,
    DowngradeRefusalRecord,
    ParetoMeter,
    ParetoMeterEntry,
    SpeculativeCascadeRouter,
    SubstrateHopReceipt,
    build_default_cascade_router,
    compute_pareto_frontier,
    compute_s2a_cache_key,
    estimate_openrouter_floor_cost_usd,
)
from fractalpus.routing.subscription_arbitrage import (
    OPENROUTER_FLOOR_MODEL_ID,
    OPENROUTER_PROVIDER_SORT,
)
from fractalpus.routing.thompson_bandit import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
)
from scripts.config_loader import (
    MODEL_SLUG_GEMINI_4_NEON_HIGH,
    MODEL_SLUG_JEV_1_16_0,
)


def _make_router(tmp_path: Path, **kwargs: Any) -> SpeculativeCascadeRouter:
    return SpeculativeCascadeRouter(
        meter_path=tmp_path / "pareto_meter.jsonl",
        cache_dir=tmp_path / "s2a_cache",
        **kwargs,
    )


def _make_entry(
    *,
    entry_id: str,
    task_id: str = "t-1",
    selected_substrate: str = SUBSTRATE_BLOOD_S0,
    cost_usd: float = 0.0,
    quality_score: float = 0.9,
    latency_ms: float = 2.0,
    resolved: bool = True,
    final_outcome: str = "act",
    escalation_chain: tuple[str, ...] = (SUBSTRATE_BLOOD_S0,),
    hosted_api: bool = False,
    cache_hit: bool = False,
    refused_downgrade: bool = False,
    hops: tuple[SubstrateHopReceipt, ...] = (),
) -> ParetoMeterEntry:
    return ParetoMeterEntry(
        entry_id=entry_id,
        timestamp_utc="2026-12-30T00:00:00Z",
        task_id=task_id,
        risk_tier="low",
        selected_substrate=selected_substrate,
        resolved=resolved,
        final_outcome=final_outcome,
        escalation_chain=escalation_chain,
        escalation_reasons=(),
        latency_ms=latency_ms,
        cost_usd=cost_usd,
        quality_score=quality_score,
        hosted_api=hosted_api,
        cache_hit=cache_hit,
        cache_key_sha256=None,
        provider_sort=None,
        daily_budget_usd=None,
        refused_downgrade=refused_downgrade,
        downgrade_refusals=(),
        hops=hops,
    )


def test_blood_s0_deflects_deterministic_low_risk_task(tmp_path: Path) -> None:
    router = _make_router(tmp_path)
    req = CascadeRequest(
        task_id="s0-det-1",
        prompt="Format changelog entry deterministically",
        risk_tier="low",
        deterministic_rule_match=True,
        safety_check=True,
        semantic_ambiguity=0.05,
    )

    result = router.route(req)

    assert isinstance(result, CascadeResult)
    assert result.ok is True
    assert result.entry.resolved is True
    assert result.entry.final_outcome == "act"
    assert result.entry.selected_substrate == SUBSTRATE_BLOOD_S0
    assert result.entry.cost_usd == 0.0
    assert result.entry.hosted_api is False
    assert result.entry.daily_budget_usd is None
    assert len(result.hops) == 1
    assert result.hops[0].substrate_id == SUBSTRATE_BLOOD_S0
    assert result.hops[0].hosted_api is False
    assert result.hops[0].cost_usd == 0.0
    assert result.hops[0].daily_budget_usd is None
    assert result.downgrade_refusals == ()


def test_jev_s1_triage_covers_act_escalate_hold_with_hosted_honesty(
    tmp_path: Path,
) -> None:
    assert HOSTED_JEV_MODEL_ID == MODEL_SLUG_JEV_1_16_0
    router = _make_router(tmp_path)

    # 1. ACT at jev_s1
    act_req = CascadeRequest(
        task_id="s1-act-1",
        prompt="Classify routine lint triage request",
        risk_tier="low",
        deterministic_rule_match=False,
        semantic_ambiguity=0.2,
        required_confidence=0.8,
        estimated_input_tokens=300,
        estimated_output_tokens=100,
    )
    act_res = router.route(act_req)
    assert act_res.ok is True
    assert act_res.entry.resolved is True
    assert act_res.entry.final_outcome == "act"
    assert act_res.entry.selected_substrate == SUBSTRATE_JEV_S1
    assert act_res.entry.escalation_chain == (SUBSTRATE_BLOOD_S0, SUBSTRATE_JEV_S1)
    s1_act_hop = act_res.hops[1]
    assert s1_act_hop.substrate_id == SUBSTRATE_JEV_S1
    assert s1_act_hop.outcome == "act"
    assert s1_act_hop.hosted_api is True
    assert s1_act_hop.endpoint == HOSTED_JEV_ENDPOINT
    assert s1_act_hop.model_id == HOSTED_JEV_MODEL_ID == MODEL_SLUG_JEV_1_16_0
    assert s1_act_hop.cost_usd > 0.0
    assert s1_act_hop.daily_budget_usd is None

    # 2. HOLD at jev_s1 (high semantic ambiguity)
    hold_req = CascadeRequest(
        task_id="s1-hold-1",
        prompt="Ambiguous request lacking clear acceptance criteria",
        risk_tier="low",
        deterministic_rule_match=False,
        semantic_ambiguity=0.85,
        estimated_input_tokens=200,
        estimated_output_tokens=80,
    )
    hold_res = router.route(hold_req)
    assert hold_res.ok is True
    assert hold_res.entry.resolved is False
    assert hold_res.entry.final_outcome == "hold"
    assert hold_res.entry.selected_substrate == SUBSTRATE_JEV_S1
    s1_hold_hop = hold_res.hops[1]
    assert s1_hold_hop.outcome == "hold"
    assert s1_hold_hop.hosted_api is True
    assert s1_hold_hop.endpoint == HOSTED_JEV_ENDPOINT
    assert s1_hold_hop.model_id == HOSTED_JEV_MODEL_ID
    assert s1_hold_hop.cost_usd > 0.0

    # 3. ESCALATE from jev_s1 to deepseek_s2a (moderate ambiguity / below confidence)
    esc_req = CascadeRequest(
        task_id="s1-esc-1",
        prompt="Synthesize moderate-complexity helper module",
        risk_tier="medium",
        deterministic_rule_match=False,
        semantic_ambiguity=0.5,
        required_confidence=0.85,
        estimated_input_tokens=400,
        estimated_output_tokens=200,
    )
    esc_res = router.route(esc_req)
    assert esc_res.ok is True
    assert esc_res.entry.resolved is True
    assert esc_res.entry.selected_substrate == SUBSTRATE_DEEPSEEK_S2A
    s1_esc_hop = esc_res.hops[1]
    assert s1_esc_hop.substrate_id == SUBSTRATE_JEV_S1
    assert s1_esc_hop.outcome == "escalate"
    assert s1_esc_hop.hosted_api is True
    assert s1_esc_hop.endpoint == HOSTED_JEV_ENDPOINT
    assert s1_esc_hop.model_id == HOSTED_JEV_MODEL_ID
    assert s1_esc_hop.cost_usd > 0.0


def test_deepseek_s2a_openrouter_floor_and_disk_cache_miss_then_hit(
    tmp_path: Path,
) -> None:
    assert OPENROUTER_PROVIDER_SORT == "price"
    calls: list[str] = []

    def fake_s2a(req: CascadeRequest) -> dict[str, Any]:
        calls.append(req.task_id)
        return {
            "outcome": "act",
            "confidence": 0.91,
            "quality_score": 0.89,
            "output": {"answer": "cached-value"},
        }

    router = _make_router(tmp_path, s2a_handler=fake_s2a)

    req_miss = CascadeRequest(
        task_id="s2a-miss",
        prompt="Implement pure parser utility",
        risk_tier="medium",
        deterministic_rule_match=False,
        semantic_ambiguity=0.45,
        estimated_input_tokens=512,
        estimated_output_tokens=256,
    )
    req_hit = CascadeRequest(
        task_id="s2a-hit",
        prompt="Implement pure parser utility",
        risk_tier="medium",
        deterministic_rule_match=False,
        semantic_ambiguity=0.45,
        estimated_input_tokens=512,
        estimated_output_tokens=256,
    )

    expected_key = compute_s2a_cache_key(req_miss)
    assert expected_key == compute_s2a_cache_key(req_hit)
    assert len(expected_key) == 64

    miss_res = router.route(req_miss)
    assert miss_res.ok is True
    assert miss_res.entry.selected_substrate == SUBSTRATE_DEEPSEEK_S2A
    assert miss_res.entry.cache_hit is False
    assert miss_res.entry.cache_key_sha256 == expected_key
    assert miss_res.entry.provider_sort == OPENROUTER_PROVIDER_SORT == "price"
    assert miss_res.entry.daily_budget_usd is None
    s2a_miss_hop = miss_res.hops[-1]
    assert s2a_miss_hop.substrate_id == SUBSTRATE_DEEPSEEK_S2A
    assert s2a_miss_hop.model_id == OPENROUTER_FLOOR_MODEL_ID
    assert s2a_miss_hop.provider_sort == OPENROUTER_PROVIDER_SORT
    assert s2a_miss_hop.cache_hit is False
    assert s2a_miss_hop.hosted_api is True
    assert s2a_miss_hop.cost_usd == pytest.approx(
        estimate_openrouter_floor_cost_usd(512, 256)
    )
    assert s2a_miss_hop.daily_budget_usd is None

    hit_res = router.route(req_hit)
    assert hit_res.ok is True
    assert hit_res.entry.selected_substrate == SUBSTRATE_DEEPSEEK_S2A
    assert hit_res.entry.cache_hit is True
    assert hit_res.entry.cache_key_sha256 == expected_key
    assert hit_res.entry.provider_sort == OPENROUTER_PROVIDER_SORT
    assert hit_res.entry.daily_budget_usd is None
    s2a_hit_hop = hit_res.hops[-1]
    assert s2a_hit_hop.substrate_id == SUBSTRATE_DEEPSEEK_S2A
    assert s2a_hit_hop.cache_hit is True
    assert s2a_hit_hop.cache_key_sha256 == expected_key
    assert s2a_hit_hop.hosted_api is False
    assert s2a_hit_hop.cost_usd == 0.0
    assert s2a_hit_hop.daily_budget_usd is None

    assert calls == ["s2a-miss"]


@pytest.mark.parametrize(
    "case_kwargs",
    [
        {"risk_tier": "high"},
        {"risk_tier": "critical"},
        {"risk_tier": "medium", "touches_architecture": True},
        {"risk_tier": "medium", "shared_contracts": True},
        {"risk_tier": "medium", "requires_novel_design": True},
        {"risk_tier": "medium", "cross_subsystem_coupling": 0.85},
    ],
)
def test_gemini_s2b_escalation_for_coupled_or_high_risk_tasks(
    tmp_path: Path, case_kwargs: dict[str, Any]
) -> None:
    router = _make_router(tmp_path)
    req = CascadeRequest(
        task_id="s2b-esc",
        prompt="Refactor cross-cutting orchestrator contract",
        deterministic_rule_match=True,
        **case_kwargs,
    )

    result = router.route(req)

    assert result.ok is True
    assert result.entry.resolved is True
    assert result.entry.selected_substrate == SUBSTRATE_GEMINI_S2B
    assert result.entry.daily_budget_usd is None
    s2b_hop = result.hops[-1]
    assert s2b_hop.substrate_id == SUBSTRATE_GEMINI_S2B
    assert s2b_hop.model_id == MODEL_SLUG_GEMINI_4_NEON_HIGH
    assert s2b_hop.hosted_api is True
    assert s2b_hop.daily_budget_usd is None


def test_gemini_s2b_fallback_when_s2a_handler_escalates(tmp_path: Path) -> None:
    def escalating_s2a(_: CascadeRequest) -> dict[str, Any]:
        return {
            "outcome": "escalate",
            "confidence": 0.4,
            "reason": "needs_deep_agentic_reasoning",
        }

    router = _make_router(tmp_path, s2a_handler=escalating_s2a)
    req = CascadeRequest(
        task_id="s2a-to-s2b",
        prompt="Solve subtle concurrency interaction",
        risk_tier="medium",
        semantic_ambiguity=0.45,
    )

    result = router.route(req)

    assert result.ok is True
    assert result.entry.resolved is True
    assert result.entry.selected_substrate == SUBSTRATE_GEMINI_S2B
    assert SUBSTRATE_DEEPSEEK_S2A in result.entry.escalation_chain
    assert result.entry.escalation_chain[-1] == SUBSTRATE_GEMINI_S2B
    assert result.hops[-1].model_id == MODEL_SLUG_GEMINI_4_NEON_HIGH


@pytest.mark.parametrize("risk_tier", ["high", "critical"])
def test_high_risk_refuses_downgrade_when_gemini_s2b_excluded(
    tmp_path: Path, risk_tier: str
) -> None:
    called: list[str] = []

    def forbid_s0(_: CascadeRequest) -> dict[str, Any]:
        called.append(SUBSTRATE_BLOOD_S0)
        return {"outcome": "act", "confidence": 1.0}

    def forbid_s1(_: CascadeRequest) -> dict[str, Any]:
        called.append(SUBSTRATE_JEV_S1)
        return {"outcome": "act", "confidence": 0.99}

    def forbid_s2a(_: CascadeRequest) -> dict[str, Any]:
        called.append(SUBSTRATE_DEEPSEEK_S2A)
        return {"outcome": "act", "confidence": 0.99}

    router = _make_router(
        tmp_path,
        s0_handler=forbid_s0,
        s1_handler=forbid_s1,
        s2a_handler=forbid_s2a,
    )
    req = CascadeRequest(
        task_id=f"refuse-{risk_tier}",
        prompt="Modify production security boundary",
        risk_tier=risk_tier,
        deterministic_rule_match=True,
        available_substrates=(
            SUBSTRATE_BLOOD_S0,
            SUBSTRATE_JEV_S1,
            SUBSTRATE_DEEPSEEK_S2A,
        ),
    )

    result = router.route(req)

    assert result.ok is False
    assert result.entry.resolved is False
    assert result.entry.final_outcome == "refused_downgrade"
    assert result.entry.refused_downgrade is True
    assert result.entry.daily_budget_usd is None
    assert len(result.downgrade_refusals) >= 1
    assert result.downgrade_refusals[0].required_substrate == SUBSTRATE_GEMINI_S2B
    assert result.downgrade_refusals[0].risk_tier == risk_tier

    # Must NEVER silently resolve on weaker substrates.
    assert result.entry.selected_substrate not in (
        SUBSTRATE_BLOOD_S0,
        SUBSTRATE_JEV_S1,
        SUBSTRATE_DEEPSEEK_S2A,
    )

    # Refusal must be persisted to the Pareto meter.
    loaded = router.meter.load_entries()
    assert len(loaded) == 1
    assert loaded[0].refused_downgrade is True
    assert loaded[0].final_outcome == "refused_downgrade"


def test_high_risk_refuses_downgrade_when_gemini_s2b_handler_raises(
    tmp_path: Path,
) -> None:
    def failing_s2b(_: CascadeRequest) -> dict[str, Any]:
        raise RuntimeError("s2b endpoint unavailable")

    router = _make_router(tmp_path, s2b_handler=failing_s2b)
    req = CascadeRequest(
        task_id="refuse-s2b-raise",
        prompt="Critical schema migration",
        risk_tier="critical",
    )

    result = router.route(req)

    assert result.ok is False
    assert result.entry.resolved is False
    assert result.entry.final_outcome == "refused_downgrade"
    assert result.entry.refused_downgrade is True
    assert len(result.downgrade_refusals) >= 1
    assert isinstance(result.downgrade_refusals[0], DowngradeRefusalRecord)
    assert router.meter.load_entries()[-1].refused_downgrade is True


def test_escalation_ignores_file_count_metadata_and_has_no_file_count_fields(
    tmp_path: Path,
) -> None:
    field_names = {f.name for f in dataclasses.fields(CascadeRequest)}
    assert "file_count" not in field_names
    assert "max_files" not in field_names
    assert "num_files" not in field_names

    router = _make_router(tmp_path)
    req = CascadeRequest(
        task_id="no-file-count-rot",
        prompt="Apply deterministic license header rule",
        risk_tier="low",
        deterministic_rule_match=True,
        safety_check=True,
        semantic_ambiguity=0.0,
        cross_subsystem_coupling=0.0,
        metadata={"file_count": 200, "num_files": 500, "max_files": 1},
    )

    result = router.route(req)
    assert result.ok is True
    assert result.entry.resolved is True
    assert result.entry.selected_substrate == SUBSTRATE_BLOOD_S0
    assert len(result.hops) == 1


def test_pareto_meter_persistence_frontier_and_summary(tmp_path: Path) -> None:
    meter_path = tmp_path / "meter.jsonl"
    meter = ParetoMeter(meter_path=meter_path)

    # Missing file resilience
    assert meter.load_entries() == []
    empty_summary = meter.summarize()
    assert empty_summary["total_tasks"] == 0
    assert empty_summary["daily_budget_usd"] is None

    # Empty file resilience
    meter_path.write_text("\n\n", encoding="utf-8")
    assert meter.load_entries() == []

    e_s0 = _make_entry(
        entry_id="e1",
        task_id="t1",
        selected_substrate=SUBSTRATE_BLOOD_S0,
        cost_usd=0.0,
        quality_score=0.90,
        latency_ms=2.0,
        resolved=True,
        escalation_chain=(SUBSTRATE_BLOOD_S0,),
        hosted_api=False,
    )
    # Dominated by e_s0 (higher cost, lower quality)
    e_dom = _make_entry(
        entry_id="e2",
        task_id="t2",
        selected_substrate=SUBSTRATE_JEV_S1,
        cost_usd=0.02,
        quality_score=0.80,
        latency_ms=100.0,
        resolved=True,
        escalation_chain=(SUBSTRATE_BLOOD_S0, SUBSTRATE_JEV_S1),
        hosted_api=True,
    )
    e_s2b = _make_entry(
        entry_id="e3",
        task_id="t3",
        selected_substrate=SUBSTRATE_GEMINI_S2B,
        cost_usd=0.05,
        quality_score=0.98,
        latency_ms=900.0,
        resolved=True,
        escalation_chain=(SUBSTRATE_BLOOD_S0, SUBSTRATE_JEV_S1, SUBSTRATE_GEMINI_S2B),
        hosted_api=True,
    )
    e_cache = _make_entry(
        entry_id="e4",
        task_id="t4",
        selected_substrate=SUBSTRATE_DEEPSEEK_S2A,
        cost_usd=0.001,
        quality_score=0.92,
        latency_ms=15.0,
        resolved=True,
        escalation_chain=(
            SUBSTRATE_BLOOD_S0,
            SUBSTRATE_JEV_S1,
            SUBSTRATE_DEEPSEEK_S2A,
        ),
        hosted_api=False,
        cache_hit=True,
    )
    e_ref = _make_entry(
        entry_id="e5",
        task_id="t5",
        selected_substrate=SUBSTRATE_GEMINI_S2B,
        cost_usd=0.01,
        quality_score=0.0,
        latency_ms=40.0,
        resolved=False,
        final_outcome="refused_downgrade",
        escalation_chain=(SUBSTRATE_BLOOD_S0, SUBSTRATE_GEMINI_S2B),
        hosted_api=True,
        refused_downgrade=True,
    )

    for entry in (e_s0, e_dom, e_s2b, e_cache, e_ref):
        meter.record(entry)

    reloaded = meter.load_entries()
    assert len(reloaded) == 5
    assert [e.entry_id for e in meter.load_entries(limit=2)] == ["e4", "e5"]

    frontier = compute_pareto_frontier(reloaded)
    frontier_ids = {e.entry_id for e in frontier}
    assert "e1" in frontier_ids
    assert "e3" in frontier_ids
    assert "e4" in frontier_ids
    assert "e2" not in frontier_ids
    assert "e5" not in frontier_ids

    summary = meter.summarize()
    assert summary["total_tasks"] == 5
    assert summary["s0_deflected_count"] == 1
    assert summary["s0_deflection_rate"] == pytest.approx(0.2)
    assert summary["substrate_counts"][SUBSTRATE_BLOOD_S0] == 1
    assert summary["substrate_counts"][SUBSTRATE_GEMINI_S2B] == 2
    assert SUBSTRATE_BLOOD_S0 in summary["substrate_breakdown"]
    assert summary["total_cost_usd"] == pytest.approx(0.081)
    assert summary["mean_cost_usd"] == pytest.approx(0.081 / 5)
    assert summary["mean_latency_ms"] == pytest.approx((2 + 100 + 900 + 15 + 40) / 5)
    assert summary["mean_quality_score"] == pytest.approx(
        (0.90 + 0.80 + 0.98 + 0.92 + 0.0) / 5
    )
    assert summary["cache_hits"] == 1
    assert summary["cache_hit_rate"] == pytest.approx(0.2)
    assert summary["hosted_api_calls"] == 3
    assert summary["downgrade_refusal_count"] == 1
    assert summary["escalation_rate"] == pytest.approx(0.8)
    assert len(summary["pareto_frontier"]) == 3
    assert summary["daily_budget_usd"] is None


def test_receipt_and_result_round_trip_and_factory(tmp_path: Path) -> None:
    assert SUBSTRATE_RANK[SUBSTRATE_BLOOD_S0] < SUBSTRATE_RANK[SUBSTRATE_JEV_S1]
    assert SUBSTRATE_RANK[SUBSTRATE_JEV_S1] < SUBSTRATE_RANK[SUBSTRATE_DEEPSEEK_S2A]
    assert SUBSTRATE_RANK[SUBSTRATE_DEEPSEEK_S2A] < SUBSTRATE_RANK[SUBSTRATE_GEMINI_S2B]
    assert "critical" in RISK_TIERS
    assert SUBSTRATE_GEMINI_S2B in ALL_SUBSTRATES

    router = build_default_cascade_router(
        meter_path=tmp_path / "factory_meter.jsonl",
        cache_dir=tmp_path / "factory_cache",
    )
    req = CascadeRequest(
        task_id="rt-1",
        prompt="Deterministic check",
        risk_tier="low",
        deterministic_rule_match=True,
    )
    res = router.route(req)
    assert CascadeRequest.from_dict(req.to_dict()) == req
    assert CascadeResult.from_dict(res.to_dict()) == res


def test_cli_cell_discovery_and_end_to_end_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    cells = discover_cli_cells()
    cell_names = [getattr(c, "__name__", "") for c in cells]
    assert any("cascade_router_cell" in name for name in cell_names)

    meter_path = tmp_path / "cli_meter.jsonl"
    cache_dir = tmp_path / "cli_cache"

    # 1. route -> success (exit 0)
    rc_route = cli_main(
        [
            "cascade",
            "route",
            "--task-id",
            "cli-s0-1",
            "--prompt",
            "Deterministic rename",
            "--risk-tier",
            "low",
            "--deterministic",
            "--meter-path",
            str(meter_path),
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc_route == 0
    route_payload = json.loads(capsys.readouterr().out)
    assert route_payload["ok"] is True
    assert route_payload["selected_substrate"] == SUBSTRATE_BLOOD_S0
    assert route_payload["cost_usd"] == 0.0
    assert route_payload["daily_budget_usd"] is None

    # 2. route -> refused_downgrade (exit 2)
    rc_refuse = cli_main(
        [
            "cascade",
            "route",
            "--task-id",
            "cli-refuse-1",
            "--prompt",
            "High-risk production auth change",
            "--risk-tier",
            "high",
            "--available",
            f"{SUBSTRATE_BLOOD_S0},{SUBSTRATE_JEV_S1},{SUBSTRATE_DEEPSEEK_S2A}",
            "--meter-path",
            str(meter_path),
            "--cache-dir",
            str(cache_dir),
            "--json",
        ]
    )
    assert rc_refuse == 2
    refuse_payload = json.loads(capsys.readouterr().out)
    assert refuse_payload["ok"] is False
    assert refuse_payload["final_outcome"] == "refused_downgrade"
    assert refuse_payload["refused_downgrade"] is True
    assert refuse_payload["daily_budget_usd"] is None

    # 3. meter (exit 0)
    rc_meter = cli_main(
        [
            "cascade",
            "meter",
            "--meter-path",
            str(meter_path),
            "--limit",
            "10",
            "--json",
        ]
    )
    assert rc_meter == 0
    meter_payload = json.loads(capsys.readouterr().out)
    assert meter_payload["ok"] is True
    assert meter_payload["count"] == 2
    assert len(meter_payload["entries"]) == 2

    # 4. report (exit 0)
    rc_report = cli_main(
        [
            "cascade",
            "report",
            "--meter-path",
            str(meter_path),
            "--json",
        ]
    )
    assert rc_report == 0
    report_payload = json.loads(capsys.readouterr().out)
    assert report_payload["ok"] is True
    assert report_payload["total_tasks"] == 2
    assert report_payload["s0_deflected_count"] == 1
    assert report_payload["downgrade_refusal_count"] == 1
    assert report_payload["daily_budget_usd"] is None
