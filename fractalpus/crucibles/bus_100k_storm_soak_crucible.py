"""GS-3 #9203: 100K-Message Distributed Bus Storm & SHA-384 Receipt Integrity Soak Crucible.

Streams synthetic multi-lane bus envelopes with bounded O(1) memory (lazy generator
iteration, O(lanes) per-lane sequence/clock cursors, and a fixed-bucket latency
histogram), verifies end-to-end stream integrity via streaming ``hashlib.sha384()``
and ``compute_envelope_sha384``, supports deterministic fault injection (drops,
causal-order inversions, and payload tampering), and emits deterministic latency
percentiles with zero forbidden duration-estimate displays.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import time
import tracemalloc
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from fractalpus.crucibles.bus_storm_resilience_crucible import (
    compute_envelope_sha384,
)

CRUCIBLE_SCHEMA_VERSION = "1.0"
_ERROR_SAMPLE_LIMIT = 32
_ENVELOPE_KINDS = (
    "dispatch",
    "heartbeat",
    "checkpoint",
    "ack",
    "handoff",
    "closeout",
)


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


class _FixedLatencyHistogram:
    """Bounded O(1)-memory piecewise-linear latency histogram in nanoseconds.

    Covers 0 ns .. 1,000,000,000 ns (1 s) across 3,701 fixed integer buckets:
    - Tier 0: 0..1 ms at 1 us resolution (1,000 buckets)
    - Tier 1: 1..10 ms at 10 us resolution (900 buckets)
    - Tier 2: 10..100 ms at 100 us resolution (900 buckets)
    - Tier 3: 100..1,000 ms at 1 ms resolution (900 buckets)
    - Overflow: >= 1,000 ms (1 bucket)
    """

    _T0_END = 1_000
    _T1_END = 10_000
    _T2_END = 100_000
    _T3_END = 1_000_000
    _TOTAL_BUCKETS = 1000 + 900 + 900 + 900 + 1

    def __init__(self) -> None:
        self._buckets = [0] * self._TOTAL_BUCKETS
        self._count = 0
        self._max_ns = 0

    @property
    def count(self) -> int:
        return self._count

    def record_ns(self, duration_ns: int) -> None:
        self._max_ns = max(self._max_ns, duration_ns)
        us = duration_ns // 1_000 if duration_ns > 0 else 0
        if us < self._T0_END:
            idx = us
        elif us < self._T1_END:
            idx = 1000 + (us - self._T0_END) // 10
        elif us < self._T2_END:
            idx = 1900 + (us - self._T1_END) // 100
        elif us < self._T3_END:
            idx = 2800 + (us - self._T2_END) // 1_000
        else:
            idx = self._TOTAL_BUCKETS - 1
        self._buckets[idx] += 1
        self._count += 1

    @staticmethod
    def _bucket_upper_ms(idx: int) -> float:
        if idx < 1000:
            return (idx + 1) / 1_000.0
        if idx < 1900:
            return (1_000 + (idx - 1000 + 1) * 10) / 1_000.0
        if idx < 2800:
            return (10_000 + (idx - 1900 + 1) * 100) / 1_000.0
        if idx < 3700:
            return (100_000 + (idx - 2800 + 1) * 1_000) / 1_000.0
        return 1_000.0

    def percentile_ms(self, pct: float) -> float:
        if self._count == 0:
            return 0.0
        rank = int(self._count * pct)
        if rank <= 0:
            rank = 1
        elif rank > self._count:
            rank = self._count
        cumulative = 0
        for idx, bucket_hits in enumerate(self._buckets):
            if bucket_hits:
                cumulative += bucket_hits
                if cumulative >= rank:
                    return round(self._bucket_upper_ms(idx), 6)
        return 1_000.0

    @property
    def max_ms(self) -> float:
        return round(self._max_ns / 1_000_000.0, 6)


def _iter_bus_envelopes(message_count: int, lanes: int) -> Iterator[dict[str, Any]]:
    """Lazily yield synthetic multi-lane bus envelopes with O(1) memory."""
    kind_count = len(_ENVELOPE_KINDS)
    for global_idx in range(message_count):
        lane = global_idx % lanes
        seq = global_idx // lanes
        yield {
            "global_idx": global_idx,
            "lane": lane,
            "seq": seq,
            "causal_clock": global_idx + 1,
            "msg_id": f"msg-{global_idx:06d}",
            "kind": _ENVELOPE_KINDS[global_idx % kind_count],
            "payload_tag": f"l{lane}-s{seq}",
        }


def _record_error(errors: list[str], message: str) -> None:
    if len(errors) < _ERROR_SAMPLE_LIMIT:
        errors.append(message)


@dataclass
class Storm100KSoakReport:
    """Deterministic JSON-serializable report for the 100K bus storm soak crucible."""

    ok: bool
    schema_version: str
    verification_tier: str
    message_count: int
    processed_count: int
    lanes: int
    drop_count: int
    causal_inversion_count: int
    tamper_count: int
    expected_stream_sha384: str
    observed_stream_sha384: str
    sha384_match: bool
    peak_traced_bytes: int
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    elapsed_ms: float
    messages_per_sec: float
    generated_at_utc: str
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report to a JSON-compatible dictionary."""
        return asdict(self)


def _run_soak_loop(
    message_count: int,
    lanes: int,
    drop_set: frozenset[int],
    inversion_set: frozenset[int],
    tamper_set: frozenset[int],
) -> tuple[
    int,
    int,
    int,
    int,
    str,
    str,
    float,
    float,
    float,
    float,
    float,
    list[str],
]:
    expected_hasher = hashlib.sha384()
    observed_hasher = hashlib.sha384()
    histogram = _FixedLatencyHistogram()
    expected_lane_seq = [0] * lanes
    last_lane_causal_clock = [0] * lanes
    errors: list[str] = []

    processed_count = 0
    drop_count = 0
    causal_inversion_count = 0
    tamper_count = 0

    perf_ns = time.perf_counter_ns
    t_start = perf_ns()

    for envelope in _iter_bus_envelopes(message_count, lanes):
        t0 = perf_ns()
        global_idx = int(envelope["global_idx"])
        lane = int(envelope["lane"])

        expected_digest = compute_envelope_sha384(envelope)
        expected_hasher.update(expected_digest.encode("ascii"))

        if global_idx in drop_set:
            histogram.record_ns(perf_ns() - t0)
            continue

        obs_envelope = envelope
        obs_receipt = expected_digest
        mutated = False

        if global_idx in inversion_set:
            obs_envelope = dict(obs_envelope)
            prev_clock = last_lane_causal_clock[lane]
            obs_envelope["causal_clock"] = max(0, prev_clock - 1) if prev_clock > 0 else -1
            obs_receipt = compute_envelope_sha384(obs_envelope)
            mutated = True

        if global_idx in tamper_set:
            if not mutated:
                obs_envelope = dict(obs_envelope)
            obs_envelope["payload_tag"] = f"{obs_envelope['payload_tag']}::tampered"
            mutated = True

        obs_digest = compute_envelope_sha384(obs_envelope) if mutated else expected_digest
        observed_hasher.update(obs_digest.encode("ascii"))

        obs_seq = int(obs_envelope["seq"])
        if obs_seq > expected_lane_seq[lane]:
            gap = obs_seq - expected_lane_seq[lane]
            drop_count += gap
            _record_error(
                errors,
                f"lane={lane} seq gap: expected {expected_lane_seq[lane]}, got {obs_seq} (gap={gap})",
            )
            expected_lane_seq[lane] = obs_seq + 1
        elif obs_seq == expected_lane_seq[lane]:
            expected_lane_seq[lane] = obs_seq + 1

        obs_clock = int(obs_envelope["causal_clock"])
        if obs_clock < last_lane_causal_clock[lane]:
            causal_inversion_count += 1
            _record_error(
                errors,
                f"lane={lane} global_idx={global_idx} causal inversion: "
                f"clock={obs_clock} < last={last_lane_causal_clock[lane]}",
            )
        else:
            last_lane_causal_clock[lane] = obs_clock

        if obs_digest != obs_receipt:
            tamper_count += 1
            _record_error(
                errors,
                f"lane={lane} global_idx={global_idx} receipt tamper detected",
            )

        processed_count += 1
        histogram.record_ns(perf_ns() - t0)

    # Detect trailing drops where the final message(s) in a lane never arrived.
    for lane in range(lanes):
        expected_total = ((message_count - 1 - lane) // lanes + 1) if lane < message_count else 0
        if expected_lane_seq[lane] < expected_total:
            trailing_gap = expected_total - expected_lane_seq[lane]
            drop_count += trailing_gap
            _record_error(
                errors,
                f"lane={lane} trailing drop: expected {expected_total} messages, "
                f"received {expected_lane_seq[lane]} (gap={trailing_gap})",
            )

    elapsed_ms = (perf_ns() - t_start) / 1_000_000.0
    return (
        processed_count,
        drop_count,
        causal_inversion_count,
        tamper_count,
        expected_hasher.hexdigest(),
        observed_hasher.hexdigest(),
        histogram.percentile_ms(0.50),
        histogram.percentile_ms(0.95),
        histogram.percentile_ms(0.99),
        histogram.max_ms,
        elapsed_ms,
        errors,
    )


def run_bus_100k_storm_soak_crucible(
    *,
    message_count: int = 100_000,
    lanes: int = 8,
    inject_drop_indices: Sequence[int] | None = None,
    inject_causal_inversion_indices: Sequence[int] | None = None,
    inject_tamper_indices: Sequence[int] | None = None,
    measure_memory: bool = False,
) -> Storm100KSoakReport:
    """Stream synthetic multi-lane bus envelopes with O(1) memory and SHA-384 verification."""
    eff_messages = int(message_count)
    eff_lanes = int(lanes)
    if eff_messages < 1:
        raise ValueError(f"message_count must be >= 1, got {eff_messages}")
    if eff_lanes < 1:
        raise ValueError(f"lanes must be >= 1, got {eff_lanes}")

    drop_set = frozenset(int(i) for i in inject_drop_indices) if inject_drop_indices else frozenset()
    inversion_set = (
        frozenset(int(i) for i in inject_causal_inversion_indices)
        if inject_causal_inversion_indices
        else frozenset()
    )
    tamper_set = (
        frozenset(int(i) for i in inject_tamper_indices) if inject_tamper_indices else frozenset()
    )

    peak_traced_bytes = 0
    if measure_memory:
        was_tracing = tracemalloc.is_tracing()
        if not was_tracing:
            tracemalloc.start()
        else:
            tracemalloc.reset_peak()
        try:
            result = _run_soak_loop(eff_messages, eff_lanes, drop_set, inversion_set, tamper_set)
            _, peak = tracemalloc.get_traced_memory()
            peak_traced_bytes = int(peak)
        finally:
            if not was_tracing:
                tracemalloc.stop()
    else:
        result = _run_soak_loop(eff_messages, eff_lanes, drop_set, inversion_set, tamper_set)

    (
        processed_count,
        drop_count,
        causal_inversion_count,
        tamper_count,
        expected_stream_sha384,
        observed_stream_sha384,
        p50_ms,
        p95_ms,
        p99_ms,
        max_ms,
        elapsed_ms,
        errors,
    ) = result

    sha384_match = expected_stream_sha384 == observed_stream_sha384
    if not sha384_match and not errors:
        _record_error(errors, "stream sha384 mismatch")
    if processed_count != eff_messages and not any("drop" in e or "gap" in e for e in errors):
        _record_error(
            errors,
            f"processed_count ({processed_count}) != message_count ({eff_messages})",
        )

    messages_per_sec = (processed_count / (elapsed_ms / 1_000.0)) if elapsed_ms > 0 else 0.0
    ok = (
        processed_count == eff_messages
        and drop_count == 0
        and causal_inversion_count == 0
        and tamper_count == 0
        and sha384_match
    )

    return Storm100KSoakReport(
        ok=ok,
        schema_version=CRUCIBLE_SCHEMA_VERSION,
        verification_tier="unit_verified",
        message_count=eff_messages,
        processed_count=processed_count,
        lanes=eff_lanes,
        drop_count=drop_count,
        causal_inversion_count=causal_inversion_count,
        tamper_count=tamper_count,
        expected_stream_sha384=expected_stream_sha384,
        observed_stream_sha384=observed_stream_sha384,
        sha384_match=sha384_match,
        peak_traced_bytes=peak_traced_bytes,
        p50_ms=p50_ms,
        p95_ms=p95_ms,
        p99_ms=p99_ms,
        max_ms=max_ms,
        elapsed_ms=round(elapsed_ms, 3),
        messages_per_sec=round(messages_per_sec, 3),
        generated_at_utc=_utc_now_iso(),
        errors=errors,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint outputting a JSON ``Storm100KSoakReport``."""
    parser = argparse.ArgumentParser(
        prog="bus_100k_storm_soak_crucible",
        description="Run the 100K-Message Distributed Bus Storm & SHA-384 Receipt Integrity Soak Crucible.",
    )
    parser.add_argument(
        "--messages",
        type=int,
        default=100_000,
        help="Total messages to stream (default: 100000).",
    )
    parser.add_argument(
        "--lanes",
        type=int,
        default=8,
        help="Number of concurrent logical lanes (default: 8).",
    )
    parser.add_argument(
        "--measure-memory",
        action="store_true",
        help="Measure peak traced memory bytes via tracemalloc.",
    )
    args = parser.parse_args(argv)

    report = run_bus_100k_storm_soak_crucible(
        message_count=args.messages,
        lanes=args.lanes,
        measure_memory=args.measure_memory,
    )
    print(json.dumps(report.to_dict(), sort_keys=True))
    return 0 if report.ok else 1


__all__ = [
    "CRUCIBLE_SCHEMA_VERSION",
    "Storm100KSoakReport",
    "main",
    "run_bus_100k_storm_soak_crucible",
]


if __name__ == "__main__":
    raise SystemExit(main())
