"""Behavioral edge-case tests for roadmap_track_layer and p3_trial_harness."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest

from fractalpus.board_cells.roadmap_track_layer import (
    build_replenishment_plan,
    check_and_emit_runway_alert,
    deduplicate_candidates,
    harvest_organ_wiring_signals,
    scrub_proposal_bucket_a,
)
from fractalpus.epistemic.p3_trial_harness import (
    ARMS,
    P3TrialHarness,
    TrialAssignment,
    TrialOpportunity,
    TrialOutcome,
)

# ---------------------------------------------------------------------------
# roadmap_track_layer edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_threshold",
    [math.nan, math.inf, -math.inf, -0.1, 1.1],
)
def test_deduplicate_candidates_rejects_invalid_title_overlap_threshold(
    bad_threshold: float,
) -> None:
    with pytest.raises(ValueError, match="title_overlap_threshold"):
        deduplicate_candidates(
            [],
            [],
            title_overlap_threshold=bad_threshold,
            combined_overlap_threshold=0.6,
        )


@pytest.mark.parametrize(
    "bad_threshold",
    [math.nan, math.inf, -math.inf, -0.1, 1.1],
)
def test_deduplicate_candidates_rejects_invalid_combined_overlap_threshold(
    bad_threshold: float,
) -> None:
    with pytest.raises(ValueError, match="combined_overlap_threshold"):
        deduplicate_candidates(
            [],
            [],
            title_overlap_threshold=0.55,
            combined_overlap_threshold=bad_threshold,
        )


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf])
def test_build_replenishment_plan_rejects_non_finite_harvester_timeout(
    tmp_path: Path,
    bad_timeout: float,
) -> None:
    with pytest.raises(ValueError):
        build_replenishment_plan(
            repo="owner/repo",
            repo_root=tmp_path,
            ops_dir=tmp_path / ".ops",
            open_issues=[],
            closed_issues=[],
            signals=["mission"],
            harvester_timeout_s=bad_timeout,
        )


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf])
def test_harvest_organ_wiring_signals_rejects_non_finite_timeout(
    tmp_path: Path,
    bad_timeout: float,
) -> None:
    with pytest.raises(ValueError):
        harvest_organ_wiring_signals(tmp_path, timeout_s=bad_timeout)


def test_build_replenishment_plan_marks_timed_out_harvester_degraded(
    tmp_path: Path,
) -> None:
    def slow_wiring_runner(_cmd: list[str]) -> str:
        time.sleep(1.0)
        return json.dumps({"findings": []})

    plan = build_replenishment_plan(
        repo="owner/repo",
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        open_issues=[],
        closed_issues=[],
        signals=["organ_wiring"],
        harvester_timeout_s=0.25,
        wiring_runner=slow_wiring_runner,
    )
    stats = plan["signals"]["organ_wiring"]
    assert stats["status"] == "degraded"
    assert stats["reason"] == "timeout"
    assert stats["status"] != "ok"


@pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf])
def test_check_and_emit_runway_alert_preserves_existing_alert_on_non_finite_timeout(
    tmp_path: Path,
    bad_timeout: float,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    alert_path = ops_dir / "board_runway_alert.json"
    original_payload = json.dumps({"signal": "BOARD_LOW_RUNWAY", "deficit": 3})
    alert_path.write_text(original_payload, encoding="utf-8")

    result = check_and_emit_runway_alert(
        "owner/repo",
        repo_root=tmp_path,
        ops_dir=ops_dir,
        run_gh_fn=lambda _args: json.dumps([]),
        timeout_s=bad_timeout,
    )
    assert result is None
    assert alert_path.is_file()
    assert alert_path.read_text(encoding="utf-8") == original_payload


@pytest.mark.parametrize(
    ("title", "body"),
    [
        ("Routine track", "## Level Contract\nInternal details."),
        ("Routine track", "See <USER_REQUEST>payload</USER_REQUEST>."),
        ("Routine track", "Note <SYSTEM_MESSAGE>hidden</SYSTEM_MESSAGE>."),
    ],
)
def test_scrub_proposal_bucket_a_rejects_private_prompt_markers(
    title: str,
    body: str,
) -> None:
    result = scrub_proposal_bucket_a(title, body)
    assert result["clean"] is False
    assert len(result["rejected_reasons"]) > 0


# ---------------------------------------------------------------------------
# p3_trial_harness edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_record_outcome_rejects_non_finite_gross_and_cost(
    tmp_path: Path,
    bad_value: float,
) -> None:
    harness = P3TrialHarness(tmp_path / "p3.jsonl", seed=51)
    opp = TrialOpportunity(opportunity_id="opp-nf-1", opportunity_class="cls-a")
    harness.assign(opp, provenance="synthetic_test")

    with pytest.raises(ValueError):
        harness.record_outcome(
            opp.opportunity_id,
            decision_changed=True,
            beneficial_outcome_verified=True,
            gross_benefit=bad_value,
            interruption_cost=1.0,
        )

    with pytest.raises(ValueError):
        harness.record_outcome(
            opp.opportunity_id,
            decision_changed=True,
            beneficial_outcome_verified=True,
            gross_benefit=5.0,
            interruption_cost=bad_value,
        )


def test_record_outcome_rejects_negative_interruption_cost(tmp_path: Path) -> None:
    harness = P3TrialHarness(tmp_path / "p3.jsonl", seed=51)
    opp = TrialOpportunity(opportunity_id="opp-neg-1", opportunity_class="cls-a")
    harness.assign(opp, provenance="synthetic_test")

    with pytest.raises(ValueError):
        harness.record_outcome(
            opp.opportunity_id,
            decision_changed=True,
            beneficial_outcome_verified=True,
            gross_benefit=5.0,
            interruption_cost=-0.01,
        )


def _valid_outcome_dict() -> dict[str, object]:
    return {
        "opportunity_id": "opp-1",
        "opportunity_class": "cls-a",
        "arm": ARMS[0],
        "decision_changed": True,
        "beneficial_outcome_verified": True,
        "gross_benefit": 10.0,
        "interruption_cost": 2.0,
        "dry_run": False,
        "synthetic": False,
        "credited_gross": 10.0,
        "net_benefit": 8.0,
        "effective": True,
        "null_work_rejected_reason": None,
        "notes": "",
    }


def test_trial_outcome_from_dict_rejects_unknown_arm() -> None:
    data = _valid_outcome_dict()
    data["arm"] = "not_a_real_arm"
    with pytest.raises(ValueError):
        TrialOutcome.from_dict(data)


@pytest.mark.parametrize(
    "field_name",
    ["gross_benefit", "interruption_cost", "credited_gross", "net_benefit"],
)
@pytest.mark.parametrize("bad_value", [math.nan, math.inf, -math.inf])
def test_trial_outcome_from_dict_rejects_non_finite_numeric_fields(
    field_name: str,
    bad_value: float,
) -> None:
    data = _valid_outcome_dict()
    data[field_name] = bad_value
    with pytest.raises(ValueError):
        TrialOutcome.from_dict(data)


@pytest.mark.parametrize(
    "override",
    [
        {"dry_run": True},
        {"synthetic": True},
        {"decision_changed": False},
        {"beneficial_outcome_verified": False},
        {"gross_benefit": 2.0, "interruption_cost": 2.0},
        {"gross_benefit": 1.0, "interruption_cost": 3.0},
    ],
)
def test_trial_outcome_from_dict_rejects_tampered_effective_true(
    override: dict[str, object],
) -> None:
    data = _valid_outcome_dict()
    data.update(override)
    data["effective"] = True
    with pytest.raises(ValueError):
        TrialOutcome.from_dict(data)


@pytest.mark.parametrize(
    "override",
    [
        {"block_index": -1},
        {"opportunity_id": ""},
        {"opportunity_id": "   "},
        {"opportunity_class": ""},
        {"opportunity_class": "   "},
    ],
)
def test_trial_assignment_from_dict_rejects_invalid_fields(
    override: dict[str, object],
) -> None:
    data: dict[str, object] = {
        "opportunity_id": "opp-1",
        "opportunity_class": "cls-a",
        "arm": ARMS[0],
        "block_index": 0,
    }
    data.update(override)
    with pytest.raises(ValueError):
        TrialAssignment.from_dict(data)


def test_evaluate_p3_underpowered_when_synthetic_and_dry_run_excluded(
    tmp_path: Path,
) -> None:
    harness = P3TrialHarness(tmp_path / "p3.jsonl", seed=51)
    min_n = 5
    # Create enough assignments to fill min_n per arm, but record only synthetic/dry_run.
    total = len(ARMS) * min_n
    for i in range(total):
        opp = TrialOpportunity(opportunity_id=f"opp-{i}", opportunity_class="cls-a")
        harness.assign(opp, provenance="synthetic_test")
        harness.record_outcome(
            opp.opportunity_id,
            decision_changed=True,
            beneficial_outcome_verified=True,
            gross_benefit=10.0,
            interruption_cost=1.0,
            dry_run=(i % 2 == 0),
            synthetic=(i % 2 == 1),
        )

    verdict = harness.evaluate_p3(min_n_per_arm=min_n, provenance="synthetic_test")
    assert verdict.verdict == "UNDERPOWERED"
    assert verdict.condition_1_passed is None
    assert verdict.condition_2_passed is None
    assert verdict.effective_total == 0
    for arm in ARMS:
        summary = verdict.arm_summaries[arm]
        assert summary.n_outcomes == 0
        assert summary.n_excluded == min_n
