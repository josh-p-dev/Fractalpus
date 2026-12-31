"""Behavioral edge tests for episode_clusterer and fault_taxonomy_classifier."""

from __future__ import annotations

import math

import pytest

from fractalpus.eval.episode_clusterer import (
    FailureEpisode,
    cluster_episodes,
    cluster_similarity,
)
from fractalpus.eval.fault_taxonomy_classifier import (
    InvalidFaultLabelError,
    classify_contested_failure,
    validate_fault_label,
    verify_fault_classification_receipt,
)


class TestEpisodeClustererEdges:
    """Fail-closed validation and NaN/Inf rejection in episode_clusterer."""

    @pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), float("-inf")])
    def test_cluster_similarity_rejects_non_finite_feature_values(self, bad_value: float) -> None:
        left = {"tok:timeout": bad_value}
        right = {"tok:timeout": 1.0}
        with pytest.raises(ValueError, match="finite"):
            cluster_similarity(left, right)

    @pytest.mark.parametrize("bad_value", [True, False, "not-a-number"])
    def test_cluster_similarity_rejects_bool_or_non_numeric_feature(self, bad_value: object) -> None:
        left = {"tok:timeout": bad_value}  # type: ignore[dict-item]
        right = {"tok:timeout": 1.0}
        with pytest.raises(ValueError, match="finite number"):
            cluster_similarity(left, right)

    @pytest.mark.parametrize("bad_threshold", [float("nan"), float("inf"), float("-inf"), -0.01, 1.01, True])
    def test_cluster_episodes_rejects_invalid_similarity_threshold(self, bad_threshold: object) -> None:
        ep = FailureEpisode(episode_id="ep-1", description="timeout connecting to upstream")
        with pytest.raises(ValueError, match="similarity_threshold"):
            cluster_episodes([ep], similarity_threshold=bad_threshold)  # type: ignore[arg-type]

    def test_cluster_episodes_rejects_non_episode_element(self) -> None:
        with pytest.raises(TypeError, match="FailureEpisode"):
            cluster_episodes([{"episode_id": "ep-1"}])  # type: ignore[list-item]

    def test_cluster_episodes_empty_returns_empty_result(self) -> None:
        result = cluster_episodes([], similarity_threshold=0.5)
        assert result.episode_count == 0
        assert result.cluster_count == 0
        assert result.clusters == ()
        assert math.isfinite(result.similarity_threshold)

    def test_cluster_episodes_groups_paraphrased_failures_deterministically(self) -> None:
        ep_a = FailureEpisode(
            episode_id="ep-a",
            description="database connection pool exhausted timeout waiting for slot",
            error_class="TimeoutError",
            phase="runtime",
            family_label="alpha",
        )
        ep_b = FailureEpisode(
            episode_id="ep-b",
            description="database connection pool exhausted timeout waiting for slot",
            error_class="TimeoutError",
            phase="runtime",
            family_label="omega",
        )
        ep_c = FailureEpisode(
            episode_id="ep-c",
            description="syntax error parsing yaml manifest indentation mismatch",
            error_class="SyntaxError",
            phase="parse",
            family_label="delta",
        )
        result = cluster_episodes([ep_c, ep_a, ep_b], similarity_threshold=0.25)
        assert result.episode_count == 3
        assert result.cluster_count == 2
        grouped_sets = {frozenset(c.episode_ids) for c in result.clusters}
        assert grouped_sets == {frozenset({"ep-a", "ep-b"}), frozenset({"ep-c"})}
        for cluster in result.clusters:
            assert math.isfinite(cluster.cohesion_score)
            assert 0.0 <= cluster.cohesion_score <= 1.0


class TestFaultTaxonomyClassifierEdges:
    """Fail-closed validation and NaN/Inf rejection in fault_taxonomy_classifier."""

    @pytest.mark.parametrize("bad_label", [None, True, False, "", "   ", "unknown_fault", "benign"])
    def test_validate_fault_label_rejects_invalid_labels(self, bad_label: object) -> None:
        with pytest.raises(InvalidFaultLabelError):
            validate_fault_label(bad_label)

    @pytest.mark.parametrize(
        "bad_threshold",
        [float("nan"), float("inf"), float("-inf"), -0.1, 1.1, False],
    )
    def test_classify_rejects_invalid_confidence_threshold(self, bad_threshold: object) -> None:
        with pytest.raises(ValueError, match="confidence_threshold"):
            classify_contested_failure(
                original_spec={"spec_id": "s1", "requirements": ["must return 200"]},
                failing_assertion="assert resp.status == 200",
                mode="offline",
                confidence_threshold=bad_threshold,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_conf", [float("nan"), float("inf"), float("-inf")])
    def test_classify_rejects_non_finite_s1_confidence(self, bad_conf: float) -> None:
        def s1_nan(_payload: dict, _options: tuple[str, ...]) -> dict:
            return {"label": "bad_implementation", "confidence": bad_conf, "model": "test-s1"}

        with pytest.raises(ValueError, match="vote confidence must be finite"):
            classify_contested_failure(
                original_spec={"spec_id": "s1", "requirements": ["must return 200"]},
                failing_assertion="assert resp.status == 200",
                s1_choice_fn=s1_nan,
                mode="offline",
            )

    def test_classify_rejects_invalid_s1_label_fail_closed(self) -> None:
        def s1_bad(_payload: dict, _options: tuple[str, ...]) -> dict:
            return {"label": "totally_made_up", "confidence": 0.9, "model": "test-s1"}

        with pytest.raises(InvalidFaultLabelError):
            classify_contested_failure(
                original_spec={"spec_id": "s1", "requirements": ["must return 200"]},
                failing_assertion="assert resp.status == 200",
                s1_choice_fn=s1_bad,
                mode="offline",
            )

    def test_classify_fails_when_offline_fallback_disabled_and_no_clients(self) -> None:
        with pytest.raises(RuntimeError, match="offline_fallback=False"):
            classify_contested_failure(
                original_spec={"spec_id": "s1", "requirements": ["must return 200"]},
                failing_assertion="assert resp.status == 200",
                mode="offline",
                offline_fallback=False,
            )

    def test_verify_receipt_rejects_non_finite_scores(self) -> None:
        receipt = classify_contested_failure(
            original_spec={"spec_id": "s1", "requirements": ["must return 200"]},
            failing_assertion="ZeroDivisionError in handler",
            mode="offline",
        ).to_dict()
        assert verify_fault_classification_receipt(receipt) is True

        for bad_score in (float("nan"), float("inf"), -0.5, 1.5, True):
            tampered = dict(receipt)
            tampered["confidence"] = bad_score
            assert verify_fault_classification_receipt(tampered) is False
