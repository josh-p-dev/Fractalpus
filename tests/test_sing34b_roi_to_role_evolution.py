"""Behavioral tests for SmartScript ROI-to-specialist-role evolution feedback loop."""

from __future__ import annotations

import json
import pathlib

from fractalpus.roles.evolver import (
    MAX_ROLE_CHARS,
    check_immutable_kernel_guard,
    evolve_role,
    maybe_evolve_roles,
    mint_role,
    recommend_role_smartscript_upgrades,
)
from fractalpus.roles.smartscript_roi_feedback import (
    SmartScriptRoiMetric,
    compute_smartscript_roi_metrics,
    render_roi_smartscript_recommendations,
)
from fractalpus.smartscripts.ledger_bridge import record_execution_outcome


def _record(
    repo_root: pathlib.Path,
    *,
    skill_id: str,
    exec_id: str,
    success: bool,
    verified: bool = False,
    tokens_saved: int = 0,
    baseline_latency_ms: float = 4500.0,
    latency_ms: float = 500.0,
    execution_mode: str = "live",
    provenance: str = "live",
) -> None:
    receipt = {
        "skill_id": skill_id,
        "version": 1,
        "execution_id": exec_id,
        "receipt_id": f"rcpt-{exec_id}",
        "execution_mode": execution_mode,
        "provenance": provenance,
        "success": success,
        "verified": verified,
        "tokens_saved": tokens_saved,
        "baseline_latency_ms": baseline_latency_ms,
        "latency_ms": latency_ms,
    }
    record_execution_outcome(repo_root, receipt)


def test_empty_repo_degrades_honestly_with_zero_fabrication(
    tmp_path: pathlib.Path,
) -> None:
    roi = compute_smartscript_roi_metrics(tmp_path)
    assert roi == {
        "has_evidence": False,
        "total_skills_scored": 0,
        "metrics": [],
        "recommended_smartscripts": [],
    }

    upgrades = recommend_role_smartscript_upgrades(tmp_path)
    assert upgrades["has_evidence"] is False
    assert upgrades["total_skills_scored"] == 0
    assert upgrades["metrics"] == []
    assert upgrades["recommended_smartscripts"] == []
    assert upgrades["snippet"] == ""

    result = maybe_evolve_roles(tmp_path)
    assert result["ran"] is True
    assert result["evolution_candidates"] == []
    assert result["pruned_count"] == 0
    assert result["pruned"] == []
    assert result["smartscript_roi_has_evidence"] is False
    assert result["recommended_smartscripts"] == []
    assert result["smartscript_upgrade_snippet"] == ""


def test_real_execution_receipts_rank_by_roi_and_exclude_failing_skills(
    tmp_path: pathlib.Path,
) -> None:
    # High-ROI skill: 3/3 effective & verified, large token & latency savings
    for idx in range(3):
        _record(
            tmp_path,
            skill_id="fast-verify",
            exec_id=f"fv-{idx}",
            success=True,
            verified=True,
            tokens_saved=1200,
            baseline_latency_ms=5000.0,
            latency_ms=500.0,
        )

    # Medium-ROI skill: 2/2 effective, 1 verified, modest savings
    _record(
        tmp_path,
        skill_id="mid-helper",
        exec_id="mh-0",
        success=True,
        verified=True,
        tokens_saved=200,
        baseline_latency_ms=2000.0,
        latency_ms=1000.0,
    )
    _record(
        tmp_path,
        skill_id="mid-helper",
        exec_id="mh-1",
        success=True,
        verified=False,
        tokens_saved=200,
        baseline_latency_ms=2000.0,
        latency_ms=1000.0,
    )

    # Low-ROI flaky skill: 1/3 effective (below default 0.5 threshold)
    _record(
        tmp_path,
        skill_id="flaky-skill",
        exec_id="fl-0",
        success=True,
        verified=False,
        tokens_saved=100,
        baseline_latency_ms=2000.0,
        latency_ms=1500.0,
    )
    for idx in (1, 2):
        _record(
            tmp_path,
            skill_id="flaky-skill",
            exec_id=f"fl-{idx}",
            success=False,
            verified=False,
            tokens_saved=999,
            baseline_latency_ms=5000.0,
            latency_ms=500.0,
        )

    # Completely failing skill: 0/2 effective -> roi_score must be 0.0
    for idx in range(2):
        _record(
            tmp_path,
            skill_id="broken-skill",
            exec_id=f"br-{idx}",
            success=False,
            verified=False,
            tokens_saved=5000,
            baseline_latency_ms=9000.0,
            latency_ms=100.0,
        )

    roi = compute_smartscript_roi_metrics(tmp_path)
    assert roi["has_evidence"] is True
    assert roi["total_skills_scored"] == 4

    by_id = {m["skill_id"]: m for m in roi["metrics"]}
    ranked_ids = [m["skill_id"] for m in roi["metrics"]]
    assert ranked_ids == ["fast-verify", "mid-helper", "flaky-skill", "broken-skill"]

    fv = by_id["fast-verify"]
    assert fv["invoked"] == 3
    assert fv["effective"] == 3
    assert fv["verified"] == 3
    assert fv["effective_rate"] == 1.0
    assert fv["saved_tokens"] == 3600
    assert fv["saved_ms"] == 13500.0
    assert fv["roi_score"] > by_id["mid-helper"]["roi_score"]

    mh = by_id["mid-helper"]
    assert mh["invoked"] == 2
    assert mh["effective"] == 2
    assert mh["verified"] == 1
    assert mh["effective_rate"] == 1.0
    assert mh["saved_tokens"] == 400
    assert mh["saved_ms"] == 2000.0

    fl = by_id["flaky-skill"]
    assert fl["invoked"] == 3
    assert fl["effective"] == 1
    assert fl["effective_rate"] == round(1 / 3, 6)
    assert fl["saved_tokens"] == 100
    assert fl["saved_ms"] == 500.0

    br = by_id["broken-skill"]
    assert br["invoked"] == 2
    assert br["effective"] == 0
    assert br["effective_rate"] == 0.0
    assert br["saved_tokens"] == 0
    assert br["saved_ms"] == 0.0
    assert br["saved_usd"] == 0.0
    assert br["roi_score"] == 0.0

    rec_ids = [m["skill_id"] for m in roi["recommended_smartscripts"]]
    assert rec_ids == ["fast-verify", "mid-helper"]

    # Respects top_n when caller passes a display limit
    limited = compute_smartscript_roi_metrics(tmp_path, top_n=1)
    assert [m["skill_id"] for m in limited["recommended_smartscripts"]] == [
        "fast-verify"
    ]

    # Respects min_invocations filter
    min_inv = compute_smartscript_roi_metrics(tmp_path, min_invocations=3)
    assert [m["skill_id"] for m in min_inv["recommended_smartscripts"]] == [
        "fast-verify"
    ]

    # Dataclass round-trip check
    sample = SmartScriptRoiMetric(**fv)
    assert sample.to_dict() == fv


def test_dry_run_and_synthetic_receipts_produce_zero_roi(
    tmp_path: pathlib.Path,
) -> None:
    _record(
        tmp_path,
        skill_id="dry-only",
        exec_id="dry-1",
        success=True,
        verified=True,
        tokens_saved=5000,
        baseline_latency_ms=8000.0,
        latency_ms=100.0,
        execution_mode="dry_run",
    )
    _record(
        tmp_path,
        skill_id="synth-only",
        exec_id="syn-1",
        success=True,
        verified=True,
        tokens_saved=5000,
        baseline_latency_ms=8000.0,
        latency_ms=100.0,
        provenance="synthetic",
    )

    roi = compute_smartscript_roi_metrics(tmp_path)
    # dry_run emits zero ledger events; synthetic emits invoked-only with zero ROI.
    assert roi["recommended_smartscripts"] == []
    by_id = {m["skill_id"]: m for m in roi["metrics"]}
    assert "dry-only" not in by_id
    if "synth-only" in by_id:
        syn = by_id["synth-only"]
        assert syn["effective"] == 0
        assert syn["verified"] == 0
        assert syn["saved_tokens"] == 0
        assert syn["saved_ms"] == 0.0
        assert syn["saved_usd"] == 0.0
        assert syn["roi_score"] == 0.0


def test_maybe_evolve_roles_surfaces_proven_smartscripts_safely(
    tmp_path: pathlib.Path,
) -> None:
    _record(
        tmp_path,
        skill_id="pre-pr-verify",
        exec_id="ppv-1",
        success=True,
        verified=True,
        tokens_saved=900,
        baseline_latency_ms=6000.0,
        latency_ms=1200.0,
    )
    _record(
        tmp_path,
        skill_id="pre-pr-verify",
        exec_id="ppv-2",
        success=True,
        verified=True,
        tokens_saved=1100,
        baseline_latency_ms=6000.0,
        latency_ms=1000.0,
    )

    result = maybe_evolve_roles(tmp_path)
    assert result["ran"] is True
    assert "evolution_candidates" in result
    assert "pruned_count" in result
    assert "pruned" in result
    assert result["smartscript_roi_has_evidence"] is True
    assert len(result["recommended_smartscripts"]) == 1
    assert result["recommended_smartscripts"][0]["skill_id"] == "pre-pr-verify"

    snippet = result["smartscript_upgrade_snippet"]
    assert "pre-pr-verify" in snippet
    assert "2000tok" in snippet
    assert len(snippet) <= MAX_ROLE_CHARS
    assert check_immutable_kernel_guard(snippet) == []

    # Verify evolve_role persists recommended_smartscripts in evolution_receipt.json
    mint_role(
        tmp_path,
        slug="verify-specialist",
        body="Run targeted verification before opening PRs.",
    )
    evo = evolve_role(
        tmp_path,
        role_id="verify-specialist",
        candidate_body="Run targeted verification and prefer proven SmartScripts.",
        baseline_metric=0.70,
        candidate_metric=0.90,
        parent_sha="abc1234",
        reason="Attach proven ROI SmartScript recommendations",
        net_token_delta=-10.0,
        recommended_smartscripts=result["recommended_smartscripts"],
    )
    assert evo["promoted"] is True
    receipt_data = json.loads(
        pathlib.Path(evo["receipt_path"]).read_text(encoding="utf-8")
    )
    assert receipt_data["recommended_smartscripts"][0]["skill_id"] == "pre-pr-verify"


def test_render_roi_smartscript_recommendations_bounds_and_empty() -> None:
    assert render_roi_smartscript_recommendations([]) == ""
    assert (
        render_roi_smartscript_recommendations(
            [
                {
                    "skill_id": "alpha",
                    "effective_rate": 1.0,
                    "saved_tokens": 500,
                    "saved_ms": 1500.0,
                    "roi_score": 1.85,
                }
            ],
            max_chars=0,
        )
        == ""
    )

    many = [
        {
            "skill_id": f"skill-{idx}-long-name",
            "effective_rate": 1.0,
            "saved_tokens": 1000 + idx,
            "saved_ms": 2000.0,
            "roi_score": 1.5,
        }
        for idx in range(20)
    ]
    rendered = render_roi_smartscript_recommendations(many, max_chars=180)
    assert len(rendered) <= 180
    assert rendered.startswith("### Proven High-ROI SmartScripts")
    assert "skill-0-long-name" in rendered
