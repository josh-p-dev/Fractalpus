"""Behavioral tests for P49 gh-portal glob-overlap verification and Epic-to-code drift enforcement."""

from __future__ import annotations

import json
import pathlib
from typing import Any

from fractalpus.board.gh_portal import (
    enforce_plan_precreation_gates,
    plan_mega_epic,
    validate_mega_epic_plan,
)
from fractalpus.board_cells.drift_analysis import (
    analyze_epic_code_drift,
    list_ref_files,
)
from fractalpus.board_cells.glob_overlap import (
    extract_globs_from_issue_body,
    find_open_epic_glob_overlaps,
    find_sub_issue_glob_overlaps,
    verify_plan_glob_disjointness,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _sample_valid_plan(
    sub_issues: list[dict[str, Any]],
    *,
    epic_title: str = "[MEGA] P49 Gh-Portal Enforcer Wave",
) -> dict[str, Any]:
    return {
        "epic_title": epic_title,
        "epic_body": (
            "## Strategic Objective\n"
            "Enforce glob disjointness and live Epic-to-code drift checks before issue creation.\n\n"
            "## Acceptance Criteria\n"
            "- Disjoint file ownership across sibling sub-issues and open Epics.\n"
        ),
        "labels": ["type:mega-epic", "level:L0", "status:ready"],
        "sub_issues": sub_issues,
    }


# ---------------------------------------------------------------------------
# 1. Sibling sub-issue glob-overlap rejection
# ---------------------------------------------------------------------------


def test_sibling_sub_issue_exact_path_overlap_rejected() -> None:
    sub_issues = [
        {
            "title": "Sub-issue A",
            "disjoint_files": ["fractalpus/board/gh_portal.py"],
        },
        {
            "title": "Sub-issue B",
            "disjoint_files": ["fractalpus/board/gh_portal.py"],
        },
    ]
    overlaps = find_sub_issue_glob_overlaps(sub_issues)
    assert overlaps
    collision = overlaps[0]
    assert collision["kind"] == "sibling_overlap"
    assert collision["sub_issue_a_index"] == 0
    assert collision["sub_issue_b_index"] == 1
    assert collision["glob_a"] == "fractalpus/board/gh_portal.py"
    assert collision["glob_b"] == "fractalpus/board/gh_portal.py"

    result = verify_plan_glob_disjointness(sub_issues)
    assert result["ok"] is False
    assert result["disjoint"] is False
    assert result["sibling_overlaps"]
    assert result["errors"]


def test_sibling_sub_issue_wildcard_overlap_rejected() -> None:
    sub_issues = [
        {
            "title": "Board wildcard owner",
            "disjoint_files": ["fractalpus/board/*.py"],
        },
        {
            "title": "Portal exact owner",
            "disjoint_files": ["fractalpus/board/gh_portal.py"],
        },
    ]
    result = verify_plan_glob_disjointness(sub_issues)
    assert result["ok"] is False
    assert result["disjoint"] is False
    assert result["sibling_overlaps"]
    ov = result["sibling_overlaps"][0]
    assert ov["sub_issue_a_title"] == "Board wildcard owner"
    assert ov["sub_issue_b_title"] == "Portal exact owner"
    assert ov["glob_a"] == "fractalpus/board/*.py"
    assert ov["glob_b"] == "fractalpus/board/gh_portal.py"
    assert any("fractalpus/board/*.py" in err and "fractalpus/board/gh_portal.py" in err for err in result["errors"])


# ---------------------------------------------------------------------------
# 2. Open Epic glob-overlap rejection (explicit owned_globs + body extraction)
# ---------------------------------------------------------------------------


def test_open_epic_explicit_owned_globs_overlap_rejected() -> None:
    sub_issues = [
        {
            "title": "Update drift analysis",
            "disjoint_files": ["fractalpus/board_cells/drift_analysis.py"],
        },
    ]
    open_epics = [
        {
            "number": 412,
            "title": "Open Board Cells Refactor",
            "owned_globs": ["fractalpus/board_cells/*.py"],
        },
    ]
    overlaps = find_open_epic_glob_overlaps(sub_issues, open_epics)
    assert overlaps
    ov = overlaps[0]
    assert ov["kind"] == "open_epic_overlap"
    assert ov["sub_issue_index"] == 0
    assert ov["open_epic_number"] == 412
    assert ov["glob_a"] == "fractalpus/board_cells/drift_analysis.py"
    assert ov["glob_b"] == "fractalpus/board_cells/*.py"

    result = verify_plan_glob_disjointness(sub_issues, open_epics=open_epics)
    assert result["ok"] is False
    assert result["open_epic_overlaps"]
    assert any("#412" in err for err in result["errors"])


def test_open_epic_body_extracted_globs_overlap_rejected() -> None:
    epic_body = (
        "## Objective\n"
        "Stabilize board portal.\n\n"
        "## Owned Globs\n"
        "- `fractalpus/board/*.py`\n"
        "- `tests/test_gh_portal.py`\n"
    )
    extracted = extract_globs_from_issue_body(epic_body)
    assert "fractalpus/board/*.py" in extracted
    assert "tests/test_gh_portal.py" in extracted

    sub_issues = [
        {
            "title": "Portal gate wiring",
            "disjoint_files": ["fractalpus/board/gh_portal.py"],
        },
    ]
    open_epics = [
        {
            "number": 509,
            "title": "Portal Stabilization Epic",
            "body": epic_body,
        },
    ]
    result = verify_plan_glob_disjointness(sub_issues, open_epics=open_epics)
    assert result["ok"] is False
    assert result["open_epic_overlaps"]
    ov = result["open_epic_overlaps"][0]
    assert ov["open_epic_number"] == 509
    assert ov["glob_a"] == "fractalpus/board/gh_portal.py"
    assert ov["glob_b"] == "fractalpus/board/*.py"


# ---------------------------------------------------------------------------
# 3. Disjoint wave acceptance
# ---------------------------------------------------------------------------


def test_disjoint_wave_with_open_epics_accepted() -> None:
    sub_issues = [
        {
            "title": "Glob overlap helper",
            "disjoint_files": ["fractalpus/board_cells/glob_overlap.py"],
        },
        {
            "title": "Drift analysis helper",
            "disjoint_files": ["fractalpus/board_cells/drift_analysis.py"],
        },
    ]
    open_epics = [
        {
            "number": 301,
            "title": "Intel Router Epic",
            "owned_globs": ["fractalpus/intel/*.py"],
        },
        {
            "number": 302,
            "title": "Docs Epic",
            "body": "## Disjoint Files\n- `docs/architecture.md`\n",
        },
    ]
    result = verify_plan_glob_disjointness(sub_issues, open_epics=open_epics)
    assert result["ok"] is True
    assert result["disjoint"] is True
    assert not result["sibling_overlaps"]
    assert not result["open_epic_overlaps"]
    assert not result["overlaps"]
    assert not result["errors"]


# ---------------------------------------------------------------------------
# 4. Read-only sub-issue / epic exclusion from overlap collisions
# ---------------------------------------------------------------------------


def test_read_only_sub_issue_and_open_epic_excluded_from_collisions() -> None:
    sub_issues = [
        {
            "title": "Writer lane",
            "disjoint_files": ["fractalpus/board/gh_portal.py"],
        },
        {
            "title": "Read-only auditor (bool flag)",
            "read_only": True,
            "disjoint_files": ["fractalpus/board/gh_portal.py"],
        },
        {
            "title": "Read-only auditor (mode field)",
            "mode": "read_only",
            "disjoint_files": ["fractalpus/board/*.py"],
        },
    ]
    open_epics = [
        {
            "number": 601,
            "title": "Read-only audit epic",
            "read_only": True,
            "owned_globs": ["fractalpus/board/*.py"],
        },
        {
            "number": 602,
            "title": "Mode read-only epic",
            "mode": "read_only",
            "body": "## Owned Globs\n- `fractalpus/board/gh_portal.py`\n",
        },
    ]
    result = verify_plan_glob_disjointness(sub_issues, open_epics=open_epics)
    assert result["ok"] is True
    assert result["disjoint"] is True
    assert not result["overlaps"]
    assert not result["errors"]


# ---------------------------------------------------------------------------
# 5. Live Epic-to-code drift detection (real HEAD + explicit existing_files)
# ---------------------------------------------------------------------------


def test_list_ref_files_against_real_head() -> None:
    files, err = list_ref_files(REPO_ROOT, ref="HEAD")
    assert err is None
    assert "fractalpus/board/gh_portal.py" in files
    assert "fractalpus/board_cells/glob_overlap.py" in files
    assert "fractalpus/board_cells/drift_analysis.py" in files


def test_analyze_epic_code_drift_real_head_clean_and_drifted() -> None:
    clean_subs = [
        {
            "title": "Existing files lane",
            "disjoint_files": [
                "fractalpus/board/gh_portal.py",
                "fractalpus/board_cells/*.py",
            ],
        },
    ]
    clean_report = analyze_epic_code_drift(clean_subs, repo_root=REPO_ROOT, ref="HEAD")
    assert clean_report["ok"] is True
    assert clean_report["has_drift"] is False
    assert clean_report["ref_error"] is None
    assert not clean_report["findings"]

    drifted_subs = [
        {
            "title": "Drifted literal and glob",
            "disjoint_files": [
                "fractalpus/board/definitely_nonexistent_p49_file.py",
                "fractalpus/nonexistent_dir_p49/*.py",
            ],
        },
    ]
    drifted_report = analyze_epic_code_drift(drifted_subs, repo_root=REPO_ROOT, ref="HEAD")
    assert drifted_report["ok"] is False
    assert drifted_report["has_drift"] is True
    kinds = {f["kind"] for f in drifted_report["findings"]}
    assert "missing_target_file" in kinds
    assert "stale_glob_pattern" in kinds


def test_analyze_epic_code_drift_explicit_files_and_new_file_exclusions() -> None:
    existing = frozenset(
        {
            "fractalpus/board/gh_portal.py",
            "fractalpus/board_cells/glob_overlap.py",
        }
    )

    # Missing literal target file -> missing_target_file
    missing_report = analyze_epic_code_drift(
        [
            {
                "title": "Missing literal",
                "disjoint_files": ["fractalpus/board/missing_module.py"],
            }
        ],
        existing_files=existing,
        ref="origin/main",
    )
    assert missing_report["ok"] is False
    assert missing_report["has_drift"] is True
    assert missing_report["findings"][0]["kind"] == "missing_target_file"
    assert missing_report["findings"][0]["path"] == "fractalpus/board/missing_module.py"

    # Stale wildcard glob -> stale_glob_pattern
    stale_glob_report = analyze_epic_code_drift(
        [
            {
                "title": "Stale wildcard",
                "disjoint_files": ["fractalpus/no_such_pkg/*.py"],
            }
        ],
        existing_files=existing,
        ref="origin/main",
    )
    assert stale_glob_report["ok"] is False
    assert stale_glob_report["has_drift"] is True
    assert stale_glob_report["findings"][0]["kind"] == "stale_glob_pattern"
    assert stale_glob_report["findings"][0]["path"] == "fractalpus/no_such_pkg/*.py"

    # new_files, create_files, and allow_new_files are excluded from missing-file drift
    excluded_report = analyze_epic_code_drift(
        [
            {
                "title": "Creates new files via new_files and create_files",
                "disjoint_files": [
                    "fractalpus/board/gh_portal.py",
                    "fractalpus/board/brand_new_a.py",
                    "fractalpus/board/brand_new_b.py",
                ],
                "new_files": ["fractalpus/board/brand_new_a.py"],
                "create_files": ["fractalpus/board/brand_new_b.py"],
            },
            {
                "title": "Allows new files wholesale",
                "allow_new_files": True,
                "disjoint_files": ["fractalpus/board/brand_new_c.py"],
            },
        ],
        existing_files=existing,
        ref="origin/main",
    )
    assert excluded_report["ok"] is True
    assert excluded_report["has_drift"] is False
    assert not excluded_report["findings"]


# ---------------------------------------------------------------------------
# 6. Live gh_portal entrypoint dispatch
# ---------------------------------------------------------------------------


def test_validate_mega_epic_plan_rejects_sibling_wildcard_open_epic_and_drift() -> None:
    # Sibling wildcard overlap
    wildcard_plan = _sample_valid_plan(
        [
            {
                "title": "Board wildcard lane",
                "body": "Edit board files.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/*.py"],
            },
            {
                "title": "Portal exact lane",
                "body": "Edit gh_portal.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
            },
        ]
    )
    wildcard_errors = validate_mega_epic_plan(wildcard_plan)
    assert any("glob overlap" in err.lower() for err in wildcard_errors)

    # Open-epic overlap
    open_epic_plan = _sample_valid_plan(
        [
            {
                "title": "Portal lane",
                "body": "Edit gh_portal.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
            },
        ]
    )
    open_epics = [
        {
            "number": 701,
            "title": "Active Board Epic",
            "body": "## Owned Globs\n- `fractalpus/board/*.py`\n",
        }
    ]
    open_epic_errors = validate_mega_epic_plan(open_epic_plan, open_epics=open_epics)
    assert any("open epic #701" in err.lower() for err in open_epic_errors)

    # Drifted files
    drifted_plan = _sample_valid_plan(
        [
            {
                "title": "Missing target lane",
                "body": "Edit missing file.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/does_not_exist_p49.py"],
            },
        ]
    )
    drift_errors = validate_mega_epic_plan(
        drifted_plan,
        existing_files=frozenset({"fractalpus/board/gh_portal.py"}),
        enforce_drift=True,
    )
    assert any("missing_target_file" in err for err in drift_errors)


def test_enforce_plan_precreation_gates_returns_structured_payload() -> None:
    clean_plan = _sample_valid_plan(
        [
            {
                "title": "Portal lane",
                "body": "Update portal gates.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
            },
        ]
    )
    clean_gate = enforce_plan_precreation_gates(
        clean_plan,
        open_epics=[{"number": 801, "title": "Other Epic", "owned_globs": ["fractalpus/intel/*.py"]}],
        repo_root=REPO_ROOT,
        ref="HEAD",
    )
    assert clean_gate["ok"] is True
    assert not clean_gate["schema_errors"]
    assert clean_gate["glob_overlap"]["ok"] is True
    assert clean_gate["drift_report"]["ok"] is True
    assert not clean_gate["errors"]

    bad_plan = _sample_valid_plan(
        [
            {
                "title": "Conflicting & drifted lane",
                "body": "Touches conflicting and missing paths.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": [
                    "fractalpus/board/gh_portal.py",
                    "fractalpus/board/ghost_file_p49.py",
                ],
            },
        ]
    )
    bad_gate = enforce_plan_precreation_gates(
        bad_plan,
        open_epics=[{"number": 802, "title": "Portal Owner", "owned_globs": ["fractalpus/board/*.py"]}],
        existing_files=frozenset({"fractalpus/board/gh_portal.py"}),
    )
    assert bad_gate["ok"] is False
    assert isinstance(bad_gate["schema_errors"], list)
    assert bad_gate["glob_overlap"]["ok"] is False
    assert bad_gate["drift_report"]["ok"] is False
    assert bad_gate["drift_report"]["has_drift"] is True
    assert bad_gate["errors"]


def test_plan_mega_epic_rejects_overlapping_or_drifted_llm_plan_and_accepts_clean() -> None:
    overlapping_llm_payload = _sample_valid_plan(
        [
            {
                "title": "Overlapping portal task",
                "body": "Modifies gh_portal.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
                "gear_tag": "S2",
            }
        ]
    )
    overlap_fallback = plan_mega_epic(
        "Harden gh-portal precreation gates",
        open_epics=[
            {
                "number": 901,
                "title": "Existing Portal Epic",
                "owned_globs": ["fractalpus/board/*.py"],
            }
        ],
        existing_files=frozenset({"fractalpus/board/gh_portal.py"}),
        enforce_drift=True,
        llm_fn=lambda _sys, _usr: json.dumps(overlapping_llm_payload),
    )
    assert overlap_fallback.gear_used == "S0_fallback"

    drifted_llm_payload = _sample_valid_plan(
        [
            {
                "title": "Drifted file task",
                "body": "Modifies non-existent file.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/nonexistent_target_p49.py"],
                "gear_tag": "S2",
            }
        ]
    )
    drift_fallback = plan_mega_epic(
        "Harden gh-portal precreation gates",
        open_epics=[],
        existing_files=frozenset({"fractalpus/board/gh_portal.py"}),
        enforce_drift=True,
        llm_fn=lambda _sys, _usr: json.dumps(drifted_llm_payload),
    )
    assert drift_fallback.gear_used == "S0_fallback"

    valid_llm_payload = _sample_valid_plan(
        [
            {
                "title": "Disjoint clean portal task",
                "body": "Modifies gh_portal cleanly.",
                "labels": ["type:feature", "level:L2", "status:ready"],
                "priority": "p1",
                "disjoint_files": ["fractalpus/board/gh_portal.py"],
                "gear_tag": "S2",
            }
        ]
    )
    accepted_plan = plan_mega_epic(
        "Harden gh-portal precreation gates",
        open_epics=[
            {
                "number": 902,
                "title": "Unrelated Intel Epic",
                "owned_globs": ["fractalpus/intel/*.py"],
            }
        ],
        repo_root=REPO_ROOT,
        ref="HEAD",
        enforce_drift=True,
        llm_fn=lambda _sys, _usr: json.dumps(valid_llm_payload),
    )
    assert accepted_plan.gear_used == "S2_deepseek"
    assert accepted_plan.epic_title == valid_llm_payload["epic_title"]
    assert accepted_plan.sub_issues[0].disjoint_files == ("fractalpus/board/gh_portal.py",)
