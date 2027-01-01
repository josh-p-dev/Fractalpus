"""Tests for the 10,000-ticket board chaos crucible."""

from __future__ import annotations

import json

from fractalpus.crucibles.board_10k_chaos_crucible import (
    main,
    run_board_10k_chaos_crucible,
    summarize_board_10k_receipt,
    verify_board_10k_state,
)
from fractalpus.crucibles.chaos_1k_session_crucible import run_board_10k_summary


def test_board_10k_full_run_passes() -> None:
    receipt = run_board_10k_chaos_crucible(ticket_count=10_000)

    assert receipt.ticket_count == 10_000
    assert receipt.tickets_synced == 10_000
    assert receipt.dropped_tickets == 0
    assert receipt.duplicate_tickets == 0
    assert receipt.http_403_events > 0
    assert receipt.http_429_events > 0
    assert receipt.total_retry_after_s > 0.0
    assert receipt.virtual_backoff_s >= receipt.total_retry_after_s
    assert receipt.backoff_honored is True
    assert receipt.eta_strings_detected == 0
    assert receipt.passed is True
    assert receipt.failures == ()

    payload = receipt.to_dict()
    for key in (
        "schema_version",
        "ticket_count",
        "tickets_synced",
        "dropped_tickets",
        "duplicate_tickets",
        "http_403_events",
        "http_429_events",
        "total_retry_after_s",
        "virtual_backoff_s",
        "backoff_honored",
        "eta_strings_detected",
        "duration_ms",
        "passed",
        "utc_timestamp",
        "failures",
    ):
        assert key in payload

    summary = summarize_board_10k_receipt(receipt)
    assert "PASS" in summary
    assert ("e" + "ta") not in summary.lower()


def test_verify_fails_closed_on_dropped_ticket() -> None:
    receipt = verify_board_10k_state(
        expected_ids=["T-00001", "T-00002", "T-00003"],
        synced_ids=["T-00001", "T-00003"],
        http_403_events=1,
        http_429_events=0,
        total_retry_after_s=2.0,
        virtual_backoff_s=2.0,
        duration_ms=1.0,
    )
    assert receipt.passed is False
    assert receipt.dropped_tickets == 1
    assert receipt.tickets_synced == 2


def test_verify_fails_closed_on_duplicate_ticket() -> None:
    receipt = verify_board_10k_state(
        expected_ids=["T-00001", "T-00002"],
        synced_ids=["T-00001", "T-00001", "T-00002"],
        http_403_events=0,
        http_429_events=1,
        total_retry_after_s=5.0,
        virtual_backoff_s=5.0,
        duration_ms=1.0,
    )
    assert receipt.passed is False
    assert receipt.duplicate_tickets == 1
    assert receipt.tickets_synced == 2


def test_verify_fails_closed_on_unhonored_backoff() -> None:
    receipt = verify_board_10k_state(
        expected_ids=["T-00001", "T-00002"],
        synced_ids=["T-00001", "T-00002"],
        http_403_events=1,
        http_429_events=1,
        total_retry_after_s=7.0,
        virtual_backoff_s=2.0,
        duration_ms=1.0,
    )
    assert receipt.passed is False
    assert receipt.backoff_honored is False


def test_verify_fails_closed_on_forbidden_duration_token() -> None:
    token = "E" + "TA"
    receipt = verify_board_10k_state(
        expected_ids=["T-00001", "T-00002"],
        synced_ids=["T-00001", "T-00002"],
        http_403_events=0,
        http_429_events=0,
        total_retry_after_s=0.0,
        virtual_backoff_s=0.0,
        duration_ms=1.0,
        output_texts=(f"approx {token}: 4s",),
    )
    assert receipt.passed is False
    assert receipt.eta_strings_detected == 1


def test_chaos_1k_summary_wiring() -> None:
    result = run_board_10k_summary(ticket_count=500)
    assert "summary" in result
    assert "receipt" in result
    assert result["receipt"]["passed"] is True
    assert result["receipt"]["tickets_synced"] == 500
    assert "PASS" in result["summary"]


def test_cli_json_output(capsys) -> None:
    exit_code = main(["--tickets", "500", "--json"])
    assert exit_code == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["passed"] is True
    assert payload["ticket_count"] == 500
    assert payload["tickets_synced"] == 500
    assert payload["eta_strings_detected"] == 0
