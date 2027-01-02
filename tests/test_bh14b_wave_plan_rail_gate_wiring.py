"""BH-14B (#9537): Wiring living_spec_rail_gate into board_cells/wave_plan.py."""

from __future__ import annotations

import pytest

from fractalpus.board_cells import subissues as _subissues  # noqa: F401
from fractalpus.board_cells.living_spec_rail_gate import (
    evaluate_living_spec_rail_gate,
    format_pre_mint_gate_errors,
)
from fractalpus.board_cells.wave_plan import apply_wave_plan, validate_wave_plan
from fractalpus.rsi.immutable_rails_cells.constants import IMMUTABLE_EXACT_FILES


def _full_living_spec_body(
    *,
    owned_glob: str = "fractalpus/board_cells/wave_plan.py",
    ac_text: str = "Before: unvalidated plans mint. After: invalid plans fail closed.",
) -> str:
    return (
        "## Summary\n"
        "Wire the Living-Issue rail gate into wave_plan validation.\n\n"
        "## User Story & Why It Matters\n"
        "Prevent immutable-rail and banned-filename plans from minting.\n\n"
        "## Problem Context & Grounded Evidence\n"
        "wave_plan.py did not invoke evaluate_living_spec_rail_gate.\n\n"
        "## Architectural Design, Invariants & Rejected Alternatives\n"
        "Call evaluate_living_spec_rail_gate directly inside _check_entry.\n\n"
        "## Owned Globs\n"
        f"- `{owned_glob}`\n\n"
        "## Behavioral Acceptance Criteria & Adversarial Falsification Tests\n"
        f"{ac_text}\n\n"
        "## Living Decision & Progress Log\n"
        "- Initial design approved.\n"
    )


def test_legacy_minimal_plan_passes_default_validation_and_dry_run() -> None:
    plan = {
        "epics": [
            {
                "key": "ep-1",
                "title": "Epic 1",
                "sub_issues": [
                    {"key": "sub-1", "title": "Sub 1"},
                ],
            }
        ]
    }
    assert validate_wave_plan(plan) == []
    res = apply_wave_plan(plan, repo="owner/repo", dry_run=True)
    assert res["dry_run"] is True
    assert res["epics"][0]["key"] == "ep-1"


def test_full_living_spec_plan_passes_strict_validation_and_dry_run() -> None:
    plan = {
        "epics": [
            {
                "key": "ep-1",
                "title": "Epic 1",
                "body": _full_living_spec_body(),
                "owned_globs": ["fractalpus/board_cells/wave_plan.py"],
                "sub_issues": [
                    {
                        "key": "sub-1",
                        "title": "Sub 1",
                        "body": _full_living_spec_body(
                            owned_glob="tests/test_bh14b_wave_plan_rail_gate_wiring.py"
                        ),
                        "owned_globs": ["tests/test_bh14b_wave_plan_rail_gate_wiring.py"],
                    }
                ],
            }
        ]
    }
    assert validate_wave_plan(plan, check_living_spec_rails=True) == []
    res = apply_wave_plan(
        plan,
        repo="owner/repo",
        dry_run=True,
        check_living_spec_rails=True,
    )
    assert res["dry_run"] is True


def test_immutable_rail_violation_rejected_with_zero_gh_calls() -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: object) -> str:
        calls.append(list(cmd))
        return "[]"

    immutable_path = IMMUTABLE_EXACT_FILES[0]
    plan = {
        "standalone_issues": [
            {
                "key": "bad-rail",
                "title": "Touch immutable rail",
                "owned_globs": [immutable_path],
            }
        ]
    }
    errs = validate_wave_plan(plan)
    assert any("bad-rail" in e and immutable_path in e for e in errs)

    with pytest.raises(ValueError, match="immutable-rail violation"):
        apply_wave_plan(plan, repo="owner/repo", dry_run=False, runner=fake_runner)
    assert calls == []


def test_banned_filename_rejected_in_validate_and_apply() -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], **_kwargs: object) -> str:
        calls.append(list(cmd))
        return "[]"

    plan = {
        "standalone_issues": [
            {
                "key": "bad-init",
                "title": "Edit init",
                "owned_globs": ["fractalpus/board_cells/__init__.py"],
            }
        ]
    }
    errs = validate_wave_plan(plan)
    assert any("bad-init" in e and "__init__.py" in e for e in errs)

    with pytest.raises(ValueError, match="banned filename"):
        apply_wave_plan(plan, repo="owner/repo", dry_run=False, runner=fake_runner)
    assert calls == []


def test_missing_behavioral_delta_rejected_in_strict_and_ac_section_modes() -> None:
    no_delta_body = _full_living_spec_body(ac_text="Just make sure tests pass.")
    plan = {
        "standalone_issues": [
            {
                "key": "no-delta",
                "title": "Missing delta",
                "body": no_delta_body,
            }
        ]
    }
    default_errs = validate_wave_plan(plan)
    assert any("no-delta" in e and "Before -> After" in e for e in default_errs)

    strict_plan = {
        "standalone_issues": [
            {
                "key": "minimal-strict",
                "title": "Minimal strict",
            }
        ]
    }
    strict_errs = validate_wave_plan(strict_plan, check_living_spec_rails=True)
    assert any("minimal-strict" in e and "missing required Living-Issue section" in e for e in strict_errs)
    assert any("minimal-strict" in e and "Before -> After" in e for e in strict_errs)


def test_existing_issue_reuse_bypasses_living_spec_gate() -> None:
    plan = {
        "epics": [
            {
                "key": "ep-reuse",
                "existing_issue": 123,
                "owned_globs": [IMMUTABLE_EXACT_FILES[0]],
            }
        ]
    }
    assert validate_wave_plan(plan, check_living_spec_rails=True) == []
    res = apply_wave_plan(
        plan,
        repo="owner/repo",
        dry_run=True,
        check_living_spec_rails=True,
    )
    assert res["id_map"]["ep-reuse"] == 123


def test_format_pre_mint_gate_errors_helper() -> None:
    receipt = evaluate_living_spec_rail_gate(
        "## Owned Globs\n- `fractalpus/board_cells/__init__.py`\n",
        owned_globs=[IMMUTABLE_EXACT_FILES[0]],
    )
    errs = format_pre_mint_gate_errors("epics[0] (k)", receipt, require_full_spec=True)
    assert len(errs) == 4
