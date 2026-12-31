"""Behavioral fail-closed edge tests for SmartScripts auto_compiler and dag_runner."""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts.cerebellum_cells.compiler.auto_compiler import (
    CerebellumAutoCompiler,
    _skill_publish_lock,
    auto_compile_and_publish_to_primary_root,
)
from fractalpus.smartscripts.cerebellum_cells.compiler.dag_runner import (
    CerebellumDagRunner,
    _extract_heal_strategy_and_confidence,
)
from fractalpus.smartscripts.trajectory_cerebellum import CerebellumError


@pytest.mark.parametrize("bad_value", [0, -1, True, False, 1.5, "2"])
def test_auto_compiler_rejects_invalid_integer_thresholds(bad_value: object) -> None:
    with pytest.raises(CerebellumError, match="min_support"):
        CerebellumAutoCompiler(min_support=bad_value)  # type: ignore[arg-type]
    with pytest.raises(CerebellumError, match="min_motif_len"):
        CerebellumAutoCompiler(min_motif_len=bad_value)  # type: ignore[arg-type]
    with pytest.raises(CerebellumError, match="min_motif_occurrences"):
        CerebellumAutoCompiler(min_motif_occurrences=bad_value)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_timeout", [0, -5.0, float("nan"), float("inf"), float("-inf"), True])
def test_skill_publish_lock_rejects_invalid_timeout(tmp_path, bad_timeout: object) -> None:
    with (
        pytest.raises(ValueError, match="timeout_s"),
        _skill_publish_lock(tmp_path, "demo-skill", timeout_s=bad_timeout),  # type: ignore[arg-type]
    ):
        pass


@pytest.mark.parametrize("bad_occ", [0, -2, True, False, 2.0])
def test_auto_compile_and_publish_rejects_invalid_min_occurrences(bad_occ: object) -> None:
    with pytest.raises(ValueError, match="min_occurrences"):
        auto_compile_and_publish_to_primary_root(sequences=[], min_occurrences=bad_occ)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raw_conf", "expected"),
    [
        (float("nan"), None),
        (float("inf"), None),
        (float("-inf"), None),
        (-0.2, None),
        (True, None),
        (0.0, 0.0),
        (0.75, 0.75),
        (1.0, 1.0),
        (2.0, 0.5),
        (8.0, 1.0),
    ],
)
def test_extract_heal_strategy_and_confidence_rejects_non_finite_and_negative(
    raw_conf: object,
    expected: float | None,
) -> None:
    strategy, conf = _extract_heal_strategy_and_confidence(
        {"answers": {"heal_strategy": "retry", "heal_confidence": raw_conf}}
    )
    assert strategy == "retry"
    if expected is None:
        assert conf is None
    else:
        assert conf is not None
        assert math.isfinite(conf)
        assert conf == pytest.approx(expected)


@pytest.mark.parametrize("bad_sla", [0, -10.0, float("nan"), float("inf"), float("-inf"), True])
def test_dag_runner_rejects_invalid_sla_ms(bad_sla: object) -> None:
    with pytest.raises(CerebellumError, match="sla_ms"):
        CerebellumDagRunner(sla_ms=bad_sla)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "bad_conf",
    [-0.01, 1.01, float("nan"), float("inf"), float("-inf"), True, False],
)
def test_dag_runner_rejects_invalid_confidence_threshold(bad_conf: object) -> None:
    with pytest.raises(CerebellumError, match="confidence_threshold"):
        CerebellumDagRunner(confidence_threshold=bad_conf)  # type: ignore[arg-type]
