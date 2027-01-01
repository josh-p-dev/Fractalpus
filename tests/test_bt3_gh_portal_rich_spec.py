"""Tests for BT-3 (#8269): gh-portal rich living plans & anti-stub fallback."""

from __future__ import annotations

from fractalpus.board.gh_portal import (
    MegaEpicPlanV1,
    SubIssueSpec,
    _deterministic_fallback_plan,
    validate_mega_epic_plan,
)


def _rich_body(subject: str, detail: str, verification: str) -> str:
    return (
        f"## User Story\n"
        f"As a maintainer, I want {subject} so that {detail}.\n\n"
        f"## Problem Evidence\n"
        f"Observed concrete gap in {subject} affecting {detail}.\n\n"
        f"## Architectural Invariants & Rejected Alternatives\n"
        f"- Invariant: Preserve strict boundary isolation for {subject}.\n"
        f"- Rejected: Hardcoding static lookup tables instead of dynamic checks for {detail}.\n\n"
        f"## Behavioral Acceptance Criteria\n"
        f"- [ ] When {subject} executes, it enforces {detail} and returns structured diagnostics.\n\n"
        f"## Verification Contract\n"
        f"- {verification}\n"
    )


def test_plan_mega_epic_rejects_sibling_boilerplate() -> None:
    shared_body = _rich_body(
        "schema validation pipeline",
        "consistent outbound issue payloads",
        "Run pytest on tests/test_alpha.py and verify exit code 0.",
    )
    plan = MegaEpicPlanV1(
        schema_version="MegaEpicPlanV1",
        epic_title="[MEGA] Rich living plans rollout",
        epic_body=_rich_body(
            "unified epic planning",
            "reliable cross-repo execution contracts",
            "Validate epic schema via validate_mega_epic_plan.",
        ),
        sub_issues=(
            SubIssueSpec(
                title="[BT-A] First slice",
                body=shared_body,
                labels=("type:feature", "priority:P1", "level:L2", "status:ready"),
                priority="p1",
                disjoint_files=("fractalpus/alpha.py",),
                gear_tag="S2",
            ),
            SubIssueSpec(
                title="[BT-B] Second slice",
                body=shared_body,
                labels=("type:feature", "priority:P1", "level:L2", "status:ready"),
                priority="p1",
                disjoint_files=("fractalpus/beta.py",),
                gear_tag="S2",
            ),
        ),
        labels=("type:mega-epic", "level:L0", "status:ready"),
        gear_used="S2_deepseek",
    )
    errors = validate_mega_epic_plan(plan)
    assert any("SLOP-3" in err and "boilerplate" in err for err in errors), errors


def test_plan_mega_epic_rejects_hollow_proxy_ac() -> None:
    for proxy_line in ("- [ ] tests pass", "- code is clean", "- pytest passes", "works as expected"):
        body = (
            _rich_body(
                "airlock scanner",
                "zero leaked credentials",
                "Invoke check_github_egress_airlock on synthetic secret fixtures.",
            )
            + f"\n{proxy_line}\n"
        )
        plan = MegaEpicPlanV1(
            schema_version="MegaEpicPlanV1",
            epic_title="[MEGA] Airlock enforcement",
            epic_body=_rich_body(
                "outbound airlock gate",
                "fail-closed public hygiene",
                "Run airlock suite against secret and path samples.",
            ),
            sub_issues=(
                SubIssueSpec(
                    title="[BT-1] Enforce airlock",
                    body=body,
                    labels=("type:feature", "priority:P0", "level:L2", "status:ready"),
                    priority="p0",
                    disjoint_files=("fractalpus/security/airlock.py",),
                    gear_tag="S2",
                ),
            ),
            labels=("type:mega-epic", "level:L0", "status:ready"),
            gear_used="S2_deepseek",
        )
        errors = validate_mega_epic_plan(plan)
        assert any("hollow proxy acceptance criterion" in err for err in errors), (proxy_line, errors)


def test_deterministic_fallback_plan_marks_needs_enrichment() -> None:
    plan = _deterministic_fallback_plan("Add structured enrichment markers to fallback plans")
    assert plan.gear_used == "s0_deterministic"
    assert "needs:enrichment" in plan.labels
    assert "needs:enrichment" in plan.epic_body
    assert len(plan.sub_issues) >= 1
    assert "needs:enrichment" in plan.sub_issues[0].labels
    assert "needs:enrichment" in plan.sub_issues[0].body
    assert validate_mega_epic_plan(plan) == []


def test_rich_plan_passes_validation() -> None:
    plan = MegaEpicPlanV1(
        schema_version="MegaEpicPlanV1",
        epic_title="[MEGA] Living GitHub memory contracts",
        epic_body=_rich_body(
            "structured living epic specifications",
            "downstream agents can execute without guessing",
            "Run validate_mega_epic_plan and assert zero errors.",
        ),
        sub_issues=(
            SubIssueSpec(
                title="[BT-3A] Add airlock check in portal",
                body=_rich_body(
                    "egress airlock validation",
                    "credentials never cross into GitHub issues",
                    "Assert AirlockBlockedError is raised for synthetic token inputs.",
                ),
                labels=("type:feature", "priority:P0", "level:L2", "status:ready"),
                priority="p0",
                disjoint_files=("fractalpus/board/gh_portal.py",),
                gear_tag="S2",
            ),
            SubIssueSpec(
                title="[BT-3B] Wire CLI mint hints",
                body=_rich_body(
                    "CLI mint failure diagnostics",
                    "operators see --auto-enrich and --hotfix remediation flags",
                    "Invoke cmd_plan_epic on an invalid plan and assert suggested_flags in JSON.",
                ),
                labels=("type:feature", "priority:P1", "level:L2", "status:ready"),
                priority="p1",
                disjoint_files=("scripts/gh_board.py",),
                gear_tag="S2",
            ),
        ),
        labels=("type:mega-epic", "level:L0", "status:ready"),
        gear_used="S2_deepseek",
    )
    assert validate_mega_epic_plan(plan) == []
