"""Behavioral and adversarial tests for FP-3 #8998 zombie reaper verifier."""
from __future__ import annotations

import json
from typing import Any

import pytest

from fractalpus.supervisor.shift_graph_auditor import (
    ShiftNode,
    audit_shift_graph,
    verify_shift_zombie_reap_targets,
)
from fractalpus.supervisor.zombie_reaper_verifier import (
    UNSAFE_PID_REJECTED,
    ReapCandidate,
    build_exact_pid_reap_command,
    contains_unsafe_kill_pattern,
    normalize_os_profile,
    parse_utc_iso_timestamp,
    validate_exact_numeric_pid,
    verify_reap_candidate,
    verify_zombie_reap_targets,
)

_START_UTC = "2026-06-01T12:00:00+00:00"
_START_UTC_Z = "2026-06-01T12:00:00Z"
_OTHER_START_UTC = "2026-06-01T12:05:00+00:00"
_FORBIDDEN_TOKENS = ("/im", "pkill", "killall", "*", "?")


def _assert_safe_command(command: list[str]) -> None:
    assert command
    joined_lower = " ".join(command).lower()
    for token in _FORBIDDEN_TOKENS:
        assert token not in joined_lower, f"Forbidden token {token!r} found in {command!r}"


def _orphan_graph() -> list[ShiftNode]:
    return [
        ShiftNode(node_id="l0-root", tier="L0", status="active", metadata={"pid": 1001}),
        ShiftNode(
            node_id="l1-retired",
            tier="L1",
            parent_id="l0-root",
            status="retired",
            metadata={"pid": 2002},
        ),
        ShiftNode(
            node_id="l2-orphan",
            tier="L2",
            parent_id="l1-retired",
            status="active",
            metadata={"pid": 4242},
        ),
        ShiftNode(
            node_id="l1-healthy",
            tier="L1",
            parent_id="l0-root",
            status="active",
            metadata={"pid": 3003},
        ),
    ]


@pytest.mark.parametrize(
    ("os_profile", "force", "expected_command"),
    [
        ("win32", False, ["taskkill", "/PID", "4242", "/T", "/F"]),
        ("win32", True, ["taskkill", "/PID", "4242", "/T", "/F"]),
        ("darwin", False, ["kill", "-TERM", "4242"]),
        ("darwin", True, ["kill", "-9", "4242"]),
        ("linux", False, ["kill", "-TERM", "4242"]),
        ("linux", True, ["kill", "-9", "4242"]),
    ],
)
def test_verified_orphaned_shift_pid_produces_safe_exact_plan(
    os_profile: str,
    force: bool,
    expected_command: list[str],
) -> None:
    nodes = _orphan_graph()
    candidate = ReapCandidate(
        pid=4242,
        node_id="l2-orphan",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
        force=force,
    )
    plan = verify_reap_candidate(candidate, os_profile=os_profile, nodes=nodes)
    assert plan.ok is True
    assert plan.dry_run is True
    assert plan.pid == 4242
    assert plan.node_id == "l2-orphan"
    assert plan.os_profile == os_profile
    assert plan.command == expected_command
    _assert_safe_command(plan.command)


def test_verified_retired_shift_pid_produces_safe_exact_plan() -> None:
    nodes = _orphan_graph()
    candidate = ReapCandidate(
        pid=2002,
        node_id="l1-retired",
        start_time_utc=_START_UTC_Z,
        expected_start_time_utc=_START_UTC,
    )
    plan = verify_reap_candidate(candidate, os_profile="linux", nodes=nodes)
    assert plan.ok is True
    assert plan.dry_run is True
    assert plan.pid == 2002
    assert plan.node_id == "l1-retired"
    assert plan.command == ["kill", "-TERM", "2002"]
    _assert_safe_command(plan.command)


def test_candidate_from_mapping_and_to_dict_round_trip() -> None:
    raw: dict[str, Any] = {
        "pid": 4242,
        "node_id": "l2-orphan",
        "start_time_utc": _START_UTC,
        "expected_start_time_utc": _START_UTC,
        "image_name": "python3",
        "command": "python3 -m worker",
        "force": True,
    }
    candidate = ReapCandidate.from_dict(raw)
    assert candidate.to_dict() == raw
    plan = verify_reap_candidate(raw, os_profile="darwin", nodes=_orphan_graph())
    assert plan.ok is True
    assert plan.command == ["kill", "-9", "4242"]
    _assert_safe_command(plan.command)


@pytest.mark.parametrize("bad_pid", [0, 1, -5, True, False, "python.exe", "*", "1234", None, 42.5])
def test_rejects_invalid_or_unsafe_pid_targets(bad_pid: Any) -> None:
    nodes = [
        ShiftNode(
            node_id="l2-orphan",
            tier="L2",
            parent_id="missing-parent",
            status="active",
        )
    ]
    candidate = ReapCandidate(
        pid=bad_pid,
        node_id="l2-orphan",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan = verify_reap_candidate(candidate, os_profile="linux", nodes=nodes)
    assert plan.ok is False
    assert plan.reason_code == UNSAFE_PID_REJECTED
    assert plan.command == []


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "pkill python",
        "killall -9 python",
        "taskkill /IM python.exe /F",
        "wmic process where name='python.exe' delete",
        "python*",
        "proc?",
    ],
)
@pytest.mark.parametrize("field_name", ["command", "image_name"])
def test_rejects_wildcard_and_image_name_kill_patterns(field_name: str, bad_pattern: str) -> None:
    assert contains_unsafe_kill_pattern(bad_pattern) is not None
    kwargs: dict[str, Any] = {
        "pid": 4242,
        "node_id": "l2-orphan",
        "start_time_utc": _START_UTC,
        "expected_start_time_utc": _START_UTC,
        field_name: bad_pattern,
    }
    plan = verify_reap_candidate(
        ReapCandidate(**kwargs),
        os_profile="win32",
        nodes=_orphan_graph(),
    )
    assert plan.ok is False
    assert plan.reason_code == UNSAFE_PID_REJECTED
    assert plan.command == []


def test_rejects_unowned_pids() -> None:
    nodes = _orphan_graph()
    # Missing node_id
    missing_id = ReapCandidate(
        pid=4242,
        node_id="",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan_missing = verify_reap_candidate(missing_id, os_profile="linux", nodes=nodes)
    assert plan_missing.ok is False
    assert plan_missing.reason_code == UNSAFE_PID_REJECTED

    # Unknown node_id
    unknown_id = ReapCandidate(
        pid=4242,
        node_id="l2-nonexistent",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan_unknown = verify_reap_candidate(unknown_id, os_profile="linux", nodes=nodes)
    assert plan_unknown.ok is False
    assert plan_unknown.reason_code == UNSAFE_PID_REJECTED

    # nodes=None
    no_graph = ReapCandidate(
        pid=4242,
        node_id="l2-orphan",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan_none = verify_reap_candidate(no_graph, os_profile="linux", nodes=None)
    assert plan_none.ok is False
    assert plan_none.reason_code == UNSAFE_PID_REJECTED


def test_rejects_healthy_active_shift_pid() -> None:
    candidate = ReapCandidate(
        pid=3003,
        node_id="l1-healthy",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan = verify_reap_candidate(candidate, os_profile="linux", nodes=_orphan_graph())
    assert plan.ok is False
    assert plan.reason_code == UNSAFE_PID_REJECTED
    assert plan.command == []


def test_rejects_pid_mismatch_against_node_metadata() -> None:
    candidate = ReapCandidate(
        pid=9999,
        node_id="l2-orphan",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan = verify_reap_candidate(candidate, os_profile="linux", nodes=_orphan_graph())
    assert plan.ok is False
    assert plan.reason_code == UNSAFE_PID_REJECTED
    assert plan.command == []


@pytest.mark.parametrize(
    ("start_time_utc", "expected_start_time_utc"),
    [
        (None, _START_UTC),
        (_START_UTC, None),
        ("not-a-timestamp", _START_UTC),
        (_START_UTC, "not-a-timestamp"),
        ("2026-06-01T12:00:00", _START_UTC),
        (_START_UTC, "2026-06-01T12:00:00"),
        (_START_UTC, _OTHER_START_UTC),
    ],
)
def test_rejects_invalid_missing_naive_or_mismatched_start_time(
    start_time_utc: str | None,
    expected_start_time_utc: str | None,
) -> None:
    candidate = ReapCandidate(
        pid=4242,
        node_id="l2-orphan",
        start_time_utc=start_time_utc,
        expected_start_time_utc=expected_start_time_utc,
    )
    plan = verify_reap_candidate(candidate, os_profile="linux", nodes=_orphan_graph())
    assert plan.ok is False
    assert plan.reason_code == UNSAFE_PID_REJECTED
    assert plan.command == []


@pytest.mark.parametrize("bad_os", ["freebsd", "", None])
def test_rejects_unsupported_os_profile(bad_os: str | None) -> None:
    assert normalize_os_profile(bad_os) is None
    candidate = ReapCandidate(
        pid=4242,
        node_id="l2-orphan",
        start_time_utc=_START_UTC,
        expected_start_time_utc=_START_UTC,
    )
    plan = verify_reap_candidate(candidate, os_profile=bad_os, nodes=_orphan_graph())
    assert plan.ok is False
    assert plan.reason_code == UNSAFE_PID_REJECTED
    assert plan.command == []


def test_helper_validators_fail_closed() -> None:
    assert validate_exact_numeric_pid(4242) == 4242
    assert validate_exact_numeric_pid(1) is None
    assert validate_exact_numeric_pid(True) is None
    assert validate_exact_numeric_pid("4242") is None
    assert validate_exact_numeric_pid(42.5) is None
    assert parse_utc_iso_timestamp(_START_UTC_Z) == parse_utc_iso_timestamp(_START_UTC)
    assert parse_utc_iso_timestamp("2026-06-01T12:00:00") is None
    assert parse_utc_iso_timestamp("2026-06-01T12:00:00+02:00") is None
    assert parse_utc_iso_timestamp("") is None
    assert parse_utc_iso_timestamp(None) is None
    with pytest.raises(ValueError, match=UNSAFE_PID_REJECTED):
        build_exact_pid_reap_command(1, "linux")
    with pytest.raises(ValueError, match=UNSAFE_PID_REJECTED):
        build_exact_pid_reap_command(4242, "freebsd")


def test_batch_report_mixed_valid_and_invalid_candidates() -> None:
    nodes = _orphan_graph()
    audit_report = audit_shift_graph(nodes)
    candidates = [
        ReapCandidate(
            pid=4242,
            node_id="l2-orphan",
            start_time_utc=_START_UTC,
            expected_start_time_utc=_START_UTC,
        ),
        ReapCandidate(
            pid=3003,
            node_id="l1-healthy",
            start_time_utc=_START_UTC,
            expected_start_time_utc=_START_UTC,
        ),
        ReapCandidate(
            pid="python.exe",
            node_id="l2-orphan",
            start_time_utc=_START_UTC,
            expected_start_time_utc=_START_UTC,
        ),
    ]
    report = verify_zombie_reap_targets(
        candidates,
        os_profile="win32",
        nodes=nodes,
        audit_report=audit_report,
    )
    assert report.ok is False
    assert report.dry_run is True
    assert report.os_profile == "win32"
    assert report.checked_count == 3
    assert len(report.approved_plans) == 1
    assert len(report.rejected_plans) == 2
    assert report.approved_plans[0].pid == 4242
    assert UNSAFE_PID_REJECTED in report.violation_codes

    payload = report.to_dict()
    round_tripped = json.loads(json.dumps(payload))
    assert round_tripped["ok"] is False
    assert round_tripped["dry_run"] is True
    assert round_tripped["checked_count"] == 3
    assert len(round_tripped["approved_plans"]) == 1
    assert len(round_tripped["rejected_plans"]) == 2
    assert UNSAFE_PID_REJECTED in round_tripped["violation_codes"]


def test_batch_report_all_valid_candidates() -> None:
    nodes = _orphan_graph()
    candidates = [
        ReapCandidate(
            pid=4242,
            node_id="l2-orphan",
            start_time_utc=_START_UTC,
            expected_start_time_utc=_START_UTC,
        ),
        ReapCandidate(
            pid=2002,
            node_id="l1-retired",
            start_time_utc=_START_UTC_Z,
            expected_start_time_utc=_START_UTC,
        ),
    ]
    report = verify_zombie_reap_targets(candidates, os_profile="linux", nodes=nodes)
    assert report.ok is True
    assert report.checked_count == 2
    assert len(report.approved_plans) == 2
    assert report.rejected_plans == []
    assert report.violation_codes == []


def test_batch_report_unsupported_os_fails_closed() -> None:
    report = verify_zombie_reap_targets(
        [
            ReapCandidate(
                pid=4242,
                node_id="l2-orphan",
                start_time_utc=_START_UTC,
                expected_start_time_utc=_START_UTC,
            )
        ],
        os_profile="freebsd",
        nodes=_orphan_graph(),
    )
    assert report.ok is False
    assert report.approved_plans == []
    assert UNSAFE_PID_REJECTED in report.violation_codes


def test_shift_graph_auditor_wiring_verifies_orphan_and_rejects_healthy() -> None:
    nodes = _orphan_graph()
    candidates = [
        {
            "pid": 4242,
            "node_id": "l2-orphan",
            "start_time_utc": _START_UTC,
            "expected_start_time_utc": _START_UTC,
        },
        {
            "pid": 3003,
            "node_id": "l1-healthy",
            "start_time_utc": _START_UTC,
            "expected_start_time_utc": _START_UTC,
        },
    ]
    report = verify_shift_zombie_reap_targets(candidates, os_profile="linux", nodes=nodes)
    assert report.ok is False
    assert report.dry_run is True
    assert report.checked_count == 2
    assert [p.pid for p in report.approved_plans] == [4242]
    assert report.approved_plans[0].command == ["kill", "-TERM", "4242"]
    assert [p.pid for p in report.rejected_plans] == [3003]
    assert report.rejected_plans[0].reason_code == UNSAFE_PID_REJECTED
    assert UNSAFE_PID_REJECTED in report.violation_codes
