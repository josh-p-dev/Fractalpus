"""Behavioral tests for Planner-Council zero-overlap disjoint file-ownership gate (#5817)."""

from __future__ import annotations

import pytest

from fractalpus.planner_council.contract import (
    globs_can_overlap,
    normalize_repo_path,
    prove_disjoint_ownership,
)
from fractalpus.planner_council.council import PlannerCouncilEngine


def test_exact_and_normalized_path_collisions() -> None:
    overlaps, reason = globs_can_overlap("pkg/a.py", "pkg/a.py")
    assert overlaps is True
    assert reason == "exact_match"

    overlaps, reason = globs_can_overlap(r".\pkg\sub\a.py", "pkg/sub/a.py")
    assert overlaps is True
    assert reason == "exact_match"

    overlaps, reason = globs_can_overlap("./pkg/./a.py", "pkg/a.py")
    assert overlaps is True
    assert reason == "exact_match"


def test_directory_prefix_collisions() -> None:
    overlaps, reason = globs_can_overlap("pkg/sub/", "pkg/sub/file.py")
    assert overlaps is True
    assert reason == "directory_prefix_overlap"

    overlaps, reason = globs_can_overlap("pkg/sub/file.py", "pkg/sub/")
    assert overlaps is True
    assert reason == "directory_prefix_overlap"

    overlaps, reason = globs_can_overlap("pkg/sub/", "pkg/sub/*.py")
    assert overlaps is True
    assert reason == "directory_prefix_overlap"

    overlaps, reason = globs_can_overlap("pkg/", "pkg/sub/")
    assert overlaps is True
    assert reason == "directory_prefix_overlap"

    proof = prove_disjoint_ownership(
        {
            "issue-1": ["pkg/sub/"],
            "issue-2": ["pkg/sub/file.py"],
        }
    )
    assert proof.ok is False
    assert len(proof.conflicts) == 1
    conflict = proof.conflicts[0]
    assert conflict.lane_a == "issue-1"
    assert conflict.lane_b == "issue-2"
    assert conflict.reason == "directory_prefix_overlap"


def test_glob_wildcard_overlap_collisions() -> None:
    overlaps, reason = globs_can_overlap("pkg/*.py", "pkg/a.py")
    assert overlaps is True
    assert reason == "glob_matches_literal"

    overlaps, reason = globs_can_overlap("pkg/**/*.py", "pkg/sub/b.py")
    assert overlaps is True
    assert reason == "glob_matches_literal"

    overlaps, reason = globs_can_overlap("pkg/**", "pkg/a/*")
    assert overlaps is True
    assert reason == "prefix_subsumption"


def test_path_traversal_and_absolute_paths_rejected() -> None:
    for bad in ("../outside.py", "pkg/../secret.py", r"..\escape.py"):
        with pytest.raises(ValueError, match="traversal"):
            normalize_repo_path(bad)
        with pytest.raises(ValueError, match="traversal"):
            globs_can_overlap(bad, "pkg/a.py")

    with pytest.raises(ValueError, match="Absolute path"):
        normalize_repo_path("/etc/passwd")


def test_cleanly_disjoint_many_siblings() -> None:
    lane_globs = {f"issue-{i}": [f"pkg/mod_{i}/file_{i}.py"] for i in range(40)}
    proof = prove_disjoint_ownership(lane_globs)
    assert proof.ok is True
    assert proof.lane_count == 40
    assert proof.conflicts == ()


def test_council_freeze_rejects_overlapping_sibling_lanes() -> None:
    called = {"llm": False}

    def _fail_if_called(seat: str, system_prompt: str, user_prompt: str) -> dict[str, object]:
        called["llm"] = True
        raise AssertionError(f"LLM should not be called on ownership conflict: {seat}")

    engine = PlannerCouncilEngine(
        llm_runner=_fail_if_called,
        allow_live_clients=False,
    )
    result = engine.run_council(
        work_id="epic-5814",
        repo="josh-p-dev/Fractalpus",
        base_sha="72bb31cd00000000000000000000000000000000",
        owned_globs=["pkg/**"],
        intent="Verify fail-closed disjoint ownership freeze gate",
        lane_globs={
            "sub-1": ["pkg/sub/"],
            "sub-2": [r".\pkg\sub\item.py"],
        },
    )
    assert result.ok is False
    assert called["llm"] is False
    assert result.contract is None
    assert result.ownership_proof is not None
    assert result.ownership_proof.ok is False
    assert any("disjoint_ownership_conflict" in err for err in result.errors)
