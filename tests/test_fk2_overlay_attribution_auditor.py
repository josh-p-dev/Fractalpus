"""Behavioral tests for FK-2 overlay attribution auditor and routing_telemetry_cell wiring."""
from __future__ import annotations

import json
import pathlib

from fractalpus.bus_cells.overlay_attribution_auditor import (
    AttributionCoverageReport,
    OverlayLaunchRecord,
    audit_overlay_attribution_coverage,
)
from fractalpus.bus_cells.routing_telemetry_cell import (
    audit_routing_overlay_attribution,
)


def test_fully_matched_launches_and_outcomes_pass() -> None:
    launches = [
        OverlayLaunchRecord(
            launch_id="conv-1",
            role="builder",
            overlay_id="ov-alpha",
            conversation_id="conv-1",
            timestamp_utc="2027-01-01T00:00:00Z",
        ),
        OverlayLaunchRecord(
            launch_id="res-2",
            role="verifier",
            overlay_id="ov-beta",
            conversation_id="conv-2",
            timestamp_utc="2027-01-01T00:01:00Z",
        ),
    ]
    ledger_entries = [
        {
            "conversation_id": "conv-1",
            "receipt_id": "rdr-1",
            "input_features": {"overlay_id": "ov-alpha"},
        },
        {
            "budget_reservation_id": "res-2",
            "receipt_id": "rdr-2",
            "selected": {"overlay_id": "ov-beta"},
        },
    ]
    outcomes = [
        {"conversation_id": "conv-1", "receipt_id": "rdr-1"},
        {"receipt_id": "rdr-2"},
    ]

    report = audit_overlay_attribution_coverage(
        launches,
        ledger_entries,
        outcomes=outcomes,
    )
    assert isinstance(report, AttributionCoverageReport)
    assert report.total_launches == 2
    assert report.matched_launches == 2
    assert report.missing_launches == 0
    assert report.coverage_ratio == 1.0
    assert report.missing_launch_ids == ()
    assert report.unattributed_overlay_count == 0
    assert report.unlinked_outcome_rows == 0
    assert report.compliant is True
    payload = report.to_dict()
    assert payload["compliant"] is True
    assert payload["missing_launch_ids"] == []


def test_missing_ledger_rows_fail_closed() -> None:
    launches = [
        OverlayLaunchRecord(launch_id="launch-a", role="builder"),
        OverlayLaunchRecord(launch_id="launch-b", role="builder"),
    ]
    ledger_entries = [
        {"launch_id": "launch-a", "overlay_id": "ov-1"},
    ]

    report = audit_overlay_attribution_coverage(launches, ledger_entries)
    assert report.total_launches == 2
    assert report.matched_launches == 1
    assert report.missing_launches == 1
    assert report.coverage_ratio == 0.5
    assert report.missing_launch_ids == ("launch-b",)
    assert report.compliant is False


def test_empty_overlay_id_fails_closed() -> None:
    launches = [
        OverlayLaunchRecord(launch_id="conv-x", role="builder"),
    ]
    ledger_entries = [
        {
            "conversation_id": "conv-x",
            "receipt_id": "rdr-x",
            "overlay_id": "",
            "input_features": {"overlay_id": "   "},
            "selected": {},
        },
    ]

    report = audit_overlay_attribution_coverage(launches, ledger_entries)
    assert report.matched_launches == 0
    assert report.missing_launches == 0
    assert report.unattributed_overlay_count == 1
    assert report.coverage_ratio == 0.0
    assert report.compliant is False


def test_unlinked_outcome_rows_flagged_and_non_compliant() -> None:
    launches = [
        OverlayLaunchRecord(launch_id="conv-1", overlay_id="ov-1"),
    ]
    ledger_entries = [
        {"conversation_id": "conv-1", "receipt_id": "rdr-1", "overlay_id": "ov-1"},
    ]
    outcomes = [
        {"conversation_id": "conv-1", "receipt_id": "rdr-1"},
        {"conversation_id": "orphan-conv", "receipt_id": "orphan-rdr"},
    ]

    report = audit_overlay_attribution_coverage(
        launches,
        ledger_entries,
        outcomes=outcomes,
    )
    assert report.matched_launches == 1
    assert report.unlinked_outcome_rows == 1
    assert report.compliant is False


def test_reads_jsonl_paths_and_wires_through_routing_telemetry_cell(tmp_path: pathlib.Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    ledger_path = ops_dir / "routing_ledger.jsonl"
    outcomes_path = ops_dir / "tier_outcomes.jsonl"

    ledger_path.write_text(
        "\n".join([
            json.dumps({
                "conversation_id": "conv-10",
                "receipt_id": "rdr-10",
                "selected": {"overlay_id": "ov-wired"},
            }),
            "",
        ]),
        encoding="utf-8",
    )
    outcomes_path.write_text(
        json.dumps({"conversation_id": "conv-10", "receipt_id": "rdr-10"}) + "\n",
        encoding="utf-8",
    )

    launches = [
        OverlayLaunchRecord(
            launch_id="conv-10",
            role="auditor",
            overlay_id="ov-wired",
            conversation_id="conv-10",
        ),
    ]

    report = audit_routing_overlay_attribution(launches, ops_dir=ops_dir)
    assert report.compliant is True
    assert report.matched_launches == 1
    assert report.coverage_ratio == 1.0
    assert report.unlinked_outcome_rows == 0


def test_missing_or_malformed_jsonl_fails_closed(tmp_path: pathlib.Path) -> None:
    bad_ledger = tmp_path / "bad_ledger.jsonl"
    bad_ledger.write_text("{not valid json\n", encoding="utf-8")

    report = audit_overlay_attribution_coverage(
        [OverlayLaunchRecord(launch_id="conv-1")],
        ledger_path=bad_ledger,
    )
    assert report.compliant is False
    assert report.missing_launch_ids == ("conv-1",)

    missing_report = audit_overlay_attribution_coverage(
        [],
        ledger_path=tmp_path / "does_not_exist.jsonl",
    )
    assert missing_report.compliant is False
    assert missing_report.coverage_ratio == 1.0
