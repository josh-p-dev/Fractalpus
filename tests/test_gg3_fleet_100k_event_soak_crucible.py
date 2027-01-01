"""Tests for GG-3 #9105: 100K-event fleet lifecycle soak & SHA-384 integrity crucible."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
import tracemalloc
from datetime import datetime, timezone

from fractalpus.crucibles.board_10k_chaos_crucible import (
    Board10KChaosReceipt,
    run_board_and_fleet_soak_suite,
)
from fractalpus.crucibles.fleet_100k_event_soak_crucible import (
    Fleet100KEventSoakReceipt,
    iter_fleet_lifecycle_events,
    main,
    run_fleet_100k_event_soak_crucible,
    summarize_fleet_100k_receipt,
)

_FORBIDDEN_TOKEN_RE = re.compile(r"\be" + r"ta\b", re.IGNORECASE)
_SHA384_HEX_LEN = hashlib.sha384().digest_size * 2


def test_fleet_100k_event_soak_full_run() -> None:
    receipt = run_fleet_100k_event_soak_crucible(num_events=100_000)

    assert isinstance(receipt, Fleet100KEventSoakReceipt)
    assert receipt.passed is True
    assert receipt.processed == 100_000
    assert receipt.num_events == 100_000
    assert receipt.dropped == 0
    assert receipt.sha384_verified is True
    assert receipt.tamper_detected is False
    assert receipt.stream_sha384 == receipt.expected_sha384
    assert len(receipt.stream_sha384) == _SHA384_HEX_LEN
    assert 0.0 <= receipt.p50_ms <= receipt.p95_ms <= receipt.p99_ms
    assert receipt.total_duration_ms >= 0.0
    assert receipt.eta_strings_detected == 0
    assert receipt.failures == ()

    parsed_ts = datetime.fromisoformat(receipt.timestamp.replace("Z", "+00:00"))
    assert parsed_ts.tzinfo == timezone.utc

    summary = summarize_fleet_100k_receipt(receipt)
    assert "PASS" in summary
    assert _FORBIDDEN_TOKEN_RE.findall(summary) == []
    assert _FORBIDDEN_TOKEN_RE.findall(receipt.to_json()) == []


def test_fleet_100k_soak_tamper_index_fails_closed() -> None:
    receipt = run_fleet_100k_event_soak_crucible(
        num_events=2_000,
        tamper_event_index=777,
    )

    assert receipt.sha384_verified is False
    assert receipt.tamper_detected is True
    assert receipt.stream_sha384 != receipt.expected_sha384
    assert receipt.passed is False
    assert len(receipt.failures) >= 1


def test_fleet_100k_soak_corrupt_stream_fails_closed() -> None:
    receipt = run_fleet_100k_event_soak_crucible(
        num_events=500,
        corrupt_stream=True,
    )

    assert receipt.sha384_verified is False
    assert receipt.tamper_detected is True
    assert receipt.passed is False


def test_fleet_event_stream_is_lazy_and_bounded_memory() -> None:
    assert inspect.isgeneratorfunction(iter_fleet_lifecycle_events)

    tracemalloc.start()
    try:
        receipt = run_fleet_100k_event_soak_crucible(num_events=100_000)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert receipt.passed is True
    # Bounded O(1) memory stays far below materializing 100K event dicts/timings.
    assert peak_bytes < 5 * 1024 * 1024


def test_board_and_fleet_soak_suite_integration() -> None:
    suite = run_board_and_fleet_soak_suite(ticket_count=200, num_events=1_000)

    assert suite["passed"] is True
    assert isinstance(suite["board_receipt"], Board10KChaosReceipt)
    assert isinstance(suite["fleet_receipt"], Fleet100KEventSoakReceipt)
    assert suite["board_receipt"].passed is True
    assert suite["fleet_receipt"].passed is True
    assert suite["fleet_receipt"].sha384_verified is True
    assert _FORBIDDEN_TOKEN_RE.findall(suite["board_summary"]) == []
    assert _FORBIDDEN_TOKEN_RE.findall(suite["fleet_summary"]) == []


def test_fleet_soak_cli_json(capsys) -> None:
    exit_code = main(["--events", "250", "--json"])
    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["processed"] == 250
    assert payload["sha384_verified"] is True
    assert len(payload["stream_sha384"]) == _SHA384_HEX_LEN

    fail_code = main(["--events", "250", "--corrupt-stream", "--json"])
    assert fail_code == 1
    fail_payload = json.loads(capsys.readouterr().out)
    assert fail_payload["passed"] is False
    assert fail_payload["sha384_verified"] is False
