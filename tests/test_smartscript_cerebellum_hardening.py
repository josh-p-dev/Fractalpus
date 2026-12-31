"""Hardening tests for SmartScript v2 Cerebellum compiler & trajectory validation."""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts.cerebellum_compiler import (
    CerebellumError,
    canonical_compilation_digest,
    validate_compiled_dag_payload,
    validate_compiler_thresholds,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    crystallize_cerebellum_workflows,
    require_finite_number,
    require_positive_int,
    validate_trajectory_metrics,
)


class TestRequireFiniteNumber:
    def test_accepts_valid_numbers_within_bounds(self) -> None:
        assert require_finite_number(0, "x", minimum=0.0, maximum=1.0) == 0.0
        assert require_finite_number(0.75, "x", minimum=0.0, maximum=1.0) == 0.75
        assert require_finite_number(5, "x", minimum=1.0) == 5.0

    @pytest.mark.parametrize(
        "bad_value",
        [True, False, None, "1.0", math.nan, math.inf, -math.inf, object()],
    )
    def test_rejects_bool_non_numeric_and_non_finite(self, bad_value: object) -> None:
        with pytest.raises(CerebellumError):
            require_finite_number(bad_value, "metric")

    def test_rejects_out_of_bounds(self) -> None:
        with pytest.raises(CerebellumError):
            require_finite_number(-0.1, "score", minimum=0.0, maximum=1.0)
        with pytest.raises(CerebellumError):
            require_finite_number(1.1, "score", minimum=0.0, maximum=1.0)


class TestRequirePositiveInt:
    def test_accepts_exact_int(self) -> None:
        assert require_positive_int(1, "n", minimum=1) == 1
        assert require_positive_int(4, "n", minimum=2) == 4

    @pytest.mark.parametrize("bad_value", [True, False, 0, -1, 1.5, "2", None])
    def test_rejects_bool_float_and_below_minimum(self, bad_value: object) -> None:
        with pytest.raises(CerebellumError):
            require_positive_int(bad_value, "n", minimum=1)


class TestValidateTrajectoryMetrics:
    def test_accepts_valid_nested_metrics(self) -> None:
        payload = {
            "duration_ms": 12.5,
            "score": 0.98,
            "nested": {"retry_count": 0, "ok": True, "values": [1, 2.5]},
            "note": "ok",
        }
        assert validate_trajectory_metrics(payload) == payload

    def test_rejects_non_mapping_and_blank_key(self) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics(["not", "a", "dict"])  # type: ignore[arg-type]
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics({"  ": 1})

    @pytest.mark.parametrize(
        "payload",
        [
            {"duration_ms": math.nan},
            {"score": math.inf},
            {"nested": {"latency_ms": -math.inf}},
            {"values": [1.0, math.nan]},
            {"duration_ms": True},
            {"score": False},
            {"threshold": True},
        ],
    )
    def test_rejects_non_finite_and_bool_numeric_fields(
        self, payload: dict[str, object]
    ) -> None:
        with pytest.raises(CerebellumError):
            validate_trajectory_metrics(payload)


class TestCrystallizeCerebellumWorkflowsValidation:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {"trajectories": "not-a-sequence", "store_dir": "s", "repo_root": "r"},
            {"trajectories": [], "store_dir": "   ", "repo_root": "r"},
            {"trajectories": [], "store_dir": "s", "repo_root": ""},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "min_occurrences": True},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "min_occurrences": 0},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "min_steps": False},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "timeout_sec": math.nan},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "timeout_sec": math.inf},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "timeout_sec": 0.0},
            {"trajectories": [], "store_dir": "s", "repo_root": "r", "timeout_sec": True},
        ],
    )
    def test_rejects_malformed_inputs(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(CerebellumError):
            crystallize_cerebellum_workflows(**kwargs)  # type: ignore[arg-type]


class TestCompilerThresholdsAndDigest:
    def test_valid_thresholds(self) -> None:
        result = validate_compiler_thresholds(
            min_support=2,
            min_motif_len=2,
            min_motif_occurrences=3,
            timeout_sec=10.0,
            threshold=0.85,
        )
        assert result == {
            "min_support": 2,
            "min_motif_len": 2,
            "min_motif_occurrences": 3,
            "timeout_sec": 10.0,
            "threshold": 0.85,
        }

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"min_support": True},
            {"min_support": 0},
            {"min_motif_len": False},
            {"min_motif_occurrences": -1},
            {"timeout_sec": math.nan},
            {"timeout_sec": math.inf},
            {"timeout_sec": 0},
            {"timeout_sec": True},
            {"threshold": math.nan},
            {"threshold": -0.01},
            {"threshold": 1.01},
            {"threshold": False},
        ],
    )
    def test_invalid_thresholds_raise(self, kwargs: dict[str, object]) -> None:
        with pytest.raises(CerebellumError):
            validate_compiler_thresholds(**kwargs)  # type: ignore[arg-type]

    def test_canonical_digest_is_deterministic_and_rejects_nan(self) -> None:
        d1 = canonical_compilation_digest({"b": 2, "a": [1, 2]})
        d2 = canonical_compilation_digest({"a": [1, 2], "b": 2})
        assert d1 == d2
        assert len(d1) == 64
        with pytest.raises(CerebellumError):
            canonical_compilation_digest({"bad": math.nan})
        with pytest.raises(CerebellumError):
            canonical_compilation_digest({"bad": math.inf})

    def test_validate_compiled_dag_payload(self) -> None:
        valid = {"dag_id": "dag-1", "nodes": [{"id": "n1"}]}
        assert validate_compiled_dag_payload(valid) == valid
        for bad in (
            {},
            {"dag_id": "   ", "nodes": [{"id": "n1"}]},
            {"dag_id": "dag-1", "nodes": []},
            {"dag_id": "dag-1", "nodes": [{"score": math.nan}]},
        ):
            with pytest.raises(CerebellumError):
                validate_compiled_dag_payload(bad)
