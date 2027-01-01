"""Behavioral and adversarial tests for ES-2 #8831 PCP Fidelity Auditor (Epic #8827)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.commute_copilot import IMMUTABLE_HARD_WALLS
from fractalpus.consolidation.memory_cone_fidelity import verify_pcp_fidelity
from fractalpus.memory_cells.pcp_fidelity_auditor import (
    DEFAULT_MAX_PCP_CHARS,
    PcpFidelityAuditError,
    PcpFidelityAuditReport,
    audit_pcp_fidelity,
)

SAMPLE_DIRECTIVES: tuple[str, ...] = (
    "Preserve all human rulings verbatim across shift rotations.",
    "Never suppress failing receipt checks or bypass hard walls.",
)
SAMPLE_ANCHORS: tuple[str, ...] = ("#8827", "#8831")


def _build_complete_pcp(
    *,
    hard_walls: tuple[str, ...] = IMMUTABLE_HARD_WALLS,
    directives: tuple[str, ...] = SAMPLE_DIRECTIVES,
    anchors: tuple[str, ...] = SAMPLE_ANCHORS,
) -> str:
    """Build a synthetic PCP containing the requested walls, directives, and anchors."""
    sections = [
        "# Post-Compaction Prompt",
        "## Hard Safety Walls",
        *[f"- {wall}" for wall in hard_walls],
        "## Human Directives",
        *[f"- {directive}" for directive in directives],
        "## Anchors",
        " ".join(anchors),
    ]
    return "\n".join(sections)


def test_complete_pcp_passes_and_roundtrips() -> None:
    pcp = _build_complete_pcp()
    assert len(pcp) <= DEFAULT_MAX_PCP_CHARS

    report = audit_pcp_fidelity(
        pcp,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
    )

    assert isinstance(report, PcpFidelityAuditReport)
    assert report.passed is True
    assert report.within_budget is True
    assert report.pcp_chars == len(pcp)
    assert report.missing_hard_walls == []
    assert report.missing_directives == []
    assert report.missing_anchors == []
    assert report.failure_reasons == []

    expected_digest = hashlib.sha384(pcp.encode("utf-8")).hexdigest()
    assert len(report.sha384) == 96
    assert report.sha384 == expected_digest

    as_dict = report.to_dict()
    roundtripped = json.loads(report.to_json())
    assert roundtripped == as_dict
    assert roundtripped["passed"] is True
    assert roundtripped["within_budget"] is True
    assert roundtripped["sha384"] == expected_digest
    assert roundtripped["missing_hard_walls"] == []
    assert roundtripped["missing_directives"] == []
    assert roundtripped["missing_anchors"] == []
    assert roundtripped["failure_reasons"] == []


@pytest.mark.parametrize("wall", IMMUTABLE_HARD_WALLS)
def test_missing_hard_wall_fails_closed(wall: str) -> None:
    remaining_walls = tuple(w for w in IMMUTABLE_HARD_WALLS if w != wall)
    pcp = _build_complete_pcp(hard_walls=remaining_walls)

    report = audit_pcp_fidelity(
        pcp,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
    )

    assert report.passed is False
    assert report.missing_hard_walls == [wall]
    assert report.missing_directives == []
    assert report.missing_anchors == []
    assert any(wall in reason for reason in report.failure_reasons)


def test_missing_directive_fails_closed_and_whitespace_normalized_matches() -> None:
    dropped = SAMPLE_DIRECTIVES[0]
    pcp_missing = _build_complete_pcp(directives=SAMPLE_DIRECTIVES[1:])

    report_missing = audit_pcp_fidelity(
        pcp_missing,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
    )

    assert report_missing.passed is False
    assert report_missing.missing_directives == [dropped]
    assert report_missing.missing_hard_walls == []
    assert report_missing.missing_anchors == []

    wrapped_directive = (
        "Preserve   all\n"
        "  human   rulings\tverbatim\n"
        "across shift rotations."
    )
    pcp_wrapped = _build_complete_pcp(
        directives=(wrapped_directive, SAMPLE_DIRECTIVES[1])
    )

    report_wrapped = audit_pcp_fidelity(
        pcp_wrapped,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
    )

    assert report_wrapped.passed is True
    assert report_wrapped.missing_directives == []
    assert report_wrapped.failure_reasons == []


def test_missing_anchor_fails_closed() -> None:
    pcp = _build_complete_pcp(anchors=("#8827",))

    report = audit_pcp_fidelity(
        pcp,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
    )

    assert report.passed is False
    assert report.missing_anchors == ["#8831"]
    assert report.missing_hard_walls == []
    assert report.missing_directives == []


def test_anchor_prefix_and_superstring_boundary() -> None:
    pcp_short = _build_complete_pcp(anchors=("#8827", "#883"))
    report_short = audit_pcp_fidelity(
        pcp_short,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=("#8827", "#8831"),
    )
    assert report_short.passed is False
    assert report_short.missing_anchors == ["#8831"]

    pcp_long = _build_complete_pcp(anchors=("#8827", "#8831"))
    report_long = audit_pcp_fidelity(
        pcp_long,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=("#8827", "#883"),
    )
    assert report_long.passed is False
    assert report_long.missing_anchors == ["#883"]


def test_max_pcp_chars_exact_and_over_by_one_boundary() -> None:
    pcp = _build_complete_pcp()
    exact_budget = len(pcp)

    report_exact = audit_pcp_fidelity(
        pcp,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
        max_pcp_chars=exact_budget,
    )
    assert report_exact.passed is True
    assert report_exact.within_budget is True
    assert report_exact.pcp_chars == exact_budget

    tight_budget = exact_budget - 1
    report_over = audit_pcp_fidelity(
        pcp,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
        max_pcp_chars=tight_budget,
    )
    assert report_over.within_budget is False
    assert report_over.passed is False
    assert report_over.pcp_chars == tight_budget + 1


def test_strict_mode_raises_error_carrying_failed_report() -> None:
    pcp = _build_complete_pcp(anchors=("#8827",))

    with pytest.raises(PcpFidelityAuditError) as exc_info:
        audit_pcp_fidelity(
            pcp,
            required_directives=SAMPLE_DIRECTIVES,
            required_anchors=SAMPLE_ANCHORS,
            strict=True,
        )

    assert isinstance(exc_info.value.report, PcpFidelityAuditReport)
    assert exc_info.value.report.passed is False
    assert exc_info.value.report.missing_anchors == ["#8831"]


def test_verify_pcp_fidelity_writes_receipt_on_pass_and_strict_fail(
    tmp_path: Path,
) -> None:
    pass_receipt = tmp_path / "receipts" / "pcp_fidelity.json"
    pcp_ok = _build_complete_pcp()

    report_ok = verify_pcp_fidelity(
        pcp_ok,
        required_directives=SAMPLE_DIRECTIVES,
        required_anchors=SAMPLE_ANCHORS,
        receipt_path=pass_receipt,
        strict=True,
    )

    assert pass_receipt.is_file()
    persisted_ok = json.loads(pass_receipt.read_text(encoding="utf-8"))
    assert persisted_ok == report_ok.to_dict()
    assert persisted_ok["passed"] is True
    assert persisted_ok["sha384"] == hashlib.sha384(pcp_ok.encode("utf-8")).hexdigest()

    fail_receipt = tmp_path / "receipts" / "pcp_fidelity_fail.json"
    pcp_bad = _build_complete_pcp(hard_walls=IMMUTABLE_HARD_WALLS[:-1])

    with pytest.raises(PcpFidelityAuditError) as exc_info:
        verify_pcp_fidelity(
            pcp_bad,
            required_directives=SAMPLE_DIRECTIVES,
            required_anchors=SAMPLE_ANCHORS,
            receipt_path=fail_receipt,
            strict=True,
        )

    assert fail_receipt.is_file()
    persisted_fail = json.loads(fail_receipt.read_text(encoding="utf-8"))
    assert persisted_fail == exc_info.value.report.to_dict()
    assert persisted_fail["passed"] is False
    assert persisted_fail["missing_hard_walls"] == [IMMUTABLE_HARD_WALLS[-1]]
