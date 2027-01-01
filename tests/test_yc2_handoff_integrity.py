"""Behavioral tests for shift-handoff capsule integrity verification (YC-2, #7551)."""

from __future__ import annotations

from fractalpus.capsules.handoff import (
    verify_shift_handoff_integrity as wired_verify_integrity,
)
from fractalpus.capsules.handoff_integrity import (
    HANDOFF_INTEGRITY_SCHEMA_VERSION,
    HandoffIntegrityReport,
    verify_shift_handoff_integrity,
)

_UUID_PARENT = "11111111-1111-4111-8111-111111111111"
_UUID_ACTIVE = "22222222-2222-4222-8222-222222222222"
_UUID_NEXT = "33333333-3333-4333-8333-333333333333"
_UUID_RETIRED = "44444444-4444-4444-8444-444444444444"


def _base_payload() -> dict[str, object]:
    return {
        "schema_version": "shift_handoff.v1",
        "created_at_utc": "2026-12-31T12:00:00Z",
        "previous_timestamp_utc": "2026-12-31T11:00:00Z",
        "shift_handoff": {
            "schema_version": "shift_handoff.v1",
            "shift_index": 3,
            "verified_ground_truth": {"green": True},
            "active_runway": {"open_epics": ["#7544", "#7545"]},
            "exact_cids": {
                "parent_cid": _UUID_PARENT,
                "active_cid": _UUID_ACTIVE,
                "next_shift_cid": _UUID_NEXT,
            },
            "rotation_chain": [_UUID_PARENT, _UUID_ACTIVE, _UUID_NEXT],
        },
    }


def test_clean_handoff_passes_with_deterministic_digest() -> None:
    payload = _base_payload()
    r1 = verify_shift_handoff_integrity(
        payload,
        previous_open_epics=["#7544", "#7545"],
        retired_cids=[_UUID_RETIRED],
        live_cids=[_UUID_ACTIVE, _UUID_NEXT],
    )
    r2 = wired_verify_integrity(
        payload,
        previous_open_epics=["#7544", "#7545"],
        retired_cids=[_UUID_RETIRED],
        live_cids=[_UUID_ACTIVE, _UUID_NEXT],
    )
    assert isinstance(r1, HandoffIntegrityReport)
    assert r1.ok is True
    assert r1.schema_version == HANDOFF_INTEGRITY_SCHEMA_VERSION
    assert r1.violations == ()
    assert r1.dropped_epics == ()
    assert r1.stale_cids == ()
    assert r1.airlock_findings == ()
    assert r1.timestamp_monotonic is True
    assert len(r1.integrity_sha256) == 64
    assert r1.integrity_sha256 == r2.integrity_sha256


def test_stale_and_retired_cids_fail_closed() -> None:
    payload = _base_payload()
    shift = payload["shift_handoff"]
    assert isinstance(shift, dict)
    shift["exact_cids"]["active_cid"] = _UUID_RETIRED

    report = verify_shift_handoff_integrity(payload, retired_cids=[_UUID_RETIRED])
    assert report.ok is False
    assert _UUID_RETIRED in report.stale_cids
    assert any("stale_retired_cid" in v for v in report.violations)


def test_unlisted_active_cid_against_live_set_fails_closed() -> None:
    payload = _base_payload()
    report = verify_shift_handoff_integrity(payload, live_cids=[_UUID_ACTIVE])
    assert report.ok is False
    assert _UUID_NEXT in report.stale_cids
    assert any("stale_unlisted_cid" in v for v in report.violations)


def test_self_referential_and_malformed_cids_fail_closed() -> None:
    payload = _base_payload()
    shift = payload["shift_handoff"]
    assert isinstance(shift, dict)
    shift["exact_cids"]["next_shift_cid"] = _UUID_PARENT
    shift["exact_cids"]["coordinator_cid"] = "x"
    shift["rotation_chain"] = [_UUID_PARENT, _UUID_PARENT]

    report = verify_shift_handoff_integrity(payload)
    assert report.ok is False
    assert any("parent_cid equals next_shift_cid" in v for v in report.violations)
    assert any("invalid_cid_format" in v for v in report.violations)
    assert any("rotation_chain[1] repeats prior CID" in v for v in report.violations)


def test_dropped_open_epic_fails_unless_explicitly_accounted_with_reason() -> None:
    payload = _base_payload()
    dropped = verify_shift_handoff_integrity(
        payload,
        previous_open_epics=["#7544", "#7545", "#7599"],
    )
    assert dropped.ok is False
    assert dropped.dropped_epics == ("#7599",)
    assert any("dropped_open_epics" in v for v in dropped.violations)

    # Empty reason still fails closed.
    payload["closed_epics"] = [{"id": "#7599", "reason": "   "}]
    empty_reason = verify_shift_handoff_integrity(
        payload,
        previous_open_epics=["#7544", "#7545", "#7599"],
    )
    assert empty_reason.ok is False
    assert empty_reason.dropped_epics == ("#7599",)

    # Explicit reason passes.
    payload["closed_epics"] = [{"id": "#7599", "reason": "merged via PR"}]
    accounted = verify_shift_handoff_integrity(
        payload,
        previous_open_epics=["#7544", "#7545", "#7599"],
    )
    assert accounted.ok is True
    assert accounted.dropped_epics == ()


def test_airlock_rejects_secret_and_local_path_drift() -> None:
    synthetic_secret = "s" + "k-proj-1234567890abcdef"
    synthetic_local_path = "C:" + "\\Us" + "ers\\someone\\secret.txt"
    payload = _base_payload()
    shift = payload["shift_handoff"]
    assert isinstance(shift, dict)
    shift["verified_ground_truth"] = {
        "note": f"leaked {synthetic_secret} from {synthetic_local_path}",
    }

    report = verify_shift_handoff_integrity(payload)
    assert report.ok is False
    assert len(report.airlock_findings) >= 2
    assert any("airlock_failed" in v for v in report.violations)


def test_non_monotonic_timestamp_fails_closed() -> None:
    payload = _base_payload()
    payload["previous_timestamp_utc"] = "2026-12-31T15:00:00Z"
    payload["created_at_utc"] = "2026-12-31T12:00:00Z"

    report = verify_shift_handoff_integrity(payload)
    assert report.ok is False
    assert report.timestamp_monotonic is False
    assert any("non_monotonic_timestamp" in v for v in report.violations)
