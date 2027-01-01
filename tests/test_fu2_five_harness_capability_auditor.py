"""Behavioral & adversarial tests for the 5-harness capability auditor (FU-2 #9030)."""

from __future__ import annotations

import json

import pytest

from fractalpus.native_cutover.cross_harness_parity_crucible import (
    run_cross_harness_parity_crucible,
    run_five_harness_capability_audit,
)
from fractalpus.native_cutover.five_harness_capability_auditor import (
    DEFAULT_CORE_MCP_CAPABILITIES,
    REQUIRED_HARNESSES,
    audit_five_harness_capabilities,
    default_five_harness_capability_matrix,
)


def test_complete_matrix_passes_and_is_json_serializable() -> None:
    matrix = default_five_harness_capability_matrix()
    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is True
    assert report.violations == ()
    assert report.non_compliant_harnesses == ()
    assert report.compliant_harnesses == REQUIRED_HARNESSES

    payload = report.to_dict()
    encoded = json.dumps(payload)
    decoded = json.loads(encoded)
    assert decoded["all_harnesses_compliant"] is True
    assert decoded["violations"] == []


@pytest.mark.parametrize("harness", REQUIRED_HARNESSES)
def test_missing_pre_tool_use_fails_closed(harness: str) -> None:
    matrix = default_five_harness_capability_matrix()
    matrix[harness]["hooks"].pop("PreToolUse")

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert harness in report.non_compliant_harnesses
    assert report.results[harness].missing_hooks == ("PreToolUse",)
    assert any(
        v.harness == harness and v.category == "hook" and v.item == "PreToolUse"
        for v in report.violations
    )


@pytest.mark.parametrize("harness", REQUIRED_HARNESSES)
def test_missing_session_start_fails_closed(harness: str) -> None:
    matrix = default_five_harness_capability_matrix()
    matrix[harness]["hooks"].pop("SessionStart")

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert harness in report.non_compliant_harnesses
    assert report.results[harness].missing_hooks == ("SessionStart",)
    assert any(
        v.harness == harness and v.category == "hook" and v.item == "SessionStart"
        for v in report.violations
    )


@pytest.mark.parametrize("harness", REQUIRED_HARNESSES)
def test_fail_closed_guard_disabled_fails_closed(harness: str) -> None:
    matrix = default_five_harness_capability_matrix()
    matrix[harness]["fail_closed_guard"] = False

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert harness in report.non_compliant_harnesses
    assert report.results[harness].fail_closed_guard_ok is False
    assert any(
        v.harness == harness
        and v.category == "fail_closed_guard"
        and v.item == "fail_closed_guard"
        for v in report.violations
    )


@pytest.mark.parametrize("harness", REQUIRED_HARNESSES)
def test_fail_closed_guard_omitted_fails_closed(harness: str) -> None:
    matrix = default_five_harness_capability_matrix()
    del matrix[harness]["fail_closed_guard"]

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert harness in report.non_compliant_harnesses
    assert report.results[harness].fail_closed_guard_ok is False
    assert any(
        v.harness == harness
        and v.category == "fail_closed_guard"
        and v.item == "fail_closed_guard"
        for v in report.violations
    )


@pytest.mark.parametrize("harness", REQUIRED_HARNESSES)
def test_missing_core_mcp_capability_fails_closed(harness: str) -> None:
    dropped = DEFAULT_CORE_MCP_CAPABILITIES[0]
    matrix = default_five_harness_capability_matrix()
    matrix[harness]["mcp_capabilities"] = [
        cap for cap in matrix[harness]["mcp_capabilities"] if cap != dropped
    ]

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert harness in report.non_compliant_harnesses
    assert report.results[harness].missing_mcp_capabilities == (dropped,)
    assert any(
        v.harness == harness and v.category == "mcp_capability" and v.item == dropped
        for v in report.violations
    )


@pytest.mark.parametrize("empty_matrix", [{}, None])
def test_empty_or_none_matrix_fails_closed(
    empty_matrix: dict[str, dict[str, object]] | None,
) -> None:
    report = audit_five_harness_capabilities(empty_matrix)

    assert report.all_harnesses_compliant is False
    assert report.compliant_harnesses == ()
    assert report.non_compliant_harnesses == REQUIRED_HARNESSES
    assert any(
        v.harness == "<matrix>" and v.category == "matrix" and v.item == "empty_matrix"
        for v in report.violations
    )


def test_unknown_harness_fails_closed() -> None:
    matrix = default_five_harness_capability_matrix()
    matrix["mystery-harness"] = {
        "hooks": {"PreToolUse": True, "SessionStart": True},
        "fail_closed_guard": True,
        "mcp_capabilities": list(DEFAULT_CORE_MCP_CAPABILITIES),
    }

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert "mystery-harness" in report.non_compliant_harnesses
    assert any(
        v.harness == "mystery-harness" and v.category == "matrix"
        for v in report.violations
    )


def test_missing_required_harness_fails_closed() -> None:
    matrix = default_five_harness_capability_matrix()
    missing = REQUIRED_HARNESSES[0]
    del matrix[missing]

    report = audit_five_harness_capabilities(matrix)

    assert report.all_harnesses_compliant is False
    assert missing in report.non_compliant_harnesses
    assert any(
        v.harness == missing and v.category == "matrix" and v.item == "missing_harness"
        for v in report.violations
    )


def test_crucible_wrapper_and_backwards_compatibility() -> None:
    default_report = run_five_harness_capability_audit()
    assert default_report.all_harnesses_compliant is True
    assert default_report.compliant_harnesses == REQUIRED_HARNESSES

    degraded = default_five_harness_capability_matrix()
    degraded["codex"]["fail_closed_guard"] = False
    degraded_report = run_five_harness_capability_audit(degraded)
    assert degraded_report.all_harnesses_compliant is False
    assert "codex" in degraded_report.non_compliant_harnesses

    parity_report = run_cross_harness_parity_crucible()
    assert parity_report.all_passed is True
