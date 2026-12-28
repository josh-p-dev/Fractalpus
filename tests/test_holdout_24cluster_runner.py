"""Behavioral tests for the Gen 4 24-cluster 5-arm holdout crucible runner."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.crucible_gen4 import (
    CANONICAL_FIVE_ARMS,
    E_VALUE_CONFIRMATION_BAR,
    HOLDOUT_24CLUSTER_SCHEMA_VERSION,
    HOLDOUT_V2_SEAL_SHA256,
    BlindWitnessSubmission,
    HoldoutContaminationError,
    MatchedBudgetSpec,
    MatchedBudgetViolationError,
    build_crucible_v2_corpus,
    final_holdout_v2,
    run_24cluster_5arm_crucible,
    verify_24cluster_receipt_seal,
)
from fractalpus.octopus_ledger.emitter import PROVENANCE_SYNTHETIC

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_offline_24cluster_5arm_blinding_evalues_and_seal(tmp_path: Path) -> None:
    seen_submissions: list[BlindWitnessSubmission] = []

    def _null_and_strong_executor(cluster, arm_name, spec):
        # arm_b mirrors baseline (null arm -> e_value == 1.0 < 20.0).
        # arm_d solves every cluster (strong uplift -> e_value >= 20.0).
        if arm_name in ("arm_a_frozen_baseline", "arm_b_rsi_scars"):
            code = cluster.naive_solution
        elif arm_name == "arm_d_bon_mav_jev":
            code = cluster.canonical_solution
        elif arm_name == "arm_c_slim_tablet":
            code = cluster.canonical_solution if cluster.pillar == "unfamiliar_code_spec" else cluster.naive_solution
        else:
            code = cluster.naive_solution
        return {
            "model_id": spec.model_id,
            "output_text": code,
            "tokens_used": 1000,
            "wall_clock_s": 0.5,
        }

    def _inspecting_scorer(sub: BlindWitnessSubmission, cluster):
        seen_submissions.append(sub)
        # Strict blinding: witness_id and output must never reveal any arm name.
        assert isinstance(sub, BlindWitnessSubmission)
        assert sub.witness_id.startswith("w_")
        for arm in CANONICAL_FIVE_ARMS:
            assert arm not in sub.witness_id
            assert arm not in sub.cluster_id
            assert arm not in sub.output_text
        assert not hasattr(sub, "arm_name")
        assert not hasattr(sub, "model_id")
        return sub.output_text == cluster.canonical_solution

    budget = MatchedBudgetSpec(token_budget_per_cluster=4000, wall_clock_limit_s=30.0)
    receipt = run_24cluster_5arm_crucible(
        mode="offline",
        repo_root=tmp_path,
        budget_spec=budget,
        arm_executor=_null_and_strong_executor,
        blind_witness_scorer=_inspecting_scorer,
    )

    assert receipt.schema_version == HOLDOUT_24CLUSTER_SCHEMA_VERSION
    assert receipt.mode == "offline"
    assert receipt.provenance == PROVENANCE_SYNTHETIC
    assert receipt.confirmatory_valid is False
    assert receipt.holdout_seal_sha256 == HOLDOUT_V2_SEAL_SHA256
    assert receipt.cluster_count == 24
    assert receipt.arms == CANONICAL_FIVE_ARMS
    assert len(seen_submissions) == 24 * 5
    assert receipt.witness_blinding["blinded"] is True
    assert receipt.witness_blinding["submission_count"] == 24 * 5
    assert receipt.contamination_preflight["status"] == "CLEAN"

    # Matched budget accounting across all 5 arms.
    for arm in CANONICAL_FIVE_ARMS:
        summary = receipt.per_arm_summary[arm]
        assert summary["model_id"] == budget.model_id
        assert summary["total_tokens"] == 24 * 1000
        assert summary["total_wall_clock_s"] == pytest.approx(24 * 0.5)

    # Strong uplift arm confirms; null arm stays below bar.
    strong = receipt.pairwise_e_values["arm_d_bon_mav_jev_vs_arm_a_frozen_baseline"]
    assert strong["wins"] == 24
    assert strong["losses"] == 0
    assert strong["e_value"] >= E_VALUE_CONFIRMATION_BAR
    assert strong["confirmed"] is True

    null_arm = receipt.pairwise_e_values["arm_b_rsi_scars_vs_arm_a_frozen_baseline"]
    assert null_arm["wins"] == 0
    assert null_arm["losses"] == 0
    assert null_arm["e_value"] == pytest.approx(1.0)
    assert null_arm["e_value"] < E_VALUE_CONFIRMATION_BAR
    assert null_arm["confirmed"] is False

    assert verify_24cluster_receipt_seal(receipt) is True
    assert verify_24cluster_receipt_seal(receipt.to_dict()) is True


def test_receipt_tampering_invalidates_seal(tmp_path: Path) -> None:
    receipt = run_24cluster_5arm_crucible(mode="offline", repo_root=tmp_path)
    base = receipt.to_dict()
    assert verify_24cluster_receipt_seal(base) is True

    tampered_valid = copy.deepcopy(base)
    tampered_valid["confirmatory_valid"] = True
    assert verify_24cluster_receipt_seal(tampered_valid) is False

    tampered_summary = copy.deepcopy(base)
    tampered_summary["per_arm_summary"]["arm_a_frozen_baseline"]["pass_count"] = 24
    assert verify_24cluster_receipt_seal(tampered_summary) is False

    tampered_e = copy.deepcopy(base)
    tampered_e["pairwise_e_values"]["arm_b_rsi_scars_vs_arm_a_frozen_baseline"]["e_value"] = 999.0
    assert verify_24cluster_receipt_seal(tampered_e) is False

    tampered_count = copy.deepcopy(base)
    tampered_count["cluster_count"] = 12
    assert verify_24cluster_receipt_seal(tampered_count) is False


@pytest.mark.parametrize(
    "override",
    [
        {"model_id": "wrong/model-id"},
        {"tokens_used": 9999},
        {"wall_clock_s": 999.0},
    ],
)
def test_matched_budget_violations_fail_closed(tmp_path: Path, override: dict) -> None:
    budget = MatchedBudgetSpec(token_budget_per_cluster=2000, wall_clock_limit_s=10.0)
    clusters = build_crucible_v2_corpus()[:1]

    def _bad_executor(cluster, arm_name, spec):
        payload = {
            "model_id": spec.model_id,
            "output_text": cluster.naive_solution,
            "tokens_used": 500,
            "wall_clock_s": 1.0,
        }
        if arm_name == "arm_b_rsi_scars":
            payload.update(override)
        return payload

    with pytest.raises(MatchedBudgetViolationError):
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            budget_spec=budget,
            clusters=clusters,
            arm_executor=_bad_executor,
        )


def test_contamination_preflight_blocks_before_any_scoring(tmp_path: Path) -> None:
    holdout_item = next(iter(final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)))
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    graveyard = ops_dir / "graveyard.jsonl"
    graveyard.write_text(
        json.dumps({"cluster_id": holdout_item.cluster_id, "note": holdout_item.task_prompt}) + "\n",
        encoding="utf-8",
    )

    executor_calls = 0
    scorer_calls = 0

    def _counting_executor(cluster, arm_name, spec):
        nonlocal executor_calls
        executor_calls += 1
        return {
            "model_id": spec.model_id,
            "output_text": cluster.naive_solution,
            "tokens_used": 100,
            "wall_clock_s": 0.1,
        }

    def _counting_scorer(sub, cluster):
        nonlocal scorer_calls
        scorer_calls += 1
        return 1.0

    with pytest.raises(HoldoutContaminationError):
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            arm_executor=_counting_executor,
            blind_witness_scorer=_counting_scorer,
        )

    assert executor_calls == 0
    assert scorer_calls == 0


def test_cli_offline_mode_emits_clean_sealed_receipt() -> None:
    script = _REPO_ROOT / "scripts" / "run_live_368_foom_crucible.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--mode", "offline", "--json"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    data = json.loads(proc.stdout)
    assert data["mode"] == "offline"
    assert data["confirmatory_valid"] is False
    assert data["contamination_preflight"]["status"] == "CLEAN"
    assert data["cluster_count"] == 24
    assert verify_24cluster_receipt_seal(data) is True
