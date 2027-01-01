"""Behavioral parity and adversarial conflict-graph tests for merge_batch_planner strangler extraction."""

from __future__ import annotations

import subprocess
import sys

from fractalpus.autopilot import merge_batch_planner, merge_train_v2
from fractalpus.autopilot.merge_batch_planner import (
    PREligibilityResult,
    build_conflict_graph,
    evaluate_pr_eligibility,
    order_disjoint_prs,
    order_disjoint_prs_with_receipt,
    plan_disjoint_waves,
    plan_speculative_rebase_waves,
)


def _make_pr_dict(
    number: int,
    files: list[str],
    *,
    priority: int = 100,
    branch: str | None = None,
    created_at: str = "2026-01-01T00:00:00Z",
) -> dict[str, object]:
    return {
        "number": number,
        "headRefName": branch if branch is not None else f"feat/pr-{number}",
        "headRefOid": f"{number:040x}",
        "createdAt": created_at,
        "priority": priority,
        "files": [{"path": p} for p in files],
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "CLEAN",
        "isDraft": False,
        "statusCheckRollup": [{"name": "pytest", "conclusion": "SUCCESS", "status": "COMPLETED"}],
    }


def _make_eligibility_result(
    pr_number: int,
    files: list[str],
    *,
    created_at: str = "2026-01-01T00:00:00Z",
) -> PREligibilityResult:
    return PREligibilityResult(
        pr_number=pr_number,
        head_ref=f"feat/pr-{pr_number}",
        eligible=True,
        reason="eligible",
        escalate=False,
        files=list(files),
        created_at=created_at,
        head_sha=f"{pr_number:040x}",
        ci_green=True,
    )


def test_reexport_parity_and_standalone_import() -> None:
    """Public re-exports on merge_train_v2 must point to merge_batch_planner callables."""
    names = (
        "order_disjoint_prs",
        "order_disjoint_prs_with_receipt",
        "evaluate_pr_eligibility",
        "build_conflict_graph",
        "plan_disjoint_waves",
        "plan_speculative_rebase_waves",
    )
    for name in names:
        assert getattr(merge_train_v2, name) is getattr(merge_batch_planner, name)

    # Importing merge_batch_planner in a fresh interpreter must succeed without circular imports.
    proc = subprocess.run(
        [sys.executable, "-c", "import fractalpus.autopilot.merge_batch_planner"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr


def test_disjoint_prs_single_wave_no_invented_cap() -> None:
    """25+ disjoint PRs must land in a single parallel wave in deterministic priority order."""
    count = 30
    prs = [
        _make_pr_dict(100 + i, [f"src/mod_{i}.py"], priority=(count - i))
        for i in range(count)
    ]

    waves = plan_disjoint_waves(prs)
    assert len(waves) == 1
    assert len(waves[0]) == count
    # Lower default priority value comes first: i=count-1 has priority=1, PR 129.
    expected_order = [100 + (count - 1 - k) for k in range(count)]
    assert [int(pr["number"]) for pr in waves[0]] == expected_order

    # Same invariant via order_disjoint_prs_with_receipt (Python fallback).
    elig = [
        _make_eligibility_result(200 + i, [f"pkg/f_{i}.py"], created_at=f"2026-01-01T00:{i:02d}:00Z")
        for i in range(count)
    ]
    selected, deferred, wave_groups, receipt = order_disjoint_prs_with_receipt(elig, force_python=True)
    assert len(wave_groups) == 1
    assert len(selected) == count
    assert deferred == []
    assert receipt.backend == "python_fallback"
    assert receipt.pr_count == count
    assert receipt.wave_count == 1
    assert [pr.pr_number for pr in selected] == [200 + i for i in range(count)]


def test_conflicting_prs_partitioned_deterministically() -> None:
    """Exact file overlaps and glob overlaps must be separated with zero false overlaps."""
    prs = [
        _make_pr_dict(1, ["src/shared.py"], priority=1),
        _make_pr_dict(2, ["src/shared.py", "src/other.py"], priority=2),
        _make_pr_dict(3, ["src/independent.py"], priority=3),
        _make_pr_dict(4, ["src/*.py"], priority=4),
        _make_pr_dict(5, ["docs/readme.md"], priority=5),
    ]

    graph = build_conflict_graph(prs)
    assert graph[1] == {2, 4}
    assert graph[2] == {1, 4}
    assert graph[3] == {4}
    assert graph[4] == {1, 2, 3}
    assert graph[5] == set()

    waves = plan_disjoint_waves(prs)
    assert [[int(pr["number"]) for pr in w] for w in waves] == [
        [1, 3, 5],
        [2],
        [4],
    ]

    # Verify zero intra-wave conflicts across all planned waves.
    for wave in waves:
        nums = [int(pr["number"]) for pr in wave]
        for idx, num_a in enumerate(nums):
            for num_b in nums[idx + 1 :]:
                assert num_b not in graph[num_a]


def test_plan_speculative_rebase_waves() -> None:
    """Speculative rebase plans must preserve wave ordering, branches, sizes, and base branch."""
    prs = [
        _make_pr_dict(10, ["a.py"], priority=1, branch="feat/a"),
        _make_pr_dict(11, ["a.py"], priority=2, branch="feat/b"),
        _make_pr_dict(12, ["b.py"], priority=1, branch="feat/c"),
    ]
    waves = plan_disjoint_waves(prs)
    plans = plan_speculative_rebase_waves(waves, base_branch="release/v1")

    assert plans == [
        {
            "wave_index": 0,
            "base_branch": "release/v1",
            "pr_numbers": [10, 12],
            "branches": ["feat/a", "feat/c"],
            "speculative": True,
            "size": 2,
        },
        {
            "wave_index": 1,
            "base_branch": "release/v1",
            "pr_numbers": [11],
            "branches": ["feat/b"],
            "speculative": True,
            "size": 1,
        },
    ]
    assert plan_speculative_rebase_waves([]) == []


def test_adversarial_edge_cases() -> None:
    """Empty input, single PR, clique, diamond graph, duplicate/missing files, and tie-breaking."""
    # Empty
    assert build_conflict_graph([]) == {}
    assert plan_disjoint_waves([]) == []

    # Single PR
    single = [_make_pr_dict(7, ["only.py"])]
    assert build_conflict_graph(single) == {7: set()}
    assert [[int(p["number"]) for p in w] for w in plan_disjoint_waves(single)] == [[7]]

    # All-conflicting clique (K4)
    clique = [_make_pr_dict(i, ["hot.py"], priority=10) for i in range(1, 5)]
    clique_graph = build_conflict_graph(clique)
    assert all(len(neighbors) == 3 for neighbors in clique_graph.values())
    assert [[int(p["number"]) for p in w] for w in plan_disjoint_waves(clique)] == [[1], [2], [3], [4]]

    # Diamond conflict graph: 1 overlaps 2 and 3; 4 overlaps 2 and 3; 1 & 4 disjoint, 2 & 3 disjoint.
    diamond = [
        _make_pr_dict(1, ["a.py", "b.py"], priority=1),
        _make_pr_dict(2, ["a.py", "c.py"], priority=2),
        _make_pr_dict(3, ["b.py", "d.py"], priority=3),
        _make_pr_dict(4, ["c.py", "d.py"], priority=4),
    ]
    dg = build_conflict_graph(diamond)
    assert dg[1] == {2, 3}
    assert dg[4] == {2, 3}
    assert 4 not in dg[1]
    assert 3 not in dg[2]
    assert [[int(p["number"]) for p in w] for w in plan_disjoint_waves(diamond)] == [[1, 4], [2, 3]]

    # Duplicate/missing file lists & deterministic priority tie-breaking.
    messy = [
        {"number": 30, "priority": 5, "files": []},
        {"number": 10, "priority": 5, "files": [{"path": "dup.py"}, {"path": "dup.py"}]},
        {"number": 20, "priority": 5},
    ]
    waves = plan_disjoint_waves(messy)
    assert [[int(p["number"]) for p in w] for w in waves] == [[10, 20, 30]]


def test_evaluate_pr_eligibility_and_order_disjoint_prs_parity() -> None:
    """Eligibility evaluation and wrapper ordering must work identically across both modules."""
    pr = _make_pr_dict(42, ["src/ok.py"])
    res_planner = evaluate_pr_eligibility(pr)
    res_v2 = merge_train_v2.evaluate_pr_eligibility(pr)
    assert res_planner.eligible is True
    assert res_planner == res_v2

    selected, deferred = order_disjoint_prs(
        [
            _make_eligibility_result(1, ["x.py"], created_at="2026-01-01T00:00:00Z"),
            _make_eligibility_result(2, ["x.py"], created_at="2026-01-01T00:01:00Z"),
            _make_eligibility_result(3, ["y.py"], created_at="2026-01-01T00:02:00Z"),
        ]
    )
    assert [p.pr_number for p in selected] == [1, 3]
    assert len(deferred) == 1
    assert deferred[0][0].pr_number == 2
    assert deferred[0][1] == ["x.py"]
