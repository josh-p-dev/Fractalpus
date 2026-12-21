"""Focused unit tests for Wave 28-A (#717) DONE.json validator & sentinel checks."""
from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

_SCRIPTS_DIR = str(pathlib.Path(__file__).resolve().parents[1] / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


def _write_json(path: pathlib.Path, payload: Any) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _write_deliverable(slot_dir: pathlib.Path, content: str = "# Deliverable\nDone.\n") -> pathlib.Path:
    slot_dir.mkdir(parents=True, exist_ok=True)
    deliv = slot_dir / "deliverable.md"
    deliv.write_text(content, encoding="utf-8")
    return deliv


def _base_done_payload(
    deliv_path: pathlib.Path,
    *,
    slot: str = "w28a-slot",
    cid: str = "cid-28a-001",
    status: str = "completed",
    completed_utc: str = "2026-12-21T10:00:00Z",
    **extra: Any,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "slot": slot,
        "status": status,
        "conversation_id": cid,
        "deliverable_path": str(deliv_path),
        "completed_utc": completed_utc,
    }
    payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# 1. Accepted terminal statuses
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["done", "DONE", "Completed", "completed"])
def test_accepted_terminal_statuses(tmp_path: pathlib.Path, status: str) -> None:
    deliv = _write_deliverable(tmp_path)
    dp = _write_json(tmp_path / "DONE.json", _base_done_payload(deliv, status=status))

    errs = org_bus.validate_json_packet(
        dp, "done", expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert errs == [], f"Expected {status!r} to be accepted, got {errs}"

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is True
    assert state == "DONE"

    ok_min, state_min = org_bus_supervisor._default_check_done_minimal(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok_min is True
    assert state_min == "DONE"


# ---------------------------------------------------------------------------
# 2. Rejected non-terminal / error statuses
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "status",
    ["in_progress", "pending", "running", "failed", "error", ""],
)
def test_rejected_non_terminal_and_error_statuses(tmp_path: pathlib.Path, status: str) -> None:
    deliv = _write_deliverable(tmp_path)
    dp = _write_json(tmp_path / "DONE.json", _base_done_payload(deliv, status=status))

    errs = org_bus.validate_json_packet(
        dp, "done", expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert any(e.startswith("invalid_done_status:") for e in errs), f"Expected invalid_done_status for {status!r}, got {errs}"

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state.startswith("INVALID_DONE(")
    assert "invalid_done_status" in state

    ok_min, state_min = org_bus_supervisor._default_check_done_minimal(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok_min is False
    assert state_min.startswith("INVALID_DONE(")


# ---------------------------------------------------------------------------
# 3. Non-strict sentinel tolerance (omitted completed_utc / deliverable_path)
# ---------------------------------------------------------------------------

def test_non_strict_tolerates_omitted_completed_utc_and_deliverable_path(tmp_path: pathlib.Path) -> None:
    _write_deliverable(tmp_path)
    dp = _write_json(
        tmp_path / "DONE.json",
        {
            "slot": "w28a-slot",
            "status": "done",
            "conversation_id": "cid-28a-001",
        },
    )

    errs = org_bus.validate_json_packet(
        dp,
        "done",
        expected_cid="cid-28a-001",
        expected_slot="w28a-slot",
        tolerate_non_strict_sentinel=True,
    )
    assert errs == [], f"Expected non-strict tolerance with sibling deliverable.md, got {errs}"

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is True
    assert state == "DONE"


# ---------------------------------------------------------------------------
# 4. Strict validation still enforces required keys
# ---------------------------------------------------------------------------

def test_strict_and_default_validate_enforce_required_keys(tmp_path: pathlib.Path) -> None:
    _write_deliverable(tmp_path)
    dp = _write_json(
        tmp_path / "DONE.json",
        {
            "slot": "w28a-slot",
            "status": "done",
            "conversation_id": "cid-28a-001",
        },
    )

    errs_default = org_bus.validate_json_packet(
        dp,
        "done",
        expected_cid="cid-28a-001",
        expected_slot="w28a-slot",
        tolerate_non_strict_sentinel=False,
    )
    assert "missing_required_key:completed_utc" in errs_default
    assert "missing_required_key:deliverable_path" in errs_default

    errs_strict = org_bus.validate_json_packet(
        dp,
        "done",
        expected_cid="cid-28a-001",
        expected_slot="w28a-slot",
        strict=True,
    )
    assert "missing_required_key:completed_utc" in errs_strict
    assert "missing_required_key:deliverable_path" in errs_strict


def test_strict_schema_version_enforces_required_keys(tmp_path: pathlib.Path) -> None:
    _write_deliverable(tmp_path)
    dp = _write_json(
        tmp_path / "DONE.json",
        {
            "schema_version": "2.0",
            "slot": "w28a-slot",
            "status": "done",
            "conversation_id": "cid-28a-001",
        },
    )

    errs = org_bus.validate_json_packet(
        dp,
        "done",
        expected_cid="cid-28a-001",
        expected_slot="w28a-slot",
    )
    assert "missing_required_key:completed_utc" in errs
    assert "missing_required_key:deliverable_path" in errs


# ---------------------------------------------------------------------------
# 5 & 6. Fail-closed checks & diagnostic surfacing
# ---------------------------------------------------------------------------

def test_malformed_json_fails_closed_with_diagnostic(tmp_path: pathlib.Path) -> None:
    dp = tmp_path / "DONE.json"
    dp.write_text("{not valid json", encoding="utf-8")

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state.startswith("INVALID_DONE(")
    assert "invalid_json" in state

    ok_min, state_min = org_bus_supervisor._default_check_done_minimal(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok_min is False
    assert state_min.startswith("INVALID_DONE(")
    assert "json" in state_min.lower()


def test_non_dict_json_root_fails_closed(tmp_path: pathlib.Path) -> None:
    dp = _write_json(tmp_path / "DONE.json", ["not", "a", "dict"])

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state.startswith("INVALID_DONE(")
    assert "root must be a JSON object" in state

    ok_min, state_min = org_bus_supervisor._default_check_done_minimal(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok_min is False
    assert state_min.startswith("INVALID_DONE(")


def test_conversation_id_mismatch_returns_stale_done(tmp_path: pathlib.Path) -> None:
    deliv = _write_deliverable(tmp_path)
    dp = _write_json(
        tmp_path / "DONE.json",
        _base_done_payload(deliv, cid="cid-old-999", status="completed"),
    )

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state == "STALE_DONE"

    ok_min, state_min = org_bus_supervisor._default_check_done_minimal(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok_min is False
    assert state_min == "STALE_DONE"


def test_slot_mismatch_fails_closed_with_diagnostic(tmp_path: pathlib.Path) -> None:
    deliv = _write_deliverable(tmp_path)
    dp = _write_json(
        tmp_path / "DONE.json",
        _base_done_payload(deliv, slot="other-slot", status="completed"),
    )

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state.startswith("INVALID_DONE(")
    assert "slot_mismatch" in state

    ok_min, state_min = org_bus_supervisor._default_check_done_minimal(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok_min is False
    assert state_min.startswith("INVALID_DONE(")
    assert "slot" in state_min.lower()


def test_missing_status_fails_closed_with_diagnostic(tmp_path: pathlib.Path) -> None:
    deliv = _write_deliverable(tmp_path)
    payload = _base_done_payload(deliv)
    del payload["status"]
    dp = _write_json(tmp_path / "DONE.json", payload)

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state.startswith("INVALID_DONE(")
    assert "missing_required_key:status" in state or "invalid_done_status" in state


def test_gh_issue_updated_violation_when_required_by_pcp_card(tmp_path: pathlib.Path) -> None:
    deliv = _write_deliverable(tmp_path)
    _write_json(
        tmp_path / "pcp_card.json",
        {
            "conversation_id": "cid-28a-001",
            "slot": "w28a-slot",
            "ticket_issue": "717",
            "no_gh_issue": False,
        },
    )
    dp = _write_json(
        tmp_path / "DONE.json",
        _base_done_payload(deliv, status="completed", gh_issue_updated=False),
    )

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid="cid-28a-001", expected_slot="w28a-slot"
    )
    assert ok is False
    assert state.startswith("INVALID_DONE(")
    assert "missing_gh_issue_sync" in state


# ---------------------------------------------------------------------------
# 7. Wave 27 regression shapes
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("slot_name", ["W27-A", "W27-B"])
def test_wave27_regression_done_shape_accepted(tmp_path: pathlib.Path, slot_name: str) -> None:
    slot_dir = tmp_path / slot_name
    _write_deliverable(slot_dir, f"# {slot_name} Deliverable\nVerified.\n")
    dp = _write_json(
        slot_dir / "DONE.json",
        {
            "slot": slot_name,
            "status": "done",
            "conversation_id": f"cid-{slot_name.lower()}",
            "epic_issue": "700",
            "ticket_issue": "717",
        },
    )

    ok, state = org_bus._check_matching_done_sentinel(
        dp, expected_cid=f"cid-{slot_name.lower()}", expected_slot=slot_name
    )
    assert ok is True
    assert state == "DONE"
