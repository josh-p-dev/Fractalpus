"""Behavioral tests for fractalpus.board_cells.roadmap_track_layer_verifier."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus import board_cells
from fractalpus.board_cells import __main__ as board_cells_main
from fractalpus.board_cells.roadmap_track_layer import build_replenishment_plan
from fractalpus.board_cells.roadmap_track_layer_verifier import (
    ALLOWED_TRACK_TRANSITIONS,
    SUPPORTED_SCHEMA_VERSIONS,
    TERMINAL_TRACK_STATUSES,
    VALID_PRIORITIES,
    VALID_SIGNAL_SOURCES,
    VALID_SIGNAL_STATUSES,
    VALID_TRACK_STATUSES,
    TrackLayerFinding,
    TrackLayerVerificationReport,
    verify_epic_references,
    verify_track_layer_plan,
    verify_track_layer_state,
    verify_track_transition,
    verify_track_transitions,
)


def _valid_item(
    *,
    fingerprint: str = "abcdef0123456789",
    signal_source: str = "mission",
    track_key: str = "mission:objective-1",
    title: str = "Deliver deterministic track verifier",
    body: str = "Behavioral verification details.",
    labels: list[str] | None = None,
    priority: str = "priority:P1",
    status: str = "ready",
    parent_epic: int | None = 100,
    bucket_a_clean: bool = True,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "fingerprint": fingerprint,
        "signal_source": signal_source,
        "track_key": track_key,
        "title": title,
        "body": body,
        "labels": ["type:feature", "status:ready"] if labels is None else labels,
        "priority": priority,
        "status": status,
        "bucket_a_clean": bucket_a_clean,
    }
    if parent_epic is not None:
        item["parent_epic"] = parent_epic
    return item


def _valid_plan(
    *,
    proposals: list[dict[str, Any]] | None = None,
    epic: dict[str, Any] | None = None,
    hygiene: dict[str, Any] | None = None,
    signals: dict[str, Any] | None = None,
) -> dict[str, Any]:
    eff_proposals = [_valid_item()] if proposals is None else proposals
    return {
        "schema_version": "1.0",
        "runway": {
            "open_total": 10,
            "ready_count": 5,
            "in_progress_count": 2,
            "epics_open": 1,
            "decisions_open": 1,
            "blocked_count": 1,
            "low_water_mark": 8,
            "deficit": 3,
            "needs_replenishment": True,
        },
        "signals": (
            {"mission": {"status": "ok", "count": 1}}
            if signals is None
            else signals
        ),
        "epic": {"number": 100, "bucket_a_clean": True} if epic is None else epic,
        "proposals": eff_proposals,
        "hygiene": (
            {"bucket_a_verified": True}
            if hygiene is None
            else hygiene
        ),
    }


def _codes(report: TrackLayerVerificationReport) -> set[str]:
    return {f.code for f in report.findings}


# ---------------------------------------------------------------------------
# Constants & state machine structure
# ---------------------------------------------------------------------------


def test_constants_and_terminal_statuses() -> None:
    assert "1.0" in SUPPORTED_SCHEMA_VERSIONS
    assert "mission" in VALID_SIGNAL_SOURCES
    assert "ok" in VALID_SIGNAL_STATUSES
    assert "priority:P0" in VALID_PRIORITIES
    assert TERMINAL_TRACK_STATUSES.issubset(VALID_TRACK_STATUSES)
    for terminal in TERMINAL_TRACK_STATUSES:
        assert ALLOWED_TRACK_TRANSITIONS[terminal] == frozenset()


def test_all_allowed_transitions_pass() -> None:
    for src, targets in ALLOWED_TRACK_TRANSITIONS.items():
        for dst in targets:
            finding = verify_track_transition(src, dst, item_id=f"{src}->{dst}")
            assert finding is None, f"Unexpected finding for {src} -> {dst}: {finding}"


def test_status_aliases_normalize_properly() -> None:
    alias_pairs = [
        ("status:ready", "status:in-progress"),
        ("in-progress", "status:in-review"),
        ("in-review", "status:blocked-compute"),
        ("blocked-gpu", "status:ready"),
        ("closed", "reopened_for_trial"),
        ("reopened_for_trial", "in-progress"),
    ]
    for src, dst in alias_pairs:
        assert verify_track_transition(src, dst) is None, f"Failed alias pair {src} -> {dst}"


def test_invalid_transitions_exact_codes() -> None:
    f_bad_from = verify_track_transition("nonexistent_state", "ready", item_id="t1")
    assert f_bad_from is not None and f_bad_from.code == "invalid_from_status"

    f_bad_to = verify_track_transition("ready", "nonexistent_state", item_id="t2")
    assert f_bad_to is not None and f_bad_to.code == "invalid_to_status"

    f_self = verify_track_transition("ready", "ready", item_id="t3")
    assert f_self is not None and f_self.code == "self_transition"

    f_term = verify_track_transition("retired", "ready", item_id="t4")
    assert f_term is not None and f_term.code == "terminal_status_exit"

    f_disallowed = verify_track_transition("candidate", "closed", item_id="t5")
    assert f_disallowed is not None and f_disallowed.code == "disallowed_transition"


def test_allow_self_transition_permits_self_transition() -> None:
    assert verify_track_transition("ready", "ready", allow_self_transition=True) is None
    report = verify_track_transitions(
        [{"from_status": "in_progress", "to_status": "in_progress", "item_id": "x1"}],
        allow_self_transition=True,
    )
    assert report.ok
    assert report.error_count == 0


# ---------------------------------------------------------------------------
# Empty inputs & transition list validation
# ---------------------------------------------------------------------------


def test_empty_state_and_empty_transitions_pass() -> None:
    assert verify_track_layer_state([]).ok
    assert verify_track_transitions([]).ok
    assert verify_epic_references([]).ok


def test_malformed_and_missing_transition_fields() -> None:
    report = verify_track_transitions(
        [
            "not-a-mapping",  # type: ignore[list-item]
            {"from_status": "ready"},
            {"to_status": "in_progress"},
        ]
    )
    assert not report.ok
    codes = _codes(report)
    assert "malformed_transition" in codes
    assert "missing_transition_field" in codes


# ---------------------------------------------------------------------------
# Epic references
# ---------------------------------------------------------------------------


def test_epic_references_dangling_invalid_missing_and_inactive() -> None:
    items: list[dict[str, Any]] = [
        {"title": "missing", "labels": ["type:feature"]},
        {"title": "neg", "parent_epic": -5},
        {"title": "zero", "parent_epic": 0},
        {"title": "bool_val", "parent_epic": True},
        {"title": "non_num", "parent_epic": "epic-abc"},
        {"title": "dangling", "parent_epic": 999},
        {"title": "inactive", "parent_epic": 200},
        {"title": "valid", "parent_epic": 100},
    ]
    report = verify_epic_references(
        items,
        known_epics={100, 200},
        require_epic_ref=True,
        epic_states={100: "open", 200: "closed"},
    )
    assert not report.ok
    codes = _codes(report)
    assert "missing_epic_ref" in codes
    assert "invalid_epic_ref" in codes
    assert "dangling_epic_ref" in codes
    assert "inactive_epic_ref" in codes


# ---------------------------------------------------------------------------
# State validation: duplicates & missing/invalid fields
# ---------------------------------------------------------------------------


def test_state_duplicates_and_invalid_fields_caught() -> None:
    base = _valid_item(fingerprint="0123456789abcdef", track_key="k1", title="Fix Bug One")
    dup = _valid_item(fingerprint="0123456789abcdef", track_key="k1", title="  fix   bug one ")
    bad_fields = {
        "fingerprint": "not-hex!",
        "signal_source": "unknown_src",
        "track_key": "",
        "title": "",
        "body": "",
        "labels": [],
        "priority": "priority:P9",
        "status": "mystery_status",
        "bucket_a_clean": False,
    }
    report = verify_track_layer_state([base, dup, bad_fields], known_epics={100})
    assert not report.ok
    codes = _codes(report)
    assert "duplicate_fingerprint" in codes
    assert "duplicate_track_key" in codes
    assert "duplicate_title" in codes
    assert "invalid_signal_source" in codes
    assert "invalid_priority" in codes
    assert "invalid_status" in codes
    assert "hygiene_violation" in codes


# ---------------------------------------------------------------------------
# Plan invariants
# ---------------------------------------------------------------------------


def test_plan_invariants_catch_malformed_schema_and_runway_errors() -> None:
    assert "malformed_plan" in _codes(verify_track_layer_plan("bad"))  # type: ignore[arg-type]

    bad_schema = _valid_plan()
    bad_schema["schema_version"] = "99.0"
    assert "unsupported_schema_version" in _codes(verify_track_layer_plan(bad_schema))

    no_runway = _valid_plan()
    del no_runway["runway"]
    assert "missing_runway" in _codes(verify_track_layer_plan(no_runway))

    bad_deficit = _valid_plan()
    bad_deficit["runway"]["deficit"] = 99
    assert "runway_deficit_mismatch" in _codes(verify_track_layer_plan(bad_deficit))

    bad_needs = _valid_plan()
    bad_needs["runway"]["needs_replenishment"] = False
    assert "runway_needs_replenishment_mismatch" in _codes(verify_track_layer_plan(bad_needs))

    bad_total = _valid_plan()
    bad_total["runway"]["open_total"] = 99
    assert "runway_count_inconsistent" in _codes(verify_track_layer_plan(bad_total))

    bad_metric = _valid_plan()
    bad_metric["runway"]["ready_count"] = True
    assert "invalid_runway_metric" in _codes(verify_track_layer_plan(bad_metric))


def test_plan_invariants_catch_signals_epic_hygiene_and_proposal_overflow() -> None:
    bad_signals = _valid_plan(
        signals={
            "bad_entry": "not-a-dict",
            "bad_status": {"status": "exploded", "count": 0},
            "bad_count": {"status": "ok", "count": -1},
        }
    )
    sig_codes = _codes(verify_track_layer_plan(bad_signals))
    assert "invalid_signal_entry" in sig_codes
    assert "invalid_signal_status" in sig_codes
    assert "invalid_signal_count" in sig_codes

    bad_epic = _valid_plan(epic={"number": 999, "bucket_a_clean": False})
    epic_codes = _codes(verify_track_layer_plan(bad_epic, known_epics={100}))
    assert "dangling_epic_ref" in epic_codes
    assert "hygiene_violation" in epic_codes

    invalid_epic = _valid_plan(epic={"number": -2, "bucket_a_clean": True})
    assert "invalid_epic_ref" in _codes(verify_track_layer_plan(invalid_epic))

    bad_hygiene = _valid_plan(hygiene={"bucket_a_verified": False})
    assert "hygiene_violation" in _codes(verify_track_layer_plan(bad_hygiene))

    overflow_plan = _valid_plan(
        proposals=[
            _valid_item(fingerprint="1111111111111111", track_key="k1", title="One"),
            _valid_item(fingerprint="2222222222222222", track_key="k2", title="Two"),
            _valid_item(fingerprint="3333333333333333", track_key="k3", title="Three"),
            _valid_item(fingerprint="4444444444444444", track_key="k4", title="Four"),
        ]
    )
    assert "proposal_exceeds_deficit" in _codes(verify_track_layer_plan(overflow_plan))


# ---------------------------------------------------------------------------
# Integration with real build_replenishment_plan
# ---------------------------------------------------------------------------


def test_real_build_replenishment_plan_passes_verifier(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    mission = {
        "mission_id": "test-mission-1",
        "status": "active",
        "scope_repo": "example/repo",
        "superseded_by": None,
        "objectives": [
            "Ship deterministic roadmap track-layer verification with behavioral tests."
        ],
    }
    (ops_dir / "MISSION.json").write_text(json.dumps(mission), encoding="utf-8")

    plan = build_replenishment_plan(
        repo="example/repo",
        repo_root=tmp_path,
        ops_dir=ops_dir,
        low_water_mark=5,
        signals=["mission"],
        open_issues=[],
        closed_issues=[],
    )
    report = verify_track_layer_plan(copy.deepcopy(plan))
    assert report.ok, f"Expected real plan to pass, got findings: {report.findings}"
    assert report.error_count == 0


# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


def test_report_and_finding_to_dict_are_json_serializable() -> None:
    finding = TrackLayerFinding(
        code="disallowed_transition",
        severity="error",
        subject="item-1",
        message="Cannot transition candidate -> closed",
        details={"from": "candidate", "to": "closed"},
    )
    f_dict = finding.to_dict()
    assert json.loads(json.dumps(f_dict)) == f_dict

    report = verify_track_transitions(
        [{"from_status": "candidate", "to_status": "closed", "item_id": "item-1"}]
    )
    r_dict = report.to_dict()
    roundtrip = json.loads(json.dumps(r_dict))
    assert roundtrip["ok"] is False
    assert roundtrip["error_count"] == 1
    assert isinstance(roundtrip["findings"], list)
    assert isinstance(roundtrip["summary"], dict)
    assert isinstance(roundtrip["timestamp_utc"], str)


# ---------------------------------------------------------------------------
# Live package & CLI entrypoint wiring
# ---------------------------------------------------------------------------


def test_board_cells_live_entrypoint_resolves_and_verifies_plan(tmp_path: Path) -> None:
    """Verify fractalpus.board_cells dynamically discovers and invokes the verifier."""
    assert "roadmap_track_layer_verifier" in board_cells.discover_cell_names()
    cell_mod = board_cells.load_cell("roadmap_track_layer_verifier")
    assert cell_mod.verify_track_transition is board_cells.verify_track_transition

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "MISSION.json").write_text(
        json.dumps(
            {
                "mission_id": "entrypoint-test-1",
                "status": "active",
                "scope_repo": "example/repo",
                "superseded_by": None,
                "objectives": ["Verify live board_cells entrypoint resolves verifier."],
            }
        ),
        encoding="utf-8",
    )

    plan = board_cells.build_replenishment_plan(
        repo="example/repo",
        repo_root=tmp_path,
        ops_dir=ops_dir,
        low_water_mark=4,
        signals=["mission"],
        open_issues=[],
        closed_issues=[],
    )
    ok_report = board_cells.verify_track_layer_plan(copy.deepcopy(plan))
    assert ok_report.ok
    assert ok_report.error_count == 0

    tampered = copy.deepcopy(plan)
    tampered["runway"]["deficit"] = tampered["runway"]["deficit"] + 7
    bad_report = board_cells.verify_track_layer_plan(tampered)
    assert not bad_report.ok
    assert "runway_deficit_mismatch" in _codes(bad_report)


def test_board_cells_cli_entrypoint_help(capsys: pytest.CaptureFixture[str]) -> None:
    """Verify fractalpus.board_cells.__main__.main executes cleanly for --help."""
    try:
        rc = board_cells_main.main(["--help"])
    except SystemExit as exc:
        rc = exc.code if isinstance(exc.code, int) else 0
    captured = capsys.readouterr()
    assert rc == 0
    assert "usage:" in captured.out.lower()
