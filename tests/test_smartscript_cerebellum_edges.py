"""Edge-case behavioral tests for cerebellum compiler and trajectory facades."""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts.cerebellum_compiler import (
    canonical_compilation_digest,
    validate_compiled_dag_payload,
    validate_compiler_thresholds,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    crystallize_cerebellum_workflows,
    require_finite_number,
    require_positive_int,
    validate_trajectory_metrics,
)


class TestValidateCompilerThresholds:
    def test_valid_defaults(self) -> None:
        result = validate_compiler_thresholds()
        assert result == {
            "min_support": 2,
            "min_motif_len": 2,
            "min_motif_occurrences": 2,
        }

    def test_valid_optional_floats(self) -> None:
        result = validate_compiler_thresholds(
            min_support=1,
            min_motif_len=3,
            min_motif_occurrences=4,
            timeout_sec=12.5,
            threshold=0.75,
        )
        assert result["timeout_sec"] == 12.5
        assert result["threshold"] == 0.75

    @pytest.mark.parametrize(
        "field",
        ["min_support", "min_motif_len", "min_motif_occurrences"],
    )
    @pytest.mark.parametrize("bad_value", [True, False, 0, -1, 1.5, "2", None])
    def test_rejects_invalid_ints(self, field: str, bad_value: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(**{field: bad_value})  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_timeout",
        [True, False, 0, 0.0, -1.0, math.nan, math.inf, -math.inf, "10", object()],
    )
    def test_rejects_invalid_timeout_sec(self, bad_timeout: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(timeout_sec=bad_timeout)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_threshold",
        [True, False, -0.01, 1.01, math.nan, math.inf, -math.inf, "0.5", object()],
    )
    def test_rejects_invalid_threshold(self, bad_threshold: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(threshold=bad_threshold)  # type: ignore[arg-type]


class TestCanonicalCompilationDigest:
    def test_deterministic_ordering(self) -> None:
        a = canonical_compilation_digest({"b": 1, "a": {"y": 2, "x": 3}})
        b = canonical_compilation_digest({"a": {"x": 3, "y": 2}, "b": 1})
        assert a == b
        assert len(a) == 64

    @pytest.mark.parametrize(
        "payload",
        [
            math.nan,
            math.inf,
            -math.inf,
            {"nested": [1, {"bad": math.nan}]},
            {"nested": [1, {"bad": math.inf}]},
        ],
    )
    def test_rejects_nan_and_inf(self, payload: object) -> None:
        with pytest.raises(CerebellumError):
            canonical_compilation_digest(payload)

    def test_rejects_non_json_serializable(self) -> None:
        with pytest.raises(CerebellumError):
            canonical_compilation_digest({"bad": {1, 2, 3}})


class TestValidateCompiledDagPayload:
    def test_valid_payload(self) -> None:
        payload = {"dag_id": "dag-1", "nodes": [{"id": "n1"}]}
        result = validate_compiled_dag_payload(payload)
        assert result == payload
        assert result is not payload

    @pytest.mark.parametrize("bad_payload", [{}, [], "dag", None, 42])
    def test_rejects_empty_or_non_mapping(self, bad_payload: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload(bad_payload)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_id", ["", "   ", None, 123])
    def test_rejects_blank_or_invalid_dag_id(self, bad_id: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload({"dag_id": bad_id, "nodes": [{"id": "n1"}]})

    @pytest.mark.parametrize("bad_nodes", [None, [], (), "nodes", {"id": "n1"}])
    def test_rejects_missing_or_empty_nodes(self, bad_nodes: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload({"dag_id": "dag-1", "nodes": bad_nodes})

    @pytest.mark.parametrize("bad_node", [{}, "node", 123, None, ["n1"]])
    def test_rejects_non_mapping_or_empty_node_element(self, bad_node: object) -> None:
        with pytest.raises(CerebellumError, match="index 1"):
            validate_compiled_dag_payload(
                {"dag_id": "dag-1", "nodes": [{"id": "n1"}, bad_node]}
            )

    def test_rejects_nested_nan_and_inf(self) -> None:
        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload(
                {"dag_id": "dag-1", "nodes": [{"id": "n1", "meta": {"x": math.nan}}]}
            )
        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload(
                {"dag_id": "dag-1", "nodes": [{"id": "n1", "meta": [math.inf]}]}
            )


class TestNumericHelpers:
    def test_require_finite_number_valid(self) -> None:
        assert require_finite_number(3, "n", minimum=0, maximum=10) == 3.0
        assert require_finite_number(0.5, "n", minimum=0.0, maximum=1.0) == 0.5

    @pytest.mark.parametrize(
        "bad_value",
        [True, False, math.nan, math.inf, -math.inf, "1.0", None],
    )
    def test_require_finite_number_rejects_invalid(self, bad_value: object) -> None:
        with pytest.raises(CerebellumError):
            require_finite_number(bad_value, "n")

    def test_require_finite_number_bounds(self) -> None:
        with pytest.raises(CerebellumError):
            require_finite_number(-0.1, "n", minimum=0.0)
        with pytest.raises(CerebellumError):
            require_finite_number(1.1, "n", maximum=1.0)

    def test_require_positive_int_valid(self) -> None:
        assert require_positive_int(1, "k") == 1
        assert require_positive_int(0, "k", minimum=0) == 0

    @pytest.mark.parametrize("bad_value", [True, False, 0, -2, 1.0, "1", None])
    def test_require_positive_int_rejects_invalid(self, bad_value: object) -> None:
        with pytest.raises(CerebellumError):
            require_positive_int(bad_value, "k")


class TestValidateTrajectoryMetrics:
    def test_valid_nested_metrics(self) -> None:
        metrics = {
            "latency_ms": 12.5,
            "retry_count": 0,
            "duration": 0.25,
            "duration_ms": 250,
            "elapsed_sec": 0.5,
            "nested": {"ok": True, "note": None, "tags": ["a", "b"], "scores": [0.1, 0.9]},
        }
        assert validate_trajectory_metrics(metrics) == metrics

    @pytest.mark.parametrize("bad_metrics", [[], "metrics", None, 123])
    def test_rejects_non_mapping(self, bad_metrics: object) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics(bad_metrics)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_key", ["", "   ", 1, None])
    def test_rejects_empty_or_non_str_key(self, bad_key: object) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics({bad_key: 1})  # type: ignore[dict-item]

    @pytest.mark.parametrize(
        "key",
        ["latency_ms", "elapsed_sec", "retry_count", "duration", "duration_ms", "score"],
    )
    def test_rejects_bool_for_numeric_key(self, key: str) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics({key: True})

    def test_rejects_nested_nan_and_inf(self) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics({"outer": {"inner": math.nan}})
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics({"outer": [1.0, math.inf]})

    @pytest.mark.parametrize(
        "key",
        ["latency_ms", "elapsed_sec", "retry_count", "duration", "duration_ms"],
    )
    def test_rejects_negative_duration_and_count_keys(self, key: str) -> None:
        with pytest.raises(CerebellumError, match="non-negative"):
            validate_trajectory_metrics({key: -1})

    @pytest.mark.parametrize("bad_value", [{1, 2}, object()])
    def test_rejects_unsupported_types(self, bad_value: object) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics({"payload": bad_value})


class TestCrystallizeCerebellumWorkflows:
    @pytest.mark.parametrize("bad_trajectories", ["abc", b"abc", 123, None, {"a": 1}])
    def test_rejects_invalid_trajectories(self, bad_trajectories: object) -> None:
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows(
                bad_trajectories,  # type: ignore[arg-type]
                store_dir="store",
                repo_root="repo",
            )

    @pytest.mark.parametrize("bad_path", ["", "   "])
    def test_rejects_empty_store_dir_and_repo_root(self, bad_path: str) -> None:
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows([], store_dir=bad_path, repo_root="repo")
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows([], store_dir="store", repo_root=bad_path)

    @pytest.mark.parametrize("bad_int", [True, False, 0, -1])
    def test_rejects_invalid_min_occurrences_and_min_steps(self, bad_int: object) -> None:
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows(
                [],
                store_dir="store",
                repo_root="repo",
                min_occurrences=bad_int,  # type: ignore[arg-type]
            )
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows(
                [],
                store_dir="store",
                repo_root="repo",
                min_steps=bad_int,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_timeout", [math.nan, math.inf, -math.inf, 0.0, -5.0])
    def test_rejects_invalid_timeout_sec(self, bad_timeout: float) -> None:
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows(
                [],
                store_dir="store",
                repo_root="repo",
                timeout_sec=bad_timeout,
            )
