"""Tests for HB-2 (#9238) Living-Issue Spec Quality & Immutable-Rail Pre-Mint Gate."""

from __future__ import annotations

from fractalpus.board_cells.living_spec_rail_gate import (
    PreMintGateReceipt,
    evaluate_living_spec_rail_gate,
)
from fractalpus.board_cells.spec_quality_guard import (
    PreMintGateReceipt as GuardPreMintGateReceipt,
)
from fractalpus.board_cells.spec_quality_guard import (
    evaluate_living_spec_rail_gate as guard_evaluate_living_spec_rail_gate,
)

_VALID_SPEC = """## Summary
Add a deterministic pre-mint gate for 7-section Living-Issue specs.

## User Story & Why It Matters
As a coordinator, I want ungrounded or rail-violating tickets blocked before dispatch.

## Problem Context & Grounded Evidence
Existing spec quality checks live in `fractalpus/board_cells/spec_quality_guard.py`.

## Architectural Design, Invariants & Rejected Alternatives
Keep the gate pure Python 3.10+ stdlib and fail closed on any missing section or immutable rail.

## Owned Globs
- `fractalpus/board_cells/living_spec_rail_gate.py`
- `tests/test_hb2_living_spec_rail_gate.py`

## Behavioral Acceptance Criteria & Adversarial Falsification Tests
- Before: specs missing sections or claiming immutable rails could pass -> After: gate returns `approved=False` with exact `violation_codes`.

## Living Decision & Progress Log
- Initial design approved for HB-2 (#9238).
"""


def test_complete_7_section_spec_passes() -> None:
    receipt = evaluate_living_spec_rail_gate(_VALID_SPEC)
    assert isinstance(receipt, PreMintGateReceipt)
    assert receipt.approved is True
    assert receipt.missing_sections == ()
    assert receipt.rail_violations == ()
    assert receipt.banned_filenames == ()
    assert receipt.violation_codes == ()
    assert receipt.has_behavioral_delta is True
    assert "fractalpus/board_cells/living_spec_rail_gate.py" in receipt.checked_globs
    payload = receipt.to_dict()
    assert payload["approved"] is True
    assert payload["evaluated_at"]


def test_missing_behavioral_ac_section_fails_closed() -> None:
    body = _VALID_SPEC.replace(
        "## Behavioral Acceptance Criteria & Adversarial Falsification Tests",
        "## Notes",
    )
    receipt = evaluate_living_spec_rail_gate(body)
    assert receipt.approved is False
    assert (
        "## Behavioral Acceptance Criteria & Adversarial Falsification Tests"
        in receipt.missing_sections
    )
    assert "MISSING_REQUIRED_SECTION" in receipt.violation_codes
    assert receipt.has_behavioral_delta is False
    assert "MISSING_BEHAVIORAL_DELTA" in receipt.violation_codes


def test_immutable_rail_exact_prefix_and_glob_fail_closed() -> None:
    exact_target = "hooks/guard_universal_safety.py"
    prefix_target = ".github/workflows/custom_gate.yml"
    glob_target = "config/app_secret.json"
    targets = (exact_target, prefix_target, glob_target)
    body = _VALID_SPEC.replace(
        "- `fractalpus/board_cells/living_spec_rail_gate.py`",
        "\n".join(f"- `{target}`" for target in targets),
    )
    receipt = evaluate_living_spec_rail_gate(body)
    assert receipt.approved is False
    assert receipt.violation_codes == ("IMMUTABLE_RAIL_VIOLATION",)
    parsed = {
        entry.split(" (", 1)[0]: entry.split(" (", 1)[1].rstrip(")")
        for entry in receipt.rail_violations
    }
    assert set(targets).issubset(parsed)
    assert parsed[exact_target].startswith("exact:")
    assert parsed[prefix_target].startswith("prefix:")
    assert parsed[glob_target].startswith("glob:")


def test_explicit_owned_globs_param_is_checked_for_immutable_rails() -> None:
    receipt = evaluate_living_spec_rail_gate(
        _VALID_SPEC,
        owned_globs=["AGENTS.md"],
    )
    assert receipt.approved is False
    assert "IMMUTABLE_RAIL_VIOLATION" in receipt.violation_codes
    assert any("AGENTS.md" in v for v in receipt.rail_violations)


def test_missing_before_after_delta_fails_closed() -> None:
    body = _VALID_SPEC.replace(
        "- Before: specs missing sections or claiming immutable rails could pass -> After: gate returns `approved=False` with exact `violation_codes`.",
        "- Ensure the module is well structured and clean.",
    )
    receipt = evaluate_living_spec_rail_gate(body)
    assert receipt.approved is False
    assert receipt.has_behavioral_delta is False
    assert "MISSING_BEHAVIORAL_DELTA" in receipt.violation_codes


def test_banned_filename_detection() -> None:
    body = _VALID_SPEC.replace(
        "- `fractalpus/board_cells/living_spec_rail_gate.py`",
        "- `fractalpus/board_cells/__init__.py`",
    )
    receipt = evaluate_living_spec_rail_gate(body)
    assert receipt.approved is False
    assert "fractalpus/board_cells/__init__.py" in receipt.banned_filenames
    assert "BANNED_FILENAME" in receipt.violation_codes


def test_spec_quality_guard_reexports_gate() -> None:
    assert GuardPreMintGateReceipt is PreMintGateReceipt
    assert guard_evaluate_living_spec_rail_gate is evaluate_living_spec_rail_gate
    receipt = guard_evaluate_living_spec_rail_gate(_VALID_SPEC)
    assert receipt.approved is True
