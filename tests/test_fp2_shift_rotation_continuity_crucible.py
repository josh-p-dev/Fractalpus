"""FP-2 (#8995) behavioral tests for shift-rotation SHA-384 state continuity."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest

from fractalpus.crucibles.shift_rotation_continuity_crucible import (
    ERROR_CODE_DRIFT,
    STATE_FIELDS,
    build_default_handoff_state,
    canonicalize_handoff_state,
    compute_state_sha384,
    format_shift_rotation_continuity_report,
    run_shift_rotation_continuity_crucible,
)
from fractalpus.crucibles.upgrade_rollback_crucible import (
    run_upgrade_rollback_crucible,
)


def _reverse_dict_order(value: Any) -> Any:
    """Recursively reverse key insertion order in every nested dict."""
    if isinstance(value, dict):
        return {k: _reverse_dict_order(value[k]) for k in reversed(list(value.keys()))}
    if isinstance(value, list):
        return [_reverse_dict_order(item) for item in value]
    return value


def _is_sha384_hex(digest: str) -> bool:
    return len(digest) == 96 and all(ch in "0123456789abcdef" for ch in digest)


def test_lossless_rotation_with_shuffled_nested_dict_keys() -> None:
    pre_state = build_default_handoff_state()
    post_state = _reverse_dict_order(copy.deepcopy(pre_state))

    # Sanity check: top-level key insertion order genuinely differs.
    assert list(pre_state.keys()) != list(post_state.keys())

    receipt = run_shift_rotation_continuity_crucible(pre_state, post_state)

    assert receipt.continuity_ok is True
    assert receipt.error_code is None
    assert receipt.exit_code == 0
    assert receipt.drifts == []
    assert receipt.pre_rotation_sha384 == receipt.post_rotation_sha384
    assert _is_sha384_hex(receipt.pre_rotation_sha384)
    assert receipt.pre_rotation_sha384 == compute_state_sha384(pre_state)
    assert set(STATE_FIELDS) <= set(receipt.field_digests_pre)
    assert set(STATE_FIELDS) <= set(receipt.field_digests_post)
    for field_name in STATE_FIELDS:
        pre_digest = receipt.field_digests_pre[field_name]
        post_digest = receipt.field_digests_post[field_name]
        assert _is_sha384_hex(pre_digest)
        assert pre_digest == post_digest

    report = format_shift_rotation_continuity_report(receipt)
    assert "PASS" in report


def test_dropping_open_pr_fails_closed() -> None:
    pre_state = build_default_handoff_state()
    post_state = copy.deepcopy(pre_state)
    post_state["open_prs"].pop()

    receipt = run_shift_rotation_continuity_crucible(pre_state, post_state)

    assert receipt.continuity_ok is False
    assert receipt.error_code == ERROR_CODE_DRIFT
    assert receipt.exit_code == 1
    assert receipt.pre_rotation_sha384 != receipt.post_rotation_sha384
    assert [d.field for d in receipt.drifts] == ["open_prs"]
    assert "length changed" in receipt.drifts[0].detail


def test_swapping_open_pr_numbers_fails_closed() -> None:
    pre_state = build_default_handoff_state()
    post_state = copy.deepcopy(pre_state)
    assert len(post_state["open_prs"]) >= 2
    post_state["open_prs"][0], post_state["open_prs"][1] = (
        post_state["open_prs"][1],
        post_state["open_prs"][0],
    )

    receipt = run_shift_rotation_continuity_crucible(pre_state, post_state)

    assert receipt.continuity_ok is False
    assert receipt.error_code == ERROR_CODE_DRIFT
    assert receipt.exit_code == 1
    assert receipt.pre_rotation_sha384 != receipt.post_rotation_sha384
    assert [d.field for d in receipt.drifts] == ["open_prs"]
    assert "reordered/swapped" in receipt.drifts[0].detail


def test_dropping_active_epic_fails_closed() -> None:
    pre_state = build_default_handoff_state()
    post_state = copy.deepcopy(pre_state)
    post_state["active_epics"].pop(0)

    receipt = run_shift_rotation_continuity_crucible(pre_state, post_state)

    assert receipt.continuity_ok is False
    assert receipt.error_code == ERROR_CODE_DRIFT
    assert receipt.exit_code == 1
    assert [d.field for d in receipt.drifts] == ["active_epics"]


def test_dropping_lease_fails_closed() -> None:
    pre_state = build_default_handoff_state()
    post_state = copy.deepcopy(pre_state)
    post_state["leases"].pop(0)

    receipt = run_shift_rotation_continuity_crucible(pre_state, post_state)

    assert receipt.continuity_ok is False
    assert receipt.error_code == ERROR_CODE_DRIFT
    assert receipt.exit_code == 1
    assert [d.field for d in receipt.drifts] == ["leases"]


def test_single_char_edit_in_inbox_cursors_fails_closed() -> None:
    pre_state = build_default_handoff_state()
    post_state = copy.deepcopy(pre_state)
    token = post_state["inbox_cursors"]["board"]["cursor_token"]
    replacement = "3" if token[-1] != "3" else "4"
    post_state["inbox_cursors"]["board"]["cursor_token"] = token[:-1] + replacement

    receipt = run_shift_rotation_continuity_crucible(pre_state, post_state)

    assert receipt.continuity_ok is False
    assert receipt.error_code == ERROR_CODE_DRIFT
    assert receipt.exit_code == 1
    assert [d.field for d in receipt.drifts] == ["inbox_cursors"]
    assert "changed keys" in receipt.drifts[0].detail


def test_missing_required_field_fails_closed_and_canonicalize_raises() -> None:
    incomplete = build_default_handoff_state()
    incomplete.pop("leases")

    with pytest.raises(ValueError, match="leases"):
        canonicalize_handoff_state(incomplete)

    receipt = run_shift_rotation_continuity_crucible(build_default_handoff_state(), incomplete)
    assert receipt.continuity_ok is False
    assert receipt.error_code == ERROR_CODE_DRIFT
    assert receipt.exit_code == 1
    assert receipt.field_digests_post["leases"] == "MISSING"
    assert receipt.post_rotation_sha384 == "MISSING"
    assert [d.field for d in receipt.drifts] == ["leases"]


def test_upgrade_rollback_crucible_wires_shift_continuity_pass(tmp_path: Path) -> None:
    receipt = run_upgrade_rollback_crucible(tmp_path)

    assert receipt.all_recovered is True
    assert receipt.exit_code == 0
    assert receipt.shift_continuity_receipt is not None
    assert receipt.shift_continuity_receipt.continuity_ok is True
    assert receipt.shift_continuity_receipt.error_code is None
    as_dict = receipt.to_dict()
    assert as_dict["shift_continuity_receipt"]["continuity_ok"] is True


def test_upgrade_rollback_crucible_fails_closed_on_drifted_post_rotation_state(
    tmp_path: Path,
) -> None:
    drifted = build_default_handoff_state()
    drifted["open_prs"].pop()

    receipt = run_upgrade_rollback_crucible(
        tmp_path,
        post_rotation_state=drifted,
    )

    assert receipt.all_recovered is False
    assert receipt.exit_code == 1
    assert receipt.shift_continuity_receipt is not None
    assert receipt.shift_continuity_receipt.continuity_ok is False
    assert receipt.shift_continuity_receipt.error_code == ERROR_CODE_DRIFT
