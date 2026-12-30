"""Behavioral tests for P61 Gen-4 Crucible holdout contamination guard & 24-cluster runner."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crucible_gen4 import (
    CANONICAL_FIVE_ARMS,
    STATUS_CLEAN,
    STATUS_CONTAMINATED,
    BlindWitnessSubmission,
    ContaminationFinding,
    ContaminationScanReport,
    Holdout24ClusterReceipt,
    HoldoutContaminationError,
    HoldoutFingerprint,
    MatchedBudgetSpec,
    build_crucible_v2_corpus,
    build_holdout_fingerprints,
    compute_split_v2,
    final_holdout_v2,
    run_24cluster_5arm_crucible,
    scan_for_holdout_contamination,
    scan_payload_for_contamination,
    verify_24cluster_receipt_seal,
    verify_clean_holdout_preflight,
    verify_contamination_report_seal,
)
from fractalpus.crucible_gen4.holdout_24cluster_runner import compute_wilson_ci
from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
    HOLDOUT_V2_SEAL_SHA256,
    CrucibleClusterV2,
)


def _make_sentinel_holdout_item() -> dict[str, Any]:
    return {
        "cluster_id": "p61_sentinel_cluster_alpha",
        "task_id": "p61_sentinel_task_alpha",
        "task_prompt": (
            "SENTINEL_PROMPT_MARKER_9182 compute deterministic shard parity "
            "across rotating telemetry rings while rejecting malformed headers"
        ),
        "canonical_solution": (
            "def solve_sentinel_alpha(rings):\n"
            "    # SENTINEL_SOLUTION_SECRET_7741\n"
            "    return sum(r ^ 0x5A for r in rings if r >= 0)\n"
        ),
    }


def _seed_clean_ops_store(repo_root: Path) -> None:
    files = {
        ".ops/graveyard.jsonl": json.dumps(
            {"lesson": "validate boundary conditions before slicing"}
        )
        + "\n",
        ".ops/scars.json": json.dumps(
            [{"scar": "avoid mutating shared config dictionaries"}]
        ),
        ".ops/tablets/clean_tablet.json": json.dumps(
            {"id": "dev-tablet-clean", "note": "keep pure helpers stateless"}
        ),
        ".ops/smartscripts/clean_script.json": json.dumps(
            {"name": "summarize", "steps": ["collect", "format"]}
        ),
    }
    for rel_path, content in files.items():
        path = repo_root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# 1. Deterministic Contamination Leak Detection (Pre-Scoring) & Privacy
# ---------------------------------------------------------------------------


def test_detects_all_five_leak_types_including_solution_hash_and_preserves_privacy(
    tmp_path: Path,
) -> None:
    sentinel = _make_sentinel_holdout_item()
    fingerprints = build_holdout_fingerprints([sentinel])
    assert len(fingerprints) == 1
    fp = fingerprints[0]
    assert isinstance(fp, HoldoutFingerprint)
    assert len(fp.solution_sha256) == 64

    prompt_snippet = " ".join(sentinel["task_prompt"].split()[2:10])
    cases = [
        ("task_id_exact", f"leaked id reference: {sentinel['task_id']}"),
        ("task_id_hash", f"leaked task digest: {fp.task_id_sha256}"),
        ("prompt_hash", f"leaked prompt digest: {fp.prompt_sha256}"),
        ("prompt_ngram_match", f"recalled note: {prompt_snippet}"),
        ("solution_hash", f"leaked solution digest: {fp.solution_sha256}"),
        ("solution_hash", sentinel["canonical_solution"]),
    ]

    for idx, (expected_match_type, payload_text) in enumerate(cases):
        report = scan_payload_for_contamination(
            payload_text,
            fingerprints,
            store_kind="tablet",
            source_label=f"memory://case_{idx}",
            fail_closed=False,
        )
        assert isinstance(report, ContaminationScanReport)
        assert report.status == STATUS_CONTAMINATED
        assert verify_contamination_report_seal(report) is True
        match_types = {finding.match_type for finding in report.findings}
        assert expected_match_type in match_types
        assert all(isinstance(f, ContaminationFinding) for f in report.findings)

        # Privacy invariant: raw prompt & raw canonical solution never leak into report or exception.
        serialized_report = json.dumps(report.to_dict())
        assert "SENTINEL_PROMPT_MARKER_9182" not in serialized_report
        assert "SENTINEL_SOLUTION_SECRET_7741" not in serialized_report
        assert sentinel["task_prompt"] not in serialized_report
        assert sentinel["canonical_solution"] not in serialized_report

        with pytest.raises(HoldoutContaminationError) as exc_info:
            scan_payload_for_contamination(
                payload_text,
                fingerprints,
                store_kind="tablet",
                source_label=f"memory://case_{idx}",
                fail_closed=True,
            )
        err_text = str(exc_info.value)
        assert "SENTINEL_PROMPT_MARKER_9182" not in err_text
        assert "SENTINEL_SOLUTION_SECRET_7741" not in err_text

    # Also verify file-based scan detects normalized solution text in an RSI store.
    _seed_clean_ops_store(tmp_path)
    leaked_file = tmp_path / ".ops" / "tablets" / "leaked_solution.txt"
    leaked_file.write_text(sentinel["canonical_solution"], encoding="utf-8")

    file_report = scan_for_holdout_contamination(
        tmp_path,
        clusters=[sentinel],
        fail_closed=False,
    )
    assert file_report.status == STATUS_CONTAMINATED
    assert any(f.match_type == "solution_hash" for f in file_report.findings)
    assert "SENTINEL_SOLUTION_SECRET_7741" not in json.dumps(file_report.to_dict())


def test_clean_holdout_items_pass_without_false_positives(tmp_path: Path) -> None:
    _seed_clean_ops_store(tmp_path)
    sentinel = _make_sentinel_holdout_item()

    report = scan_for_holdout_contamination(
        tmp_path,
        clusters=[sentinel],
    )
    assert report.status == STATUS_CLEAN
    assert report.findings == ()
    assert report.artifacts_scanned >= 4
    assert verify_contamination_report_seal(report) is True

    preflight = verify_clean_holdout_preflight(
        tmp_path,
        holdout_seal=HOLDOUT_V2_SEAL_SHA256,
    )
    assert preflight.status == STATUS_CLEAN
    assert preflight.findings == ()
    assert verify_contamination_report_seal(preflight) is True


def test_runner_blocks_prescoring_on_contamination_with_zero_executor_or_scorer_calls(
    tmp_path: Path,
) -> None:
    _seed_clean_ops_store(tmp_path)
    holdout_view = final_holdout_v2(HOLDOUT_V2_SEAL_SHA256)
    first_holdout_id = holdout_view.ids()[0]

    contaminated_tablet = tmp_path / ".ops" / "tablets" / "contaminated.json"
    contaminated_tablet.write_text(
        json.dumps({"leaked_cluster": first_holdout_id}),
        encoding="utf-8",
    )

    executor_calls = 0
    scorer_calls = 0

    def _counting_executor(
        cluster: CrucibleClusterV2,
        arm_name: str,
        budget: MatchedBudgetSpec,
    ) -> dict[str, Any]:
        nonlocal executor_calls
        executor_calls += 1
        return {
            "model_id": budget.model_id,
            "output_text": f"def {cluster.entry_point}(*args): return None",
            "tokens_used": 100,
            "wall_clock_s": 0.1,
        }

    def _counting_scorer(
        submission: BlindWitnessSubmission,
        cluster: CrucibleClusterV2,
    ) -> float:
        nonlocal scorer_calls
        scorer_calls += 1
        return 1.0

    with pytest.raises(HoldoutContaminationError) as exc_info:
        run_24cluster_5arm_crucible(
            mode="offline",
            repo_root=tmp_path,
            arm_executor=_counting_executor,
            blind_witness_scorer=_counting_scorer,
        )

    assert executor_calls == 0
    assert scorer_calls == 0
    assert exc_info.value.report.status == STATUS_CONTAMINATED
    assert len(exc_info.value.report.findings) >= 1


# ---------------------------------------------------------------------------
# 2. 24-Cluster Stratified Scoring Receipts, Wilson CIs & Zero-Overfitting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("successes", "total"),
    [
        (0, 0),
        (0, 12),
        (6, 12),
        (12, 12),
    ],
)
def test_compute_wilson_ci_bounds_and_invariants(successes: int, total: int) -> None:
    ci = compute_wilson_ci(successes, total)
    assert ci["n"] == total
    assert ci["successes"] == successes
    assert ci["confidence_level"] == pytest.approx(0.95)
    assert 0.0 <= ci["ci_low"] <= ci["rate"] <= ci["ci_high"] <= 1.0
    if total == 0:
        assert ci["rate"] == 0.0
        assert ci["ci_low"] == 0.0
        assert ci["ci_high"] == 0.0
    else:
        assert ci["rate"] == pytest.approx(successes / total, abs=1e-6)


def test_offline_24cluster_receipt_includes_wilson_ci_and_stratified_metrics(
    tmp_path: Path,
) -> None:
    _seed_clean_ops_store(tmp_path)
    receipt = run_24cluster_5arm_crucible(mode="offline", repo_root=tmp_path)

    assert isinstance(receipt, Holdout24ClusterReceipt)
    assert receipt.cluster_count == 24
    assert verify_24cluster_receipt_seal(receipt) is True

    for arm in CANONICAL_FIVE_ARMS:
        summary = receipt.per_arm_summary[arm]
        assert summary["n_clusters"] == 24
        assert summary["holdout_n"] == 12
        assert 0 <= summary["holdout_pass_count"] <= 12
        assert summary["score_std"] >= 0.0
        assert summary["generalization_gap"] is not None

        for ci_key in ("pass_rate_wilson_ci", "holdout_wilson_ci"):
            ci = summary[ci_key]
            assert 0.0 <= ci["ci_low"] <= ci["rate"] <= ci["ci_high"] <= 1.0
            assert ci["confidence_level"] == pytest.approx(0.95)


def test_zero_overfitting_proof_train_only_memorizer_fails_holdout_confirmation(
    tmp_path: Path,
) -> None:
    _seed_clean_ops_store(tmp_path)
    corpus = build_crucible_v2_corpus()
    train_ids, holdout_ids = compute_split_v2(corpus)
    train_id_set = set(train_ids)
    holdout_id_set = set(holdout_ids)
    assert len(train_id_set) == 12
    assert len(holdout_id_set) == 12

    def _overfitting_executor(
        cluster: CrucibleClusterV2,
        arm_name: str,
        budget: MatchedBudgetSpec,
    ) -> dict[str, Any]:
        # arm_d_bon_mav_jev memorizes ONLY the training split (12/12 train, 0/12 holdout).
        # All other arms produce failing outputs on both splits.
        if arm_name == "arm_d_bon_mav_jev" and cluster.cluster_id in train_id_set:
            output = "PASS_TOKEN"
        else:
            output = "FAIL_TOKEN"
        return {
            "model_id": budget.model_id,
            "output_text": output,
            "tokens_used": 250,
            "wall_clock_s": 0.25,
        }

    def _blind_token_scorer(
        submission: BlindWitnessSubmission,
        cluster: CrucibleClusterV2,
    ) -> dict[str, Any]:
        passed = submission.output_text == "PASS_TOKEN"
        return {"passed": passed, "score": 1.0 if passed else 0.0}

    receipt = run_24cluster_5arm_crucible(
        mode="offline",
        repo_root=tmp_path,
        arm_executor=_overfitting_executor,
        blind_witness_scorer=_blind_token_scorer,
        blind_seed="p61-zero-overfitting-proof-seed",
    )

    arm_d = receipt.per_arm_summary["arm_d_bon_mav_jev"]
    assert arm_d["generalization_gap"] == pytest.approx(1.0)
    assert arm_d["holdout_pass_count"] == 0
    assert arm_d["holdout_n"] == 12
    assert arm_d["holdout_wilson_ci"]["successes"] == 0
    assert arm_d["holdout_wilson_ci"]["rate"] == 0.0

    # Pairwise holdout e-value for arm_d vs arm_a must remain unconfirmed.
    d_vs_a = receipt.pairwise_e_values[
        "arm_d_bon_mav_jev_vs_arm_a_frozen_baseline"
    ]
    assert d_vs_a["confirmed"] is False
