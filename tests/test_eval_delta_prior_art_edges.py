"""Behavioral edge-case tests for fail-closed hardening of plan_delta_detector and prior_art_gate."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import pytest

from fractalpus.eval.plan_delta_detector import (
    HEEDED_AND_PREVENTED,
    HEEDED_STILL_FAILED,
    IGNORED_FAILED,
    IGNORED_SUCCEEDED,
    NO_WARNING,
    PlanDeltaTracker,
    benchmark_correlation_latency,
    canonical_plan_fingerprint,
    detect_plan_delta,
)
from fractalpus.eval.prior_art_gate import (
    suggest_prior_art_synergies,
    verify_plan_contract_prior_art,
    verify_prior_art_artifact,
    verify_prior_art_text,
)

_INVALID_UNIT_FLOATS: list[Any] = [
    float("nan"),
    float("inf"),
    float("-inf"),
    True,
    False,
    -0.1,
    1.5,
]


class TestPlanDeltaDetectorRoundTrip:
    """Valid round-trip and canonical classification tests for plan_delta_detector."""

    def test_detect_plan_delta_round_trip(self) -> None:
        pre = {"action": "git_push", "branch": "main", "force": True, "timestamp": "2026-01-01T00:00:00Z"}
        post = {"action": "git_push", "branch": "feat/safe", "force": False, "timestamp": "2026-01-01T00:01:00Z"}
        receipt = detect_plan_delta(
            pre_plan=pre,
            post_plan=post,
            outcome="success",
            warning_id="warn-001",
            source="hook_boundary",
            predicted_risk=0.9,
            delta_threshold=0.0,
        )
        assert receipt.warning_emitted is True
        assert receipt.plan_delta_detected is True
        assert receipt.classification == HEEDED_AND_PREVENTED
        assert receipt.plan_delta_score > 0.0
        assert "branch" in receipt.changed_fields
        assert "force" in receipt.changed_fields
        assert "timestamp" not in receipt.changed_fields
        payload = receipt.to_dict()
        assert payload["classification"] == HEEDED_AND_PREVENTED
        assert payload["pre_fingerprint"] != payload["post_fingerprint"]

    def test_tracker_emit_correlate_and_latency_summary(self) -> None:
        tracker = PlanDeltaTracker(delta_threshold=0.0)
        pending = tracker.emit_warning(
            warning_id="w-track-1",
            pre_plan={"action": "deploy", "env": "prod", "dry_run": False},
            source="hook_boundary",
            predicted_risk=0.85,
            metadata={"ticket": "SS-31"},
        )
        assert pending.warning_id == "w-track-1"
        receipt = tracker.correlate_execution(
            warning_id="w-track-1",
            post_plan={"action": "deploy", "env": "staging", "dry_run": True},
            outcome="success",
        )
        assert receipt.classification == HEEDED_AND_PREVENTED
        assert receipt.provenance["ticket"] == "SS-31"
        assert "emitted_utc" in receipt.provenance
        assert len(tracker.receipts) == 1

        summary = tracker.latency_summary()
        assert summary["count"] == 1
        assert summary["mean_ms"] >= 0.0
        assert summary["p50_ms"] >= 0.0
        assert summary["p95_ms"] >= 0.0
        assert summary["max_ms"] >= 0.0

    @pytest.mark.parametrize(
        ("warning_id", "pre_plan", "post_plan", "outcome", "expected"),
        [
            ("w-1", {"cmd": "rm -rf"}, {"cmd": "trash"}, "success", HEEDED_AND_PREVENTED),
            ("w-2", {"cmd": "rm -rf"}, {"cmd": "rmdir"}, "failure", HEEDED_STILL_FAILED),
            ("w-3", {"cmd": "rm -rf"}, {"cmd": "rm -rf"}, "failure", IGNORED_FAILED),
            ("w-4", {"cmd": "rm -rf"}, {"cmd": "rm -rf"}, "success", IGNORED_SUCCEEDED),
            (None, {"cmd": "rm -rf"}, {"cmd": "trash"}, "success", NO_WARNING),
        ],
    )
    def test_five_canonical_classifications(
        self,
        warning_id: str | None,
        pre_plan: dict[str, Any],
        post_plan: dict[str, Any],
        outcome: str,
        expected: str,
    ) -> None:
        receipt = detect_plan_delta(
            pre_plan=pre_plan,
            post_plan=post_plan,
            outcome=outcome,
            warning_id=warning_id,
        )
        assert receipt.classification == expected


class TestPlanDeltaDetectorFailClosed:
    """Fail-closed ValueError checks for invalid numeric/float inputs."""

    @pytest.mark.parametrize("bad_value", _INVALID_UNIT_FLOATS)
    def test_detect_plan_delta_rejects_invalid_predicted_risk(self, bad_value: Any) -> None:
        with pytest.raises((ValueError, TypeError)):
            detect_plan_delta(
                pre_plan={"a": 1},
                post_plan={"a": 2},
                outcome="success",
                warning_id="w-bad-risk",
                predicted_risk=bad_value,
            )

    @pytest.mark.parametrize("bad_value", _INVALID_UNIT_FLOATS)
    def test_detect_plan_delta_rejects_invalid_delta_threshold(self, bad_value: Any) -> None:
        with pytest.raises((ValueError, TypeError)):
            detect_plan_delta(
                pre_plan={"a": 1},
                post_plan={"a": 2},
                outcome="success",
                warning_id="w-bad-thresh",
                delta_threshold=bad_value,
            )

    @pytest.mark.parametrize("bad_value", _INVALID_UNIT_FLOATS)
    def test_tracker_init_rejects_invalid_delta_threshold(self, bad_value: Any) -> None:
        with pytest.raises((ValueError, TypeError)):
            PlanDeltaTracker(delta_threshold=bad_value)

    @pytest.mark.parametrize("bad_value", _INVALID_UNIT_FLOATS)
    def test_tracker_emit_warning_rejects_invalid_predicted_risk(self, bad_value: Any) -> None:
        tracker = PlanDeltaTracker()
        with pytest.raises((ValueError, TypeError)):
            tracker.emit_warning(
                warning_id="w-bad-emit",
                pre_plan={"a": 1},
                predicted_risk=bad_value,
            )

    @pytest.mark.parametrize("bad_float", [math.nan, math.inf, -math.inf])
    def test_canonical_plan_fingerprint_rejects_non_finite_floats(self, bad_float: float) -> None:
        with pytest.raises(ValueError):
            canonical_plan_fingerprint({"nested": {"score": bad_float}})

    @pytest.mark.parametrize("bad_float", [math.nan, math.inf, -math.inf])
    def test_detect_plan_delta_rejects_non_finite_floats_in_plans(self, bad_float: float) -> None:
        with pytest.raises(ValueError):
            detect_plan_delta(
                pre_plan={"score": bad_float},
                post_plan={"score": 0.5},
                outcome="success",
                warning_id="w-bad-pre",
            )
        with pytest.raises(ValueError):
            detect_plan_delta(
                pre_plan={"score": 0.5},
                post_plan={"score": bad_float},
                outcome="success",
                warning_id="w-bad-post",
            )

    @pytest.mark.parametrize("bad_batch_size", [0, -1, True])
    def test_benchmark_correlation_latency_rejects_invalid_batch_size(self, bad_batch_size: Any) -> None:
        with pytest.raises(ValueError):
            benchmark_correlation_latency(batch_size=bad_batch_size)


class TestPriorArtGateEdges:
    """Behavioral and fail-closed edge-case tests for prior_art_gate."""

    @pytest.mark.parametrize(
        ("text", "expected_kind"),
        [
            (
                "## Prior Art\n- Based on https://github.com/org/repo see src/core/engine.py:42-55",
                "file_line",
            ),
            (
                "## Prior Art\n- Adapted from https://github.com/org/repo commit deadbeef1234",
                "commit_sha",
            ),
            (
                "## Prior Art\n- From arXiv:2401.12345 using eq. (3) with threshold = 0.75",
                "equation_or_param",
            ),
            (
                "## Prior Art\n- Checked arXiv:2401.99999 [NOT_FOUND] no public implementation in repo",
                "verified_not_found",
            ),
        ],
    )
    def test_valid_primary_source_receipt_passes(self, text: str, expected_kind: str) -> None:
        report = verify_prior_art_text(text, source_artifact="research.md", require_citations=True)
        assert report.passed is True
        assert report.summary["total"] == 1
        receipt_kinds = {r.kind for r in report.citations[0].receipts}
        assert expected_kind in receipt_kinds

    def test_bare_arxiv_shallow_skim_fails_closed(self) -> None:
        report = verify_prior_art_text(
            "## Prior Art\n- Inspired by arXiv:2401.12345 for better routing.",
            source_artifact="plan.md",
            require_citations=True,
        )
        assert report.passed is False
        assert report.summary["shallow_skim"] == 1
        assert any("missing_primary_source_receipt" in v for v in report.violations)

    def test_verify_plan_contract_rejects_non_mapping(self) -> None:
        report = verify_plan_contract_prior_art(
            ["not", "a", "mapping"],  # type: ignore[arg-type]
            source_artifact="bad_contract.json",
        )
        assert report.passed is False
        assert any("contract_not_mapping" in v for v in report.violations)

    @pytest.mark.parametrize("bad_entry", ["", "   ", "\t\n"])
    def test_verify_plan_contract_rejects_empty_citation_entry(self, bad_entry: str) -> None:
        contract = {"prior_art": [bad_entry]}
        report = verify_plan_contract_prior_art(contract, source_artifact="empty_entry.json")
        assert report.passed is False
        assert any("empty_citation_entry" in v for v in report.violations)

    @pytest.mark.parametrize("bad_value", _INVALID_UNIT_FLOATS)
    def test_suggest_prior_art_synergies_rejects_invalid_min_leverage(
        self,
        tmp_path: Path,
        bad_value: Any,
    ) -> None:
        with pytest.raises(ValueError):
            suggest_prior_art_synergies(tmp_path, min_leverage=bad_value)

    def test_verify_prior_art_artifact_missing_file_fails_closed(self, tmp_path: Path) -> None:
        missing = tmp_path / "does_not_exist.md"
        report = verify_prior_art_artifact(missing)
        assert report.passed is False
        assert any("artifact_missing" in v for v in report.violations)

    def test_verify_prior_art_artifact_invalid_json_fails_closed(self, tmp_path: Path) -> None:
        bad_json = tmp_path / "contract.json"
        bad_json.write_text("{invalid json", encoding="utf-8")
        report = verify_prior_art_artifact(bad_json)
        assert report.passed is False
        assert any("invalid_json" in v for v in report.violations)
