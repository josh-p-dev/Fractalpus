"""Behavioral tests for HF-1 (#9259) wave-plan disjointness & dependency graph verifier."""
from __future__ import annotations

import json

from scripts import gh_board  # noqa: F401 - initializes board_cells facade cleanly

from fractalpus.board_cells.wave_plan import validate_wave_plan, verify_wave_plan_graph
from fractalpus.board_cells.wave_plan_disjoint_verifier import (
    format_disjointness_verdict,
    verify_wave_plan_disjointness,
)


def _codes(verdict: dict) -> list[str]:
    return [f["code"] for f in verdict["findings"]]


def test_clean_dag_passes_and_is_json_serializable() -> None:
    plan = {
        "epics": [
            {
                "key": "epic-a",
                "title": "Epic A",
                "owned_globs": ["src/alpha/**"],
                "sub_issues": [
                    {
                        "key": "a-1",
                        "title": "A1",
                        "owned_globs": ["src/alpha/one.py"],
                    },
                    {
                        "key": "a-2",
                        "title": "A2",
                        "owned_globs": ["src/alpha/two.py"],
                        "depends_on": ["a-1"],
                    },
                    {
                        "key": "a-ro",
                        "title": "A Read Only",
                        "read_only": True,
                        "owned_globs": ["src/alpha/one.py"],
                        "blocked_by": "a-2",
                    },
                ],
            },
            {
                "key": "epic-b",
                "title": "Epic B",
                "depends_on": "epic-a",
                "owned_globs": ["src/beta/**"],
            },
        ],
        "standalone_issues": [
            {
                "key": "solo-1",
                "title": "Solo 1",
                "owned_globs": ["docs/guide.md"],
                "parents": ["epic-b"],
            }
        ],
    }
    verdict = verify_wave_plan_disjointness(plan)
    assert verdict["ok"] is True
    assert verdict["findings"] == []
    assert verdict["summary"] == {
        "total_nodes": 6,
        "total_edges": 4,
        "violation_count": 0,
        "self_cycles": 0,
        "cycles": 0,
        "missing_parent_refs": 0,
        "glob_overlaps": 0,
        "invalid_refs": 0,
        "invalid_globs": 0,
    }
    assert isinstance(verdict["checked_at"], str) and "T" in verdict["checked_at"]
    encoded = json.dumps(verdict)
    assert json.loads(encoded)["ok"] is True
    assert "OK" in format_disjointness_verdict(verdict)


def test_direct_self_cycle_detected() -> None:
    plan = {
        "epics": [
            {
                "key": "ep-self",
                "title": "Self",
                "depends_on": ["ep-self"],
            }
        ]
    }
    verdict = verify_wave_plan_disjointness(plan)
    assert verdict["ok"] is False
    assert _codes(verdict) == ["SELF_CYCLE"]
    assert verdict["findings"][0]["cycle_path"] == ["ep-self", "ep-self"]
    assert verdict["summary"]["self_cycles"] == 1
    assert verdict["summary"]["violation_count"] == 1


def test_two_and_three_node_cycles_detected() -> None:
    plan_2 = {
        "standalone_issues": [
            {"key": "a", "title": "A", "depends_on": ["b"]},
            {"key": "b", "title": "B", "dependencies": ["a"]},
        ]
    }
    v2 = verify_wave_plan_disjointness(plan_2)
    assert v2["ok"] is False
    assert _codes(v2) == ["DEPENDENCY_CYCLE"]
    assert v2["findings"][0]["cycle_path"] == ["a", "b", "a"]
    assert v2["summary"]["cycles"] == 1

    plan_3 = {
        "standalone_issues": [
            {"key": "n1", "title": "N1", "blocked_by": ["n2"]},
            {"key": "n2", "title": "N2", "parent_key": "n3"},
            {"key": "n3", "title": "N3", "parent": "n1"},
        ]
    }
    v3 = verify_wave_plan_disjointness(plan_3)
    assert v3["ok"] is False
    assert _codes(v3) == ["DEPENDENCY_CYCLE"]
    assert v3["findings"][0]["cycle_path"] == ["n1", "n2", "n3", "n1"]
    assert v3["summary"]["cycles"] == 1


def test_missing_parent_and_dependency_refs() -> None:
    plan = {
        "standalone_issues": [
            {
                "key": "t1",
                "title": "T1",
                "depends_on": ["ghost-dep"],
                "blocked_by": "ghost-block",
                "parent": "ghost-parent",
            }
        ]
    }
    verdict = verify_wave_plan_disjointness(plan)
    assert verdict["ok"] is False
    assert _codes(verdict) == ["MISSING_PARENT_REF", "MISSING_PARENT_REF", "MISSING_PARENT_REF"]
    assert verdict["summary"]["missing_parent_refs"] == 3


def test_invalid_refs_and_invalid_globs() -> None:
    plan = {
        "standalone_issues": [
            {
                "key": "bad-node",
                "title": "Bad",
                "depends_on": [123, ""],
                "parent": {"bad": True},
                "owned_globs": ["/abs/path.py", "../escape.py", ""],
            }
        ]
    }
    verdict = verify_wave_plan_disjointness(plan)
    assert verdict["ok"] is False
    assert verdict["summary"]["invalid_refs"] == 3
    assert verdict["summary"]["invalid_globs"] == 3
    assert set(_codes(verdict)) == {"INVALID_REF", "INVALID_GLOB"}


def test_invalid_plan_root() -> None:
    verdict = verify_wave_plan_disjointness(["not", "a", "dict"])
    assert verdict["ok"] is False
    assert _codes(verdict) == ["INVALID_PLAN"]
    assert "FAILED" in format_disjointness_verdict(verdict)


def test_overlapping_globs_across_epics_subs_and_standalone() -> None:
    plan = {
        "epics": [
            {
                "key": "ep1",
                "title": "Ep1",
                "sub_issues": [
                    {"key": "s1", "title": "S1", "owned_globs": ["pkg/shared.py"]},
                    {"key": "s2", "title": "S2", "owned_globs": ["pkg/shared.py"]},
                ],
            },
            {
                "key": "ep2",
                "title": "Ep2",
                "owned_globs": ["pkg/**"],
            },
        ],
        "standalone_issues": [
            {"key": "solo-a", "title": "Solo A", "owned_globs": ["pkg/other.py"]},
            {"key": "solo-b", "title": "Solo B", "owned_globs": ["pkg/*.py"]},
        ],
    }
    verdict = verify_wave_plan_disjointness(plan)
    assert verdict["ok"] is False
    assert verdict["summary"]["glob_overlaps"] >= 3
    scopes = {f["scope"] for f in verdict["findings"] if f["code"] == "GLOB_OVERLAP"}
    assert "epic:ep1:sub_issues" in scopes
    assert "sibling_epics" in scopes
    assert "standalone_issues" in scopes
    assert "standalone_vs_epic" in scopes


def test_wave_plan_integration_and_backwards_compat() -> None:
    plan = {
        "epics": [
            {"key": "e1", "title": "E1", "owned_globs": ["a/**"], "depends_on": ["missing"]},
            {"key": "e2", "title": "E2", "owned_globs": ["a/file.py"]},
        ]
    }
    verdict = verify_wave_plan_graph(plan)
    assert verdict["ok"] is False
    assert verdict["summary"]["missing_parent_refs"] == 1
    assert verdict["summary"]["glob_overlaps"] == 1

    # Default validate_wave_plan preserves existing behavior
    errs_default = validate_wave_plan(plan)
    assert errs_default == []

    # check_disjoint=True preserves exact prefix
    errs_disjoint = validate_wave_plan(plan, check_disjoint=True)
    assert len(errs_disjoint) == 1
    assert errs_disjoint[0].startswith("Owned glob overlap detected")

    # verify_graph=True appends formatted graph violations
    errs_graph = validate_wave_plan(plan, check_disjoint=True, verify_graph=True)
    assert len(errs_graph) == 2
    assert errs_graph[0].startswith("Owned glob overlap detected")
    assert "Wave plan graph FAILED" in errs_graph[1]
