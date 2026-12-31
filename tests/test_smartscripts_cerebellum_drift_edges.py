"""Fail-closed edge hardening tests for cerebellum_compiler & drift_recompiler."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from fractalpus.smartscripts.cerebellum_compiler import (
    CerebellumError,
    canonical_compilation_digest,
    validate_compiled_dag_payload,
    validate_compiler_thresholds,
)
from fractalpus.smartscripts.drift_recompiler import (
    auto_recompile_drifted_packs,
    detect_pack_drift,
    recompile_drifted_pack,
    scan_drifted_packs,
    synthesize_candidate_pack,
)


class TestCerebellumCompilerEdges:
    def test_validate_compiler_thresholds_accepts_valid(self) -> None:
        result = validate_compiler_thresholds(
            min_support=2,
            min_motif_len=3,
            min_motif_occurrences=1,
            timeout_sec=12.5,
            threshold=0.75,
        )
        assert result == {
            "min_support": 2,
            "min_motif_len": 3,
            "min_motif_occurrences": 1,
            "timeout_sec": 12.5,
            "threshold": 0.75,
        }

    @pytest.mark.parametrize("bad", [True, False, 0, -1, 1.5, "2", None])
    def test_validate_compiler_thresholds_rejects_bad_min_support(self, bad: object) -> None:
        with pytest.raises(CerebellumError, match="min_support"):
            validate_compiler_thresholds(min_support=bad)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_timeout",
        [True, False, 0, -0.1, math.nan, math.inf, -math.inf, "5"],
    )
    def test_validate_compiler_thresholds_rejects_bad_timeout(
        self, bad_timeout: object
    ) -> None:
        with pytest.raises(CerebellumError, match="timeout_sec"):
            validate_compiler_thresholds(timeout_sec=bad_timeout)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_threshold",
        [True, False, -0.01, 1.01, math.nan, math.inf, "0.5"],
    )
    def test_validate_compiler_thresholds_rejects_bad_threshold(
        self, bad_threshold: object
    ) -> None:
        with pytest.raises(CerebellumError, match="threshold"):
            validate_compiler_thresholds(threshold=bad_threshold)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
    def test_canonical_compilation_digest_rejects_non_finite(self, bad_val: float) -> None:
        with pytest.raises(CerebellumError, match="JSON-serializable"):
            canonical_compilation_digest({"metric": bad_val})

    def test_canonical_compilation_digest_deterministic(self) -> None:
        d1 = canonical_compilation_digest({"b": 2, "a": 1})
        d2 = canonical_compilation_digest({"a": 1, "b": 2})
        assert d1 == d2
        assert len(d1) == 64

    @pytest.mark.parametrize(
        "payload",
        [
            {},
            "not-a-mapping",
            {"dag_id": "", "nodes": [{"id": "n1"}]},
            {"dag_id": "   ", "nodes": [{"id": "n1"}]},
            {"dag_id": "d1", "nodes": []},
            {"dag_id": "d1", "nodes": "n1"},
            {"dag_id": "d1", "nodes": [{}]},
            {"dag_id": "d1", "nodes": [{"metric": math.nan}]},
        ],
    )
    def test_validate_compiled_dag_payload_rejects_malformed(self, payload: object) -> None:
        with pytest.raises(CerebellumError):
            validate_compiled_dag_payload(payload)  # type: ignore[arg-type]


class TestDriftRecompilerEdges:
    @pytest.mark.parametrize("bad_timeout", [True, False, 0, -1.0, math.nan, math.inf])
    def test_detect_pack_drift_rejects_bad_timeout(
        self, tmp_path: Path, bad_timeout: object
    ) -> None:
        with pytest.raises((TypeError, ValueError)):
            detect_pack_drift(tmp_path, timeout_s=bad_timeout)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_exit", [True, False, 0.0, "0", None])
    def test_detect_pack_drift_rejects_bad_expected_exit_code(
        self, tmp_path: Path, bad_exit: object
    ) -> None:
        with pytest.raises(TypeError, match="expected_exit_code"):
            detect_pack_drift(tmp_path, expected_exit_code=bad_exit)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_exit", [True, False, 1.5, "1"])
    def test_scan_drifted_packs_rejects_bad_expected_exit_code(
        self, tmp_path: Path, bad_exit: object
    ) -> None:
        with pytest.raises(TypeError, match="expected_exit_code"):
            scan_drifted_packs(tmp_path, expected_exit_code=bad_exit)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_exit", [True, False, 1.5, "1"])
    def test_recompile_drifted_pack_rejects_bad_expected_exit_code(
        self, tmp_path: Path, bad_exit: object
    ) -> None:
        with pytest.raises(TypeError, match="expected_exit_code"):
            recompile_drifted_pack(
                tmp_path, "valid-skill", expected_exit_code=bad_exit  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_exit", [True, False, 1.5, "1"])
    def test_auto_recompile_rejects_bad_expected_exit_code(
        self, tmp_path: Path, bad_exit: object
    ) -> None:
        with pytest.raises(TypeError, match="expected_exit_code"):
            auto_recompile_drifted_packs(
                tmp_path, expected_exit_code=bad_exit  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize("bad_version", [True, False, 0, -2, 1.5, "2"])
    def test_synthesize_candidate_pack_rejects_bad_target_version(
        self, tmp_path: Path, bad_version: object
    ) -> None:
        with pytest.raises(ValueError, match="target_version"):
            synthesize_candidate_pack(
                tmp_path, target_version=bad_version  # type: ignore[arg-type]
            )

    def test_detect_pack_drift_missing_dir_returns_not_drifted(self, tmp_path: Path) -> None:
        report = detect_pack_drift(tmp_path / "does-not-exist", expected_exit_code=0)
        assert report.drifted is False
        assert report.findings == []
