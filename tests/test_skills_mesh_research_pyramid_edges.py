"""Focused edge-case tests for handoff_auditor and bitemporal_pyramid."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from fractalpus.research.bitemporal_pyramid import (
    BiTemporalHypergraph,
    BiTemporalRecord,
    PPRRecallResult,
    _extract_drift_verdict,
    is_record_active,
    load_pyramid_records,
    refresh_pyramid,
)
from fractalpus.skills_mesh.handoff_auditor import (
    _parse_skill_frontmatter,
    audit_handoffs,
    audit_skill_descriptions,
)

# ---------------------------------------------------------------------------
# handoff_auditor edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_input", [None, 123, {}])
def test_parse_skill_frontmatter_rejects_non_string(bad_input: Any) -> None:
    with pytest.raises(TypeError):
        _parse_skill_frontmatter(bad_input)


@pytest.mark.parametrize("bad_limit", [0, -1, True, 1.5])
def test_audit_skill_descriptions_rejects_invalid_max_prefix_chars(
    tmp_path: Path,
    bad_limit: Any,
) -> None:
    with pytest.raises(ValueError):
        audit_skill_descriptions(tmp_path, max_prefix_chars=bad_limit)


def test_audit_handoffs_rejects_missing_directory(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    with pytest.raises(ValueError):
        audit_handoffs(missing)


def test_audit_handoffs_rejects_regular_file(tmp_path: Path) -> None:
    regular_file = tmp_path / "not_a_dir.txt"
    regular_file.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError):
        audit_handoffs(regular_file)


def test_parse_skill_frontmatter_unclosed_yaml_is_safe() -> None:
    parsed = _parse_skill_frontmatter("---\nname: x\n")
    assert parsed.present is False


def test_audit_handoffs_empty_directory(tmp_path: Path) -> None:
    report = audit_handoffs(tmp_path)
    assert report.ok is True
    assert report.files_scanned == 0
    assert report.findings == []


# ---------------------------------------------------------------------------
# bitemporal_pyramid edge cases
# ---------------------------------------------------------------------------


def test_bitemporal_record_rejects_inverted_timestamps() -> None:
    with pytest.raises(ValueError):
        BiTemporalRecord(
            record_id="r1",
            kind="k",
            summary="s",
            t_valid="2026-05-02T00:00:00Z",
            t_invalid="2026-05-01T00:00:00Z",
        )


def test_bitemporal_record_accepts_same_valid_and_invalid_boundary() -> None:
    rec = BiTemporalRecord(
        record_id="r1",
        kind="k",
        summary="s",
        t_valid="2026-05-01T00:00:00Z",
        t_invalid="2026-05-01T00:00:00Z",
    )
    assert rec.t_valid == rec.t_invalid


def test_invalid_timestamp_strings_raise_value_error() -> None:
    graph = BiTemporalHypergraph()
    with pytest.raises(ValueError):
        graph.query_as_of(as_of_event_time="not-a-date")

    rec = {
        "valid_from": "2026-05-01T00:00:00Z",
        "invalid_at": None,
    }
    with pytest.raises(ValueError):
        is_record_active(rec, as_of="not-a-date")


@pytest.mark.parametrize(
    "answer",
    [
        {"drift_score": float("nan")},
        {"drift_score": float("inf")},
        {"drift_score": float("-inf")},
        [{"id": "drift_score", "score": float("nan")}],
    ],
)
def test_extract_drift_verdict_rejects_non_finite_scores(answer: Any) -> None:
    with pytest.raises(ValueError):
        _extract_drift_verdict(answer)


@pytest.mark.parametrize("bad_budget", [float("nan"), float("inf"), float("-inf"), -0.01, True])
def test_refresh_pyramid_rejects_invalid_budget_usd(
    tmp_path: Path,
    bad_budget: Any,
) -> None:
    ledger = tmp_path / "pyramid.jsonl"
    with pytest.raises(ValueError):
        refresh_pyramid([], pyramid_path=ledger, budget_usd=bad_budget)


@pytest.mark.parametrize("bad_score", [float("nan"), float("inf"), float("-inf"), True, False])
def test_ppr_recall_result_rejects_invalid_score(bad_score: Any) -> None:
    rec = BiTemporalRecord(
        record_id="r1",
        kind="k",
        summary="s",
        t_valid="2026-05-01T00:00:00Z",
    )
    with pytest.raises(ValueError):
        PPRRecallResult(record=rec, score=bad_score, hop_distance=0)


def test_ppr_recall_result_rejects_negative_hop_distance() -> None:
    rec = BiTemporalRecord(
        record_id="r1",
        kind="k",
        summary="s",
        t_valid="2026-05-01T00:00:00Z",
    )
    with pytest.raises(ValueError):
        PPRRecallResult(record=rec, score=0.5, hop_distance=-1)


def test_empty_pyramid_tiers(tmp_path: Path) -> None:
    graph = BiTemporalHypergraph()
    assert graph.ppr_recall("query") == []
    assert graph.query_as_of() == []

    missing = tmp_path / "missing.jsonl"
    assert load_pyramid_records(missing) == []

    ledger = tmp_path / "empty_pyramid.jsonl"
    summary = refresh_pyramid([], pyramid_path=ledger)
    assert summary["total_records"] == 0
    assert ledger.exists()


@pytest.mark.parametrize("payload", ["[1, 2]", '"str"', "42"])
def test_load_pyramid_records_rejects_non_dict_jsonl_lines(
    tmp_path: Path,
    payload: str,
) -> None:
    ledger = tmp_path / "bad.jsonl"
    ledger.write_text(f"{payload}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_pyramid_records(ledger)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"hops": 0},
        {"hops": True},
        {"damping": 0.0},
        {"damping": 1.0},
        {"damping": float("nan")},
        {"max_iter": 0},
        {"tol": 0.0},
        {"tol": float("inf")},
    ],
)
def test_ppr_recall_parameter_validation(kwargs: dict[str, Any]) -> None:
    graph = BiTemporalHypergraph()
    with pytest.raises(ValueError):
        graph.ppr_recall("query", **kwargs)
