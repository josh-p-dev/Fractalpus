"""Behavioral tests for HF-2 (#9261): glob-overlap conflict matrix & normalization verifier."""
from __future__ import annotations

import json

import pytest

from fractalpus.board_cells.glob_overlap import (
    find_epic_glob_overlaps,
    globs_may_overlap,
    normalize_owned_glob,
    verify_glob_overlap_matrix,
    verify_plan_glob_disjointness,
)
from fractalpus.board_cells.glob_overlap_matrix_verifier import (
    MATRIX_SYMMETRY_VIOLATION,
    NORM_BACKSLASH_REMAINING,
    NORM_DOT_SLASH_PREFIX,
    NORM_DUPLICATE_SLASH,
    NORM_INVALID,
    NORM_NOT_IDEMPOTENT,
    NORM_PREFIX_REMAINING,
    NORM_WHITESPACE,
    build_conflict_matrix,
    classify_collision_kind,
    strip_owned_glob_prefix,
    verify_glob_conflict_matrix,
    verify_glob_normalization,
    verify_owned_glob_matrix,
)


def test_normalize_backslashes_and_slashes() -> None:
    assert normalize_owned_glob(r"fractalpus\board_cells\glob_overlap.py") == (
        "fractalpus/board_cells/glob_overlap.py"
    )
    assert normalize_owned_glob("fractalpus//board_cells///glob_overlap.py") == (
        "fractalpus/board_cells/glob_overlap.py"
    )


def test_normalize_leading_dot_slash_and_whitespace() -> None:
    assert normalize_owned_glob("  ./fractalpus/board_cells/glob_overlap.py  ") == (
        "fractalpus/board_cells/glob_overlap.py"
    )
    assert normalize_owned_glob(r"  .\./fractalpus\board_cells\a.py ") == (
        "fractalpus/board_cells/a.py"
    )


def test_normalize_new_module_prefix_variants() -> None:
    expected = "fractalpus/board_cells/new_cell.py"
    assert strip_owned_glob_prefix("new-module:fractalpus/board_cells/new_cell.py") == expected
    assert normalize_owned_glob("new-module:fractalpus/board_cells/new_cell.py") == expected
    assert normalize_owned_glob("NEW-MODULE: ./fractalpus\\board_cells//new_cell.py ") == expected
    assert normalize_owned_glob("New-Module:fractalpus/board_cells/new_cell.py") == (
        normalize_owned_glob("fractalpus/board_cells/new_cell.py")
    )


def test_normalize_idempotency() -> None:
    samples = [
        "fractalpus/board_cells/glob_overlap.py",
        r"  NEW-MODULE:.\fractalpus//board_cells\*.py  ",
        "./tests/test_*.py",
        "fractalpus/**/verifier.py",
    ]
    report = verify_glob_normalization(samples)
    assert report["ok"] is True
    assert report["violations"] == 0
    assert report["findings"] == []
    for norm in report["normalized_patterns"]:
        assert normalize_owned_glob(norm) == norm


@pytest.mark.parametrize(
    "bad_input",
    [
        "",
        "   ",
        "new-module:",
        "NEW-MODULE:   ",
        "/abs/path/file.py",
        "new-module:/abs/path/file.py",
        "fractalpus/../secret.py",
        "new-module:../secret.py",
    ],
)
def test_normalize_rejects_invalid_inputs(bad_input: str) -> None:
    with pytest.raises(ValueError):
        normalize_owned_glob(bad_input)


def test_verify_glob_normalization_reports_bad_normalizer_codes() -> None:
    assert verify_glob_normalization(["new-module:"], normalizer=normalize_owned_glob)["findings"][0]["code"] == NORM_INVALID
    assert verify_glob_normalization(["a"], normalizer=lambda s: f"  {s}  ")["findings"][0]["code"] == NORM_WHITESPACE
    assert verify_glob_normalization(["a"], normalizer=lambda _s: "new-module:a.py")["findings"][0]["code"] == NORM_PREFIX_REMAINING
    assert verify_glob_normalization(["a"], normalizer=lambda _s: r"a\b.py")["findings"][0]["code"] == NORM_BACKSLASH_REMAINING
    assert verify_glob_normalization(["a"], normalizer=lambda _s: "a//b.py")["findings"][0]["code"] == NORM_DUPLICATE_SLASH
    assert verify_glob_normalization(["a"], normalizer=lambda _s: "./a.py")["findings"][0]["code"] == NORM_DOT_SLASH_PREFIX

    def _non_idempotent(s: str) -> str:
        return s + "x"

    non_idem = verify_glob_normalization(["a"], normalizer=_non_idempotent)
    assert non_idem["ok"] is False
    assert any(f["code"] == NORM_NOT_IDEMPOTENT for f in non_idem["findings"])


def test_exact_collision_detection() -> None:
    lanes = {
        "lane-a": ["new-module:./fractalpus\\board_cells/shared.py"],
        "lane-b": ["fractalpus//board_cells/shared.py"],
    }
    report = build_conflict_matrix(lanes)
    assert report["ok"] is False
    assert report["symmetric"] is True
    assert report["lane_count"] == 2
    assert report["pair_count"] == 1
    assert report["collision_count"] == 1
    assert report["exact_collision_count"] == 1
    assert report["wildcard_collision_count"] == 0
    assert report["collisions"][0]["kind"] == "exact"
    assert classify_collision_kind("a/b.py", "a/b.py") == "exact"


@pytest.mark.parametrize(
    ("pat_a", "pat_b"),
    [
        ("fractalpus/board_cells/*.py", "fractalpus/board_cells/glob_overlap.py"),
        ("fractalpus/**/glob_*.py", "fractalpus/board_cells/glob_overlap.py"),
        ("fractalpus/pre**fix.py", "fractalpus/pre/mid/fix.py"),
        ("fractalpus/a?.py", "fractalpus/ab.py"),
        ("fractalpus/[ab].py", "fractalpus/a.py"),
        ("fractalpus/board_cells", "fractalpus/board_cells/glob_overlap.py"),
    ],
)
def test_wildcard_and_prefix_collisions(pat_a: str, pat_b: str) -> None:
    assert globs_may_overlap(pat_a, pat_b) is True
    assert globs_may_overlap(pat_b, pat_a) is True
    report = verify_glob_conflict_matrix({"lane-a": [pat_a], "lane-b": [pat_b]})
    assert report["ok"] is False
    assert report["wildcard_collision_count"] == 1
    assert report["exact_collision_count"] == 0
    assert report["symmetric"] is True


def test_disjoint_lanes_produce_clean_verdict() -> None:
    lanes = {
        "lane-a": ["fractalpus/board_cells/alpha.py"],
        "lane-b": ["fractalpus/board_cells/beta.py"],
        "lane-c": ["tests/test_gamma.py"],
    }
    report = verify_owned_glob_matrix(lanes)
    assert report["ok"] is True
    assert report["violations"] == 0
    assert report["collision_count"] == 0
    assert report["lane_count"] == 3
    assert report["pair_count"] == 3
    assert report["exact_collision_count"] == 0
    assert report["wildcard_collision_count"] == 0
    assert report["symmetric"] is True
    assert report["findings"] == []


def test_symmetry_violation_detected() -> None:
    def _asymmetric(a: str, b: str) -> bool:
        return a.endswith("a.py") and b.endswith("b.py")

    report = verify_glob_conflict_matrix(
        {"lane-1": ["src/a.py"], "lane-2": ["src/b.py"]},
        overlap_fn=_asymmetric,
    )
    assert report["ok"] is False
    assert report["symmetric"] is False
    assert any(f["code"] == MATRIX_SYMMETRY_VIOLATION for f in report["findings"])


def test_receipt_is_json_serializable_and_has_required_summary_fields() -> None:
    report = verify_owned_glob_matrix({
        "lane-a": ["fractalpus/board_cells/a.py"],
        "lane-b": ["fractalpus/board_cells/*.py"],
    })
    roundtrip = json.loads(json.dumps(report))
    for key in (
        "ok",
        "violations",
        "collision_count",
        "lane_count",
        "pair_count",
        "exact_collision_count",
        "wildcard_collision_count",
        "symmetric",
        "findings",
        "checked_at",
    ):
        assert key in roundtrip
    assert roundtrip["collision_count"] == 1
    assert roundtrip["wildcard_collision_count"] == 1


def test_glob_overlap_integration_hook_and_existing_apis() -> None:
    verdict = verify_glob_overlap_matrix({
        "lane-a": ["new-module:fractalpus/a.py"],
        "lane-b": ["fractalpus/b.py"],
    })
    assert verdict["ok"] is True
    assert verdict["normalized_patterns"]["lane-a"] == ["fractalpus/a.py"]

    disjoint = verify_plan_glob_disjointness([
        {"title": "A", "owned_globs": ["fractalpus/a.py"]},
        {"title": "B", "owned_globs": ["fractalpus/b.py"]},
    ])
    assert disjoint["ok"] is True

    epic_overlaps = find_epic_glob_overlaps({
        "epics": [
            {"key": "E1", "title": "Epic 1", "owned_globs": ["fractalpus/x.py"]},
            {"key": "E2", "title": "Epic 2", "owned_globs": ["new-module:fractalpus/x.py"]},
        ]
    })
    assert len(epic_overlaps) == 1
