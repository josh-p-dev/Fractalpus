"""Tests for board GraphQL fetch retry & Retry-After backpressure verifier (HJ-3 #9286)."""

from __future__ import annotations

import datetime
import email.utils

from fractalpus.board_cells.graphql_fetch import verify_fetch_backpressure
from fractalpus.board_cells.graphql_fetch_backpressure_verifier import (
    parse_retry_after,
    verify_graphql_fetch_backpressure,
)


def test_parse_retry_after_numeric() -> None:
    assert parse_retry_after(5) == 5.0
    assert parse_retry_after(2.5) == 2.5
    assert parse_retry_after("7.25") == 7.25
    assert parse_retry_after(-3) == 0.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("   ") is None
    assert parse_retry_after(True) is None


def test_parse_retry_after_http_date_utc() -> None:
    ref = datetime.datetime(2027, 1, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
    future = ref + datetime.timedelta(seconds=30)
    past = ref - datetime.timedelta(seconds=10)
    assert parse_retry_after(email.utils.format_datetime(future, usegmt=True), now=ref) == 30.0
    assert parse_retry_after(email.utils.format_datetime(past, usegmt=True), now=ref) == 0.0


def test_compliant_retry_trace() -> None:
    events = [
        {"status": 200},
        {"status": 429, "retry_after": "3", "observed_delay": 3.0},
        {"status": 429, "observed_delay": 1.0},
        {"status": 429, "observed_delay": 2.0},
        {"status": 200},
    ]
    report = verify_graphql_fetch_backpressure(events, policy={"adaptive_backpressure": True})
    assert report["ok"] is True
    assert report["violations"] == []
    assert report["events_checked"] == 5
    assert report["rate_limit_events"] == 3
    assert report["checked_at"].endswith("+00:00")


def test_violated_retry_after_too_short() -> None:
    events = [{"status": 429, "retry_after": 10, "observed_delay": 2.5}]
    report = verify_graphql_fetch_backpressure(events)
    assert report["ok"] is False
    assert any(v["code"] == "RETRY_AFTER_VIOLATION" for v in report["violations"])


def test_zero_delay_hot_retry_loop() -> None:
    events = [{"status": 429, "observed_delay": 0}]
    report = verify_graphql_fetch_backpressure(events)
    assert report["ok"] is False
    assert any(v["code"] == "HOT_RETRY_LOOP" for v in report["violations"])


def test_exponential_backoff_regression() -> None:
    events = [
        {"status": 429, "observed_delay": 4.0},
        {"status": 429, "observed_delay": 1.5},
    ]
    report = verify_graphql_fetch_backpressure(events)
    assert report["ok"] is False
    assert any(v["code"] == "BACKOFF_REGRESSION" for v in report["violations"])


def test_invented_cap_policy_rejection() -> None:
    report = verify_graphql_fetch_backpressure(
        [],
        policy={
            "HARD_CAP_CONCURRENCY": 4,
            "MAX_WORKERS": 8,
            "MAX_TABS": 3,
            "clamp_fetch_concurrency": True,
        },
    )
    assert report["ok"] is False
    cap_keys = {v["key"] for v in report["violations"] if v["code"] == "INVENTED_CAP"}
    assert cap_keys == {"HARD_CAP_CONCURRENCY", "MAX_WORKERS", "MAX_TABS", "clamp_fetch_concurrency"}


def test_graphql_fetch_integration_helper() -> None:
    report = verify_fetch_backpressure(
        [{"status": 429, "retry_after": "2", "observed_delay": 2.0}],
        policy={"adaptive": True},
    )
    assert report["ok"] is True
    assert report["rate_limit_events"] == 1
