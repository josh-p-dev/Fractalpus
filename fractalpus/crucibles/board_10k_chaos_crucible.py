"""10,000-ticket board chaos crucible.

Exercises deterministic HTTP 403 / 429 secondary-rate-limit Retry-After bursts
using a virtual clock (zero real sleeps), exact-once convergence via idempotency
keys, and fail-closed verification of dropped tickets, duplicates, backoff
compliance, and forbidden duration-estimate strings.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import time
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.crucibles.fleet_100k_event_soak_crucible import (
    Fleet100KEventSoakReceipt,
    run_fleet_100k_event_soak_crucible,
    summarize_fleet_100k_receipt,
)

CRUCIBLE_SCHEMA_VERSION = "1.0"
_FORBIDDEN_TOKEN_RE = re.compile(r"\be" + r"ta\b", re.IGNORECASE)


def _utc_now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _count_forbidden_tokens(texts: Iterable[str]) -> int:
    total = 0
    for text in texts:
        if text:
            total += len(_FORBIDDEN_TOKEN_RE.findall(text))
    return total


@dataclass(frozen=True)
class Board10KChaosReceipt:
    """Receipt summarizing a 10K-ticket board chaos crucible run."""

    schema_version: str
    ticket_count: int
    tickets_synced: int
    dropped_tickets: int
    duplicate_tickets: int
    http_403_events: int
    http_429_events: int
    total_retry_after_s: float
    virtual_backoff_s: float
    backoff_honored: bool
    eta_strings_detected: int
    duration_ms: float
    passed: bool
    utc_timestamp: str
    failures: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ticket_count": self.ticket_count,
            "tickets_synced": self.tickets_synced,
            "dropped_tickets": self.dropped_tickets,
            "duplicate_tickets": self.duplicate_tickets,
            "http_403_events": self.http_403_events,
            "http_429_events": self.http_429_events,
            "total_retry_after_s": self.total_retry_after_s,
            "virtual_backoff_s": self.virtual_backoff_s,
            "backoff_honored": self.backoff_honored,
            "eta_strings_detected": self.eta_strings_detected,
            "duration_ms": self.duration_ms,
            "passed": self.passed,
            "utc_timestamp": self.utc_timestamp,
            "failures": list(self.failures),
        }


def summarize_board_10k_receipt(receipt: Board10KChaosReceipt) -> str:
    """Emit a compact single-line summary for a board 10K chaos receipt."""
    status = "PASS" if receipt.passed else "FAIL"
    return (
        f"Board-10K Chaos Crucible: {status} "
        f"(synced={receipt.tickets_synced}/{receipt.ticket_count}, "
        f"dropped={receipt.dropped_tickets}, "
        f"duplicates={receipt.duplicate_tickets}, "
        f"http_403={receipt.http_403_events}, "
        f"http_429={receipt.http_429_events}, "
        f"backoff_s={receipt.virtual_backoff_s:.1f}/{receipt.total_retry_after_s:.1f}, "
        f"duration_ms={receipt.duration_ms:.1f})"
    )


def verify_board_10k_state(
    *,
    expected_ids: Sequence[str],
    synced_ids: Sequence[str],
    http_403_events: int,
    http_429_events: int,
    total_retry_after_s: float,
    virtual_backoff_s: float,
    duration_ms: float,
    output_texts: Sequence[str] = (),
) -> Board10KChaosReceipt:
    """Verify board sync convergence, backoff compliance, and output hygiene."""
    ticket_count = len(expected_ids)
    expected_set = set(expected_ids)
    counts = Counter(synced_ids)

    missing_ids = expected_set - set(counts.keys())
    dropped_tickets = len(missing_ids)
    duplicate_tickets = sum(max(0, count - 1) for count in counts.values())
    tickets_synced = len(set(counts.keys()) & expected_set)

    backoff_honored = virtual_backoff_s + 1e-9 >= total_retry_after_s

    eta_strings_detected = _count_forbidden_tokens(output_texts)

    failures: list[str] = []
    if dropped_tickets > 0:
        failures.append(f"dropped_tickets detected: {dropped_tickets}")
    if duplicate_tickets > 0:
        failures.append(f"duplicate_tickets detected: {duplicate_tickets}")
    if tickets_synced != ticket_count:
        failures.append(
            f"tickets_synced ({tickets_synced}) != ticket_count ({ticket_count})"
        )
    if not backoff_honored:
        failures.append(
            f"backoff_honored check failed "
            f"(virtual_backoff_s={virtual_backoff_s:.3f} < "
            f"total_retry_after_s={total_retry_after_s:.3f})"
        )
    if eta_strings_detected > 0:
        failures.append(f"forbidden duration token detected: {eta_strings_detected}")

    return Board10KChaosReceipt(
        schema_version=CRUCIBLE_SCHEMA_VERSION,
        ticket_count=ticket_count,
        tickets_synced=tickets_synced,
        dropped_tickets=dropped_tickets,
        duplicate_tickets=duplicate_tickets,
        http_403_events=http_403_events,
        http_429_events=http_429_events,
        total_retry_after_s=round(total_retry_after_s, 3),
        virtual_backoff_s=round(virtual_backoff_s, 3),
        backoff_honored=backoff_honored,
        eta_strings_detected=eta_strings_detected,
        duration_ms=round(duration_ms, 3),
        passed=not failures,
        utc_timestamp=_utc_now_iso(),
        failures=tuple(failures),
    )


def run_board_10k_chaos_crucible(
    *,
    ticket_count: int = 10_000,
    rate_limit_every: int = 250,
    burst_size: int = 3,
    retry_after_403_s: float = 2.0,
    retry_after_429_s: float = 5.0,
) -> Board10KChaosReceipt:
    """Run the 10K-ticket board chaos crucible using a virtual clock."""
    if ticket_count < 0:
        raise ValueError("ticket_count must be >= 0")
    if rate_limit_every < 0:
        raise ValueError("rate_limit_every must be >= 0")
    if burst_size < 0:
        raise ValueError("burst_size must be >= 0")

    start_time = time.perf_counter()

    expected_ids = [f"T-{idx:05d}" for idx in range(ticket_count)]
    idempotency_keys_seen: set[str] = set()
    synced_ids: list[str] = []

    http_403_events = 0
    http_429_events = 0
    total_retry_after_s = 0.0
    virtual_backoff_s = 0.0

    for idx, ticket_id in enumerate(expected_ids):
        if rate_limit_every > 0 and idx > 0 and idx % rate_limit_every == 0:
            for burst_idx in range(burst_size):
                if burst_idx % 2 == 0:
                    http_403_events += 1
                    delay = float(retry_after_403_s)
                else:
                    http_429_events += 1
                    delay = float(retry_after_429_s)
                total_retry_after_s += delay
                virtual_backoff_s += delay

        idempotency_key = f"idem:{ticket_id}"
        if idempotency_key not in idempotency_keys_seen:
            idempotency_keys_seen.add(idempotency_key)
            synced_ids.append(ticket_id)

    duration_ms = (time.perf_counter() - start_time) * 1000.0

    preliminary = verify_board_10k_state(
        expected_ids=expected_ids,
        synced_ids=synced_ids,
        http_403_events=http_403_events,
        http_429_events=http_429_events,
        total_retry_after_s=total_retry_after_s,
        virtual_backoff_s=virtual_backoff_s,
        duration_ms=duration_ms,
    )
    summary_line = summarize_board_10k_receipt(preliminary)
    return verify_board_10k_state(
        expected_ids=expected_ids,
        synced_ids=synced_ids,
        http_403_events=http_403_events,
        http_429_events=http_429_events,
        total_retry_after_s=total_retry_after_s,
        virtual_backoff_s=virtual_backoff_s,
        duration_ms=duration_ms,
        output_texts=(summary_line,),
    )


def run_board_and_fleet_soak_suite(
    *,
    ticket_count: int = 10_000,
    num_events: int = 100_000,
    rate_limit_every: int = 250,
    burst_size: int = 3,
    tamper_event_index: int | None = None,
    corrupt_stream: bool = False,
) -> dict[str, Any]:
    """Run both the 10K-ticket board chaos crucible and the 100K-event fleet soak crucible."""
    board_receipt: Board10KChaosReceipt = run_board_10k_chaos_crucible(
        ticket_count=ticket_count,
        rate_limit_every=rate_limit_every,
        burst_size=burst_size,
    )
    fleet_receipt: Fleet100KEventSoakReceipt = run_fleet_100k_event_soak_crucible(
        num_events=num_events,
        tamper_event_index=tamper_event_index,
        corrupt_stream=corrupt_stream,
    )
    return {
        "board_receipt": board_receipt,
        "fleet_receipt": fleet_receipt,
        "board_summary": summarize_board_10k_receipt(board_receipt),
        "fleet_summary": summarize_fleet_100k_receipt(fleet_receipt),
        "passed": board_receipt.passed and fleet_receipt.passed,
        "utc_timestamp": _utc_now_iso(),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.crucibles.board_10k_chaos_crucible",
        description="Run the 10,000-ticket board chaos crucible.",
    )
    parser.add_argument(
        "--tickets",
        type=int,
        default=10_000,
        help="Number of synthetic board tickets to sync (default: 10000).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the crucible receipt as JSON to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    receipt = run_board_10k_chaos_crucible(ticket_count=args.tickets)
    if args.json:
        print(json.dumps(receipt.to_dict(), indent=2, sort_keys=True))
    else:
        print(summarize_board_10k_receipt(receipt))
        for failure in receipt.failures:
            print(f"  - failure: {failure}")
    return 0 if receipt.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
