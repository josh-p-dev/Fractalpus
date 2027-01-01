"""Behavioral tests for WW-2: 3-Gear Pareto Uplift Scoring (#7319)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fractalpus.consolidation.expensive_success import (
    evaluate_expensive_success,
    fit_pareto_cost_band,
    scan_expensive_successes,
)
from fractalpus.economics.live_compounding_dashboard import (
    ReceiptRecord,
    _normalize_tier,
    build_dashboard_snapshot,
    render_dashboard_markdown,
    resolve_tier_models,
)
from fractalpus.octopus_bootstrap.day0 import (
    THREE_GEAR_PROFILE,
    THREE_GEAR_TIERS,
    awaken_repo_day0,
)


def _baseline_records() -> list[dict[str, Any]]:
    return [
        {"task_id": "t1", "exit_code": 0, "retries": 0, "turns": 2, "tokens": 2000},
        {"task_id": "t2", "exit_code": 0, "retries": 1, "turns": 3, "tokens": 3000},
        {"task_id": "t3", "exit_code": 0, "retries": 0, "turns": 4, "tokens": 4000},
    ]


def test_expensive_success_within_band_holds_without_uplift() -> None:
    band = fit_pareto_cost_band(_baseline_records())
    ev = evaluate_expensive_success(
        {"task_id": "ok-fast", "exit_code": 0, "retries": 0, "turns": 2, "tokens": 2500},
        pareto_band=band,
    )
    assert ev["decision"] == "hold"
    assert ev["outcome"] == "hold"
    assert ev["recommended_gear_profile"] == "hold_within_band"
    assert ev["target_pipeline"] == "none"
    assert ev["pareto_uplift_tiers"] == []


def test_expensive_success_promotes_to_three_gear_pareto_uplift() -> None:
    band = fit_pareto_cost_band(_baseline_records())
    seen_payloads: list[dict[str, Any]] = []

    def _approve(payload: dict[str, Any]) -> dict[str, Any]:
        seen_payloads.append(payload)
        return {"verdict": "act", "covers_goal": True}

    ev = evaluate_expensive_success(
        {
            "task_id": "slow-win",
            "exit_code": 0,
            "retries": 3,
            "turns": 15,
            "tokens": 28000,
            "avoidable_escalations": 2,
        },
        judge_fn=_approve,
        pareto_band=band,
    )
    assert ev["decision"] == "act"
    assert ev["recommended_action"] == "promote_to_three_gear_pareto_uplift"
    assert ev["recommended_gear_profile"] == "3gear_pareto_uplift"
    assert "s0" in ev["pareto_uplift_tiers"]
    assert "s1_jev" in ev["pareto_uplift_tiers"]
    assert "s2_deepseek_floor" in ev["pareto_uplift_tiers"]
    assert "subscription_harness" in ev["pareto_uplift_tiers"]
    assert ev["target_pipeline"] == "+".join(ev["pareto_uplift_tiers"])
    assert len(seen_payloads) == 1
    assert "3-Gear Pareto Uplift" in seen_payloads[0]["question"]


def test_expensive_success_retries_only_uses_core_three_gear_tiers() -> None:
    band = fit_pareto_cost_band(_baseline_records())
    ev = evaluate_expensive_success(
        {"task_id": "retry-win", "exit_code": 0, "retries": 5, "turns": 2, "tokens": 2000},
        judge_fn=lambda _p: {"verdict": "proceed", "covers_goal": True},
        pareto_band=band,
    )
    assert ev["decision"] == "act"
    assert ev["pareto_uplift_tiers"] == ["s0", "s1_jev", "s2_deepseek_floor"]


def test_expensive_success_no_judge_escalates_and_reject_holds() -> None:
    band = fit_pareto_cost_band(_baseline_records())
    expensive = {
        "task_id": "exp-1",
        "exit_code": 0,
        "retries": 4,
        "turns": 12,
        "tokens": 20000,
    }
    esc = evaluate_expensive_success(expensive, judge_fn=None, pareto_band=band)
    assert esc["decision"] == "escalate"
    assert esc["recommended_gear_profile"] == "structural_rsi_escalation"

    rej = evaluate_expensive_success(
        expensive,
        judge_fn=lambda _p: {"verdict": "hold", "missing_safety_gate": True},
        pareto_band=band,
    )
    assert rej["decision"] == "hold"
    assert rej["recommended_gear_profile"] == "hold_no_uplift"
    assert rej["pareto_uplift_tiers"] == []


def test_scan_expensive_successes_reports_pareto_uplift_summary(tmp_path: Path) -> None:
    records = _baseline_records() + [
        {"task_id": "heavy", "exit_code": 0, "retries": 4, "turns": 20, "tokens": 45000}
    ]
    report = scan_expensive_successes(
        tmp_path,
        records=records,
        judge_fn=lambda _p: {"verdict": "act", "covers_goal": True},
    )
    assert report["expensive_success_count"] == 1
    assert report["pareto_uplift_count"] == 1
    assert report["recommended_gear_profile"] == "3gear_pareto_uplift"


def test_day0_awakening_seeds_three_gear_smartscripts_and_readiness(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
    (tmp_path / "app.py").write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")

    result = awaken_repo_day0(tmp_path, budget_seconds=10.0)
    assert result.three_gear_readiness["gear_profile"] == THREE_GEAR_PROFILE
    assert result.three_gear_readiness["pareto_uplift_tiers"] == list(THREE_GEAR_TIERS)
    assert result.three_gear_readiness["s0_ready"] is True
    assert result.three_gear_readiness["s1_jev_ready"] is True
    assert result.three_gear_readiness["s2_deepseek_floor_ready"] is True
    assert result.three_gear_readiness["subscription_harness_ready"] is True
    assert result.to_dict()["three_gear_readiness"]["gear_profile"] == THREE_GEAR_PROFILE

    assert result.smartscripts_seeded
    first_skill = result.smartscripts_seeded[0]
    active_data = json.loads(
        (tmp_path / ".ops" / "smartscripts" / first_skill / "active.json").read_text(encoding="utf-8")
    )
    manifest_data = json.loads(
        (tmp_path / ".ops" / "smartscripts" / first_skill / "v1.manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert active_data["gear_profile"] == THREE_GEAR_PROFILE
    assert manifest_data["gear_profile"] == THREE_GEAR_PROFILE
    assert "subscription_harness" in manifest_data["pareto_uplift_tiers"]

    tablet_text = (tmp_path / ".ops" / "arrival_tablet.md").read_text(encoding="utf-8")
    assert "3-Gear SmartScripts" in tablet_text

    second = awaken_repo_day0(tmp_path, budget_seconds=10.0)
    assert second.smartscripts_seeded == []
    assert set(result.smartscripts_seeded).issubset(set(second.smartscripts_preserved))


def test_dashboard_tracks_subscription_harness_and_three_gear_pareto_summary() -> None:
    models = resolve_tier_models()
    assert "subscription_harness" in models

    assert _normalize_tier("subscription_harness", "s1") == "subscription_harness"
    assert _normalize_tier("subscription", "s1") == "subscription_harness"
    assert _normalize_tier("harness", "s1") == "subscription_harness"
    assert _normalize_tier("subsidized", "s1") == "subscription_harness"

    receipts = [
        ReceiptRecord(repo_label="repo-a", source="s0_blood", tier="s0", timestamp=1000.0, cost_usd=0.0, baseline_cost_usd=0.01),
        ReceiptRecord(repo_label="repo-a", source="hosted_jev", tier="s1", timestamp=1010.0, cost_usd=0.002, baseline_cost_usd=0.02),
        ReceiptRecord(repo_label="repo-a", source="s2_floor_cache", tier="s2", timestamp=1020.0, cost_usd=0.005, baseline_cost_usd=0.05),
        ReceiptRecord(
            repo_label="repo-a",
            source="harness",
            tier="subscription_harness",
            timestamp=1030.0,
            cost_usd=0.0,
            baseline_cost_usd=0.10,
            prs_merged=1,
        ),
        ReceiptRecord(
            repo_label="repo-a",
            source="smartscript",
            tier="smartscript",
            timestamp=1040.0,
            cost_usd=0.0,
            baseline_cost_usd=0.02,
            smartscript_reused=True,
            smartscript_zero_dollar_hit=True,
        ),
    ]
    snap = build_dashboard_snapshot([], explicit_receipts=receipts)
    assert snap.tier_mix.subscription_harness_count == 1
    assert abs(snap.tier_mix.subscription_harness_share - 0.2) < 1e-9
    assert abs(snap.tier_mix.three_gear_coverage_share - 0.8) < 1e-9

    summary = snap.three_gear_pareto_summary
    assert summary["framing"] == "3gear_pareto_uplift"
    assert summary["pareto_uplift_ready"] is True
    assert set(summary["three_gear_tiers_active"]) == {"s0", "s1", "s2", "subscription_harness"}

    md = render_dashboard_markdown(snap)
    assert "3-Gear Pareto Uplift Coverage:" in md
    assert "| Subscription Harness |" in md
