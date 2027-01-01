"""Tests for HD-2 distributed bus glob-reservation conflict & concurrent-claim fencing verifier."""
from __future__ import annotations

import re
from datetime import datetime, timezone

from fractalpus.bus_cells import glob_conflict_fencing_verifier as gcfv
from fractalpus.bus_cells import glob_reservation_cell as grc


def test_disjoint_multi_lane_acceptance() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    result = gcfv.verify_disjoint_acceptance(now=now)
    assert result["passed"] is True
    assert result["accepted_count"] == result["total_lanes"]
    assert result["rejected_count"] == 0


def test_overlap_fencing_wildcards_identical_and_sniper_files() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    result = gcfv.verify_overlap_fencing(now=now)
    assert result["passed"] is True
    by_name = {c["name"]: c for c in result["cases"]}
    for name in ("nested_wildcard", "single_segment_wildcard", "identical_globs", "sniper_files_overlap"):
        assert by_name[name]["first_accepted"] is True
        assert by_name[name]["second_accepted"] is False
        assert by_name[name]["active_count"] == 1
        assert by_name[name]["passed"] is True
    assert result["l3_parent_ticket_check"]["passed"] is True


def test_concurrent_claim_fencing_barrier_race() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    result = gcfv.verify_concurrent_claim_fencing(
        overlapping_contenders=10,
        disjoint_contenders=10,
        now=now,
    )
    assert result["passed"] is True
    assert result["overlapping"]["winners"] == 1
    assert result["overlapping"]["fenced_losers"] == 9
    assert result["overlapping"]["active_count"] == 1
    assert result["disjoint"]["winners"] == 10
    assert result["disjoint"]["active_count"] == 10


def test_lease_expiry_and_release_then_reclaim() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    result = gcfv.verify_lease_expiry_and_release_handoff(now=now)
    assert result["passed"] is True
    assert result["not_expired_yet"] is True
    assert result["expired_later"] is True
    assert result["restored_previous_entry"] is True
    assert result["released_by_token"] is True
    assert result["reclaimed_after_release"] is True


def test_deterministic_sha384_receipt_and_cell_delegation() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    r1 = grc.verify_glob_conflict_fencing(now=now)
    r2 = gcfv.verify_glob_conflict_fencing(now=now)
    assert r1["passed"] is True
    assert r2["passed"] is True
    assert r1["receipt_sha384"] == r2["receipt_sha384"]
    assert re.fullmatch(r"[0-9a-f]{96}", r1["receipt_sha384"]) is not None
