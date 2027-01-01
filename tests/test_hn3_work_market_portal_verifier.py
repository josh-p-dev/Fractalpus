"""Behavioral tests for HN-3 native work-market portal claim & disjointness verifier."""

from __future__ import annotations

import copy
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus import board_cells
from fractalpus.board_cells import __main__ as board_cells_main
from fractalpus.board_cells.native_work_market_portal import WorkMarketEngine
from fractalpus.board_cells.work_market.ledger import read_events
from fractalpus.board_cells.work_market_portal_verifier import (
    CATEGORY_COLLISION,
    CATEGORY_EXPIRED,
    CATEGORY_INCONSISTENT,
    CATEGORY_MALFORMED,
    PortalVerificationResult,
    format_utc_timestamp,
    is_expired,
    parse_utc_timestamp,
    verify_portal_claims,
    verify_portal_events,
    verify_portal_state,
)


def _claim(
    task_id: str,
    worker_id: str,
    owned_globs: list[str],
    *,
    fencing_token: int = 1,
    ttl_seconds: float = 60.0,
    granted_at: str = "2027-01-01T10:00:00Z",
    expires_at: str = "2027-01-01T10:01:00Z",
    bid_score: float = 10.0,
) -> dict[str, object]:
    return {
        "task_id": task_id,
        "worker_id": worker_id,
        "owned_globs": owned_globs,
        "fencing_token": fencing_token,
        "ttl_seconds": ttl_seconds,
        "granted_at": granted_at,
        "expires_at": expires_at,
        "bid_score": bid_score,
    }


def test_parse_utc_timestamp_normalizes_naive_and_offset() -> None:
    naive = datetime(2027, 1, 1, 12, 0, 0)
    parsed_naive = parse_utc_timestamp(naive)
    assert parsed_naive.tzinfo == timezone.utc
    assert format_utc_timestamp(parsed_naive) == "2027-01-01T12:00:00Z"

    offset_str = "2027-01-01T07:00:00-05:00"
    parsed_offset = parse_utc_timestamp(offset_str)
    assert parsed_offset.tzinfo == timezone.utc
    assert format_utc_timestamp(parsed_offset) == "2027-01-01T12:00:00Z"
    assert parse_utc_timestamp("2027-01-01T12:00:00Z") == parsed_offset


def test_disjoint_non_expired_claims_pass() -> None:
    now = "2027-01-01T10:00:30Z"
    claims = [
        _claim("t-1", "w-1", ["src/alpha/*.py"], fencing_token=1),
        _claim("t-2", "w-2", ["src/beta/*.py"], fencing_token=2),
    ]
    offers = {
        "t-1": {"task_id": "t-1", "status": "LEASED", "active_worker_id": "w-1"},
        "t-2": {"task_id": "t-2", "status": "LEASED", "active_worker_id": "w-2"},
    }
    res = verify_portal_claims(claims, offers=offers, now=now)
    assert isinstance(res, PortalVerificationResult)
    assert res.ok is True
    assert res.violations == ()
    assert res.checked_claims == 2
    assert res.checked_offers == 2
    assert res.to_dict()["ok"] is True


def test_duplicate_task_claim_rejected() -> None:
    claims = [
        _claim("t-1", "w-1", ["src/a.py"], fencing_token=1),
        _claim("t-1", "w-2", ["src/b.py"], fencing_token=2),
    ]
    res = verify_portal_claims(claims, now="2027-01-01T10:00:30Z")
    assert res.ok is False
    assert "DUPLICATE_TASK_CLAIM" in res.violation_codes
    assert res.collision_count >= 1
    assert any(v.category == CATEGORY_COLLISION for v in res.violations)


def test_glob_collision_rejected() -> None:
    claims = [
        _claim("t-1", "w-1", ["fractalpus/board_cells/*.py"], fencing_token=1),
        _claim(
            "t-2",
            "w-2",
            ["fractalpus/board_cells/work_market_portal_verifier.py"],
            fencing_token=2,
        ),
    ]
    res = verify_portal_claims(claims, now="2027-01-01T10:00:30Z")
    assert res.ok is False
    assert "GLOB_COLLISION" in res.violation_codes
    assert res.collision_count == 1


def test_exact_expiry_boundary_and_expired_offer() -> None:
    expires_at = "2027-01-01T10:01:00Z"
    assert is_expired(expires_at, "2027-01-01T10:00:59Z") is False
    assert is_expired(expires_at, "2027-01-01T10:01:00Z") is True

    claim = _claim("t-1", "w-1", ["src/a.py"], expires_at=expires_at)
    before = verify_portal_claims([claim], now="2027-01-01T10:00:59Z")
    assert before.ok is True

    exact = verify_portal_claims([claim], now="2027-01-01T10:01:00Z")
    assert exact.ok is False
    assert "EXPIRED_CLAIM" in exact.violation_codes
    assert exact.expired_count == 1
    assert any(v.category == CATEGORY_EXPIRED for v in exact.violations)

    offers = {
        "t-1": {
            "task_id": "t-1",
            "status": "OPEN",
            "owned_globs": ["src/a.py"],
            "expires_at": "2027-01-01T10:00:30Z",
        }
    }
    offer_res = verify_portal_claims(
        [_claim("t-1", "w-1", ["src/a.py"], expires_at="2027-01-01T10:05:00Z")],
        offers=offers,
        now="2027-01-01T10:00:30Z",
    )
    assert offer_res.ok is False
    assert "EXPIRED_OFFER" in offer_res.violation_codes


def test_malformed_claims_rejected() -> None:
    now = "2027-01-01T10:00:30Z"
    cases = [
        ("not-a-mapping", "MALFORMED_CLAIM"),
        ({"task_id": "t-1"}, "MISSING_REQUIRED_FIELDS"),
        (_claim("t-1", "w-1", ["../escape.py"]), "INVALID_OWNED_GLOBS"),
        (_claim("t-1", "w-1", ["src/a.py"], fencing_token=True), "INVALID_FENCING_TOKEN"),  # type: ignore[arg-type]
        (_claim("t-1", "w-1", ["src/a.py"], ttl_seconds=-5.0), "INVALID_TTL"),
        (_claim("t-1", "w-1", ["src/a.py"], bid_score=math.nan), "INVALID_BID_SCORE"),
        (_claim("t-1", "w-1", ["src/a.py"], expires_at="not-a-date"), "INVALID_TIMESTAMP"),
    ]
    for bad_claim, expected_code in cases:
        res = verify_portal_claims([bad_claim], now=now)  # type: ignore[list-item]
        assert res.ok is False, f"Expected failure for {expected_code}"
        assert expected_code in res.violation_codes, (
            f"Expected {expected_code}, got {res.violation_codes}"
        )
        assert res.malformed_count >= 1
        assert any(v.category == CATEGORY_MALFORMED for v in res.violations)


def test_inconsistent_state_rejected() -> None:
    now = "2027-01-01T10:00:30Z"

    # Terminal task
    res_term = verify_portal_claims(
        [_claim("t-1", "w-1", ["src/a.py"], fencing_token=1)],
        offers={"t-1": {"task_id": "t-1", "status": "MERGED"}},
        now=now,
    )
    assert "CLAIM_ON_TERMINAL_TASK" in res_term.violation_codes
    assert any(v.category == CATEGORY_INCONSISTENT for v in res_term.violations)

    # Start > expiry
    res_ts = verify_portal_claims(
        [
            _claim(
                "t-1",
                "w-1",
                ["src/a.py"],
                granted_at="2027-01-01T10:02:00Z",
                expires_at="2027-01-01T10:01:00Z",
            )
        ],
        now=now,
    )
    assert "INCONSISTENT_TIMESTAMPS" in res_ts.violation_codes

    # Unknown offer
    res_unknown = verify_portal_claims(
        [_claim("t-missing", "w-1", ["src/a.py"])],
        offers={"t-other": {"task_id": "t-other", "status": "OPEN"}},
        now=now,
    )
    assert "UNKNOWN_OFFER" in res_unknown.violation_codes

    # Duplicate fencing token
    res_dup_tok = verify_portal_claims(
        [
            _claim("t-1", "w-1", ["src/a.py"], fencing_token=7),
            _claim("t-2", "w-2", ["src/b.py"], fencing_token=7),
        ],
        now=now,
    )
    assert "DUPLICATE_FENCING_TOKEN" in res_dup_tok.violation_codes


def test_work_market_engine_snapshot_and_tampered_events(tmp_path: Path) -> None:
    log_path = tmp_path / "work_market_events.jsonl"
    engine = WorkMarketEngine(log_path=log_path)
    t0 = datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc)

    engine.post_task(
        task_id="hn3-task",
        title="Verify portal",
        owned_globs=["fractalpus/board_cells/work_market_portal_verifier.py"],
        now=t0,
    )
    engine.claim_task(
        task_id="hn3-task",
        worker_id="worker-1",
        ttl_seconds=60.0,
        now=t0,
    )

    state = engine.snapshot()
    assert verify_portal_state(state, now=t0 + timedelta(seconds=30)).ok is True
    expired = verify_portal_state(state, now=t0 + timedelta(seconds=60))
    assert expired.ok is False
    assert "EXPIRED_CLAIM" in expired.violation_codes

    events = read_events(log_path)
    assert verify_portal_events(events, now=t0 + timedelta(seconds=10)).ok is True

    tampered = copy.deepcopy(events)
    tampered[-1]["payload"]["worker_id"] = "evil-worker"
    tampered_res = verify_portal_events(tampered, now=t0 + timedelta(seconds=10))
    assert tampered_res.ok is False
    assert "CHAIN_INTEGRITY_ERROR" in tampered_res.violation_codes


def test_board_cells_live_entrypoint_discovers_and_invokes_verifier() -> None:
    """Invoke live fractalpus.board_cells package and CLI entrypoints with behavioral assertions."""
    assert "work_market_portal_verifier" in board_cells.discover_cell_names()

    cell = board_cells.load_cell("work_market_portal_verifier")
    resolved_verify = board_cells.resolve_symbol("verify_portal_claims")
    assert resolved_verify is cell.verify_portal_claims

    now = "2027-01-01T10:00:30Z"
    ok_res = resolved_verify(
        [
            _claim("t-live-1", "w-1", ["src/alpha/*.py"], fencing_token=10),
            _claim("t-live-2", "w-2", ["src/beta/*.py"], fencing_token=11),
        ],
        now=now,
    )
    assert ok_res.ok is True
    assert ok_res.checked_claims == 2

    bad_res = resolved_verify(
        [
            _claim("t-live-1", "w-1", ["src/shared/*.py"], fencing_token=10),
            _claim("t-live-2", "w-2", ["src/shared/app.py"], fencing_token=11),
        ],
        now=now,
    )
    assert bad_res.ok is False
    assert "GLOB_COLLISION" in bad_res.violation_codes

    with pytest.raises(SystemExit) as exc_info:
        board_cells_main.main(["--help"])
    assert exc_info.value.code == 0
