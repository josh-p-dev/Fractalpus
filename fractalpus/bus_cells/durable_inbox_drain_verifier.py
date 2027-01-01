"""Distributed bus durable-inbox zero-drop drain & cursor-advancement verifier.

Pure Python 3.10+ stdlib only (uses ``datetime.timezone.utc``, never ``UTC``).
Verifies deterministic zero-drop durable-inbox draining, strict monotonic
contiguous-watermark cursor advancement, idempotent partial-ack retries, and
concurrent multi-reader contention with canonical sorted-key JSON ``SHA-384``
receipts.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
import time
from collections.abc import Iterable, Sequence
from datetime import datetime, timezone
from typing import Any

from .durable_inbox_cell import DURABLE_MESSAGE_STATES

SCHEMA_VERSION = "1.0"

DROPPED_ENVELOPE_DETECTED = "DROPPED_ENVELOPE_DETECTED"
DOUBLE_CONSUMPTION_DETECTED = "DOUBLE_CONSUMPTION_DETECTED"
STALE_CURSOR_REGRESSION = "STALE_CURSOR_REGRESSION"
CURSOR_SKIPPED_UNACKED = "CURSOR_SKIPPED_UNACKED"
DIGEST_MISMATCH = "DIGEST_MISMATCH"

ERROR_CODES = (
    DROPPED_ENVELOPE_DETECTED,
    DOUBLE_CONSUMPTION_DETECTED,
    STALE_CURSOR_REGRESSION,
    CURSOR_SKIPPED_UNACKED,
    DIGEST_MISMATCH,
)

__all__ = [
    "CURSOR_SKIPPED_UNACKED",
    "DIGEST_MISMATCH",
    "DOUBLE_CONSUMPTION_DETECTED",
    "DROPPED_ENVELOPE_DETECTED",
    "DURABLE_MESSAGE_STATES",
    "ERROR_CODES",
    "SCHEMA_VERSION",
    "STALE_CURSOR_REGRESSION",
    "DurableInboxDrainReceipt",
    "DurableInboxDrainVerifier",
    "compute_drain_receipt_digest",
    "run_durable_inbox_drain_verifier",
    "validate_cursor_advancement",
    "validate_cursor_watermark",
    "validate_drain_completeness",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_drain_receipt_digest(
    *,
    enqueued_ids: Sequence[str],
    drained_ids: Sequence[str],
    initial_cursor: int,
    final_cursor: int,
    cursor_history: Sequence[int] = (),
) -> str:
    """Return deterministic SHA-384 hex digest over canonical sorted-key drain state."""
    payload = {
        "cursor_history": [int(c) for c in cursor_history],
        "drained_ids": [str(eid) for eid in drained_ids],
        "enqueued_ids": [str(eid) for eid in enqueued_ids],
        "final_cursor": int(final_cursor),
        "initial_cursor": int(initial_cursor),
        "schema_version": SCHEMA_VERSION,
    }
    return hashlib.sha384(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class DurableInboxDrainReceipt:
    """Immutable receipt returned by durable-inbox drain verification."""

    enqueued_count: int
    drained_count: int
    dropped_count: int
    double_consumed_count: int
    duplicate_deliveries_suppressed: int
    partial_ack_retries: int
    initial_cursor: int
    final_cursor: int
    cursor_history: tuple[int, ...]
    sha384_digest: str
    passed: bool
    error_codes: tuple[str, ...]
    diagnostics: tuple[str, ...]
    duration_ms: float
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to a JSON-compatible dictionary."""
        return {
            "enqueued_count": self.enqueued_count,
            "drained_count": self.drained_count,
            "dropped_count": self.dropped_count,
            "double_consumed_count": self.double_consumed_count,
            "duplicate_deliveries_suppressed": self.duplicate_deliveries_suppressed,
            "partial_ack_retries": self.partial_ack_retries,
            "initial_cursor": self.initial_cursor,
            "final_cursor": self.final_cursor,
            "cursor_history": list(self.cursor_history),
            "sha384_digest": self.sha384_digest,
            "passed": self.passed,
            "error_codes": list(self.error_codes),
            "diagnostics": list(self.diagnostics),
            "duration_ms": self.duration_ms,
            "timestamp_utc": self.timestamp_utc,
        }


def validate_cursor_advancement(
    cursor_history: Sequence[int],
    *,
    initial_cursor: int | None = None,
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Fail-closed validator ensuring cursor history never regresses."""
    errors: list[str] = []
    diagnostics: list[str] = []
    prev: int | None = int(initial_cursor) if initial_cursor is not None else None
    for idx, raw in enumerate(cursor_history):
        cur = int(raw)
        if prev is not None and cur < prev:
            errors.append(STALE_CURSOR_REGRESSION)
            diagnostics.append(
                f"cursor regression at index {idx}: prev={prev} next={cur}"
            )
            break
        prev = cur
    return (not errors, tuple(errors), tuple(diagnostics))


def validate_cursor_watermark(
    enqueued_cursors: Sequence[int],
    acked_cursors: Iterable[int],
    reported_cursor: int,
    *,
    initial_cursor: int = 0,
) -> tuple[bool, tuple[str, ...], tuple[str, ...]]:
    """Fail-closed validator ensuring reported cursor never skips unacked envelopes."""
    ordered = sorted(int(c) for c in enqueued_cursors)
    acked = {int(c) for c in acked_cursors}
    watermark = int(initial_cursor)
    first_unacked: int | None = None
    for cur in ordered:
        if cur <= watermark:
            continue
        if cur in acked:
            watermark = cur
        else:
            first_unacked = cur
            break

    errors: list[str] = []
    diagnostics: list[str] = []
    rep = int(reported_cursor)
    if rep < int(initial_cursor):
        errors.append(STALE_CURSOR_REGRESSION)
        diagnostics.append(
            f"reported cursor {rep} regressed below initial_cursor {initial_cursor}"
        )
    if rep > watermark:
        errors.append(CURSOR_SKIPPED_UNACKED)
        gap_detail = (
            f" (first unacked cursor={first_unacked})"
            if first_unacked is not None
            else ""
        )
        diagnostics.append(
            f"reported cursor {rep} exceeded contiguous acked watermark {watermark}{gap_detail}"
        )
    return (not errors, tuple(errors), tuple(diagnostics))


def validate_drain_completeness(
    enqueued_ids: Sequence[str],
    drained_ids: Sequence[str],
    *,
    initial_cursor: int = 0,
    final_cursor: int = 0,
    cursor_history: Sequence[int] = (),
    expected_digest: str | None = None,
) -> tuple[bool, tuple[str, ...], tuple[str, ...], str, int, int]:
    """Fail-closed validator for drops, double-consumption, cursor regression, and digest."""
    enqueued = [str(e) for e in enqueued_ids]
    drained = [str(d) for d in drained_ids]
    errors: list[str] = []
    diagnostics: list[str] = []

    seen: set[str] = set()
    duplicates: list[str] = []
    for eid in drained:
        if eid in seen:
            duplicates.append(eid)
        else:
            seen.add(eid)

    missing = [eid for eid in enqueued if eid not in seen]
    dropped_count = len(missing)
    double_consumed_count = len(duplicates)

    if dropped_count > 0:
        errors.append(DROPPED_ENVELOPE_DETECTED)
        diagnostics.append(f"dropped {dropped_count} envelope(s): {missing[:5]}")

    if double_consumed_count > 0:
        errors.append(DOUBLE_CONSUMPTION_DETECTED)
        diagnostics.append(
            f"double-consumed {double_consumed_count} envelope(s): {duplicates[:5]}"
        )

    adv_ok, adv_errs, adv_diags = validate_cursor_advancement(
        cursor_history, initial_cursor=initial_cursor
    )
    if not adv_ok:
        for code in adv_errs:
            if code not in errors:
                errors.append(code)
        diagnostics.extend(adv_diags)
    elif int(final_cursor) < int(initial_cursor):
        if STALE_CURSOR_REGRESSION not in errors:
            errors.append(STALE_CURSOR_REGRESSION)
        diagnostics.append(
            f"final_cursor {final_cursor} regressed below initial_cursor {initial_cursor}"
        )

    actual_digest = compute_drain_receipt_digest(
        enqueued_ids=enqueued,
        drained_ids=drained,
        initial_cursor=initial_cursor,
        final_cursor=final_cursor,
        cursor_history=cursor_history,
    )
    if expected_digest is not None and actual_digest != expected_digest:
        errors.append(DIGEST_MISMATCH)
        diagnostics.append(
            f"SHA-384 digest mismatch: expected={expected_digest[:16]}... "
            f"actual={actual_digest[:16]}..."
        )

    return (
        not errors,
        tuple(errors),
        tuple(diagnostics),
        actual_digest,
        dropped_count,
        double_consumed_count,
    )


@dataclasses.dataclass
class _EnvelopeRecord:
    cursor: int
    envelope_id: str
    payload: Any
    idempotency_key: str | None
    state: str  # "queued" | "delivered" | "acknowledged"
    claimed_by: str | None = None
    attempts: int = 0


class DurableInboxDrainVerifier:
    """Thread-safe durable-inbox drain simulator and invariant verifier.

    Tracks monotonically assigned sequence cursors, atomic multi-reader claims,
    idempotent duplicate suppression, partial-ack retries, and a contiguous
    acknowledged watermark cursor that never skips unacked gaps.
    """

    def __init__(self, *, initial_cursor: int = 0) -> None:
        self._lock = threading.Lock()
        self._initial_cursor = int(initial_cursor)
        self._next_cursor = int(initial_cursor)
        self._watermark_cursor = int(initial_cursor)
        self._cursor_history: list[int] = [int(initial_cursor)]
        self._envelopes_by_id: dict[str, _EnvelopeRecord] = {}
        self._envelopes_by_cursor: dict[int, _EnvelopeRecord] = {}
        self._idempotency_index: dict[str, str] = {}
        self._enqueued_order: list[str] = []
        self._drained_order: list[str] = []
        self._duplicate_deliveries_suppressed = 0
        self._partial_ack_retries = 0
        self._started_perf = time.perf_counter()

    @property
    def initial_cursor(self) -> int:
        with self._lock:
            return self._initial_cursor

    @property
    def cursor(self) -> int:
        with self._lock:
            return self._watermark_cursor

    @property
    def cursor_history(self) -> tuple[int, ...]:
        with self._lock:
            return tuple(self._cursor_history)

    @property
    def enqueued_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._enqueued_order)

    @property
    def drained_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._drained_order)

    def enqueue(
        self,
        envelope_id: str,
        payload: Any = None,
        *,
        idempotency_key: str | None = None,
    ) -> int:
        """Enqueue an envelope with a monotonically increasing integer cursor.

        Duplicate ``envelope_id`` or ``idempotency_key`` values are suppressed
        idempotently without creating duplicate entries.
        """
        eid = str(envelope_id).strip()
        if not eid:
            raise ValueError("envelope_id must be a non-empty string")
        idem = str(idempotency_key).strip() if idempotency_key is not None else None
        if idem == "":
            idem = None

        with self._lock:
            if eid in self._envelopes_by_id:
                self._duplicate_deliveries_suppressed += 1
                return self._envelopes_by_id[eid].cursor
            if idem is not None and idem in self._idempotency_index:
                existing_eid = self._idempotency_index[idem]
                self._duplicate_deliveries_suppressed += 1
                return self._envelopes_by_id[existing_eid].cursor

            self._next_cursor += 1
            cur = self._next_cursor
            rec = _EnvelopeRecord(
                cursor=cur,
                envelope_id=eid,
                payload=payload,
                idempotency_key=idem,
                state="queued",
            )
            self._envelopes_by_id[eid] = rec
            self._envelopes_by_cursor[cur] = rec
            self._enqueued_order.append(eid)
            if idem is not None:
                self._idempotency_index[idem] = eid
            return cur

    def enqueue_many(
        self,
        envelopes: Sequence[str | tuple[str, Any]],
    ) -> list[int]:
        """Enqueue an arbitrarily sized batch of envelopes without artificial caps."""
        cursors: list[int] = []
        for item in envelopes:
            if isinstance(item, tuple):
                eid, payload = item[0], item[1]
            else:
                eid, payload = item, None
            cursors.append(self.enqueue(eid, payload=payload))
        return cursors

    def claim_batch(
        self,
        reader_id: str,
        *,
        batch_size: int | None = None,
    ) -> list[tuple[int, str, Any]]:
        """Atomically claim unclaimed queued envelopes for ``reader_id``."""
        rid = str(reader_id).strip()
        if not rid:
            raise ValueError("reader_id must be a non-empty string")
        if batch_size is not None and batch_size < 1:
            raise ValueError("batch_size must be >= 1 when specified")

        claimed: list[tuple[int, str, Any]] = []
        with self._lock:
            for eid in self._enqueued_order:
                rec = self._envelopes_by_id[eid]
                if rec.state != "queued":
                    continue
                rec.state = "delivered"
                rec.claimed_by = rid
                rec.attempts += 1
                claimed.append((rec.cursor, rec.envelope_id, rec.payload))
                if batch_size is not None and len(claimed) >= batch_size:
                    break
        return claimed

    def _advance_watermark_locked(self) -> int:
        prev = self._watermark_cursor
        probe = prev + 1
        while probe <= self._next_cursor:
            rec = self._envelopes_by_cursor.get(probe)
            if rec is None or rec.state != "acknowledged":
                break
            self._watermark_cursor = probe
            self._cursor_history.append(probe)
            probe += 1
        return self._watermark_cursor

    def acknowledge(
        self,
        envelope_ids: Iterable[str],
        *,
        reader_id: str | None = None,
    ) -> int:
        """Acknowledge envelopes idempotently and advance contiguous watermark cursor."""
        del reader_id
        with self._lock:
            for raw_eid in envelope_ids:
                eid = str(raw_eid).strip()
                rec = self._envelopes_by_id.get(eid)
                if rec is None:
                    continue
                if rec.state == "acknowledged":
                    self._duplicate_deliveries_suppressed += 1
                    continue
                rec.state = "acknowledged"
                rec.claimed_by = None
                self._drained_order.append(rec.envelope_id)
                self._advance_watermark_locked()
            return self._watermark_cursor

    def release_unacked(
        self,
        *,
        reader_id: str | None = None,
        envelope_ids: Iterable[str] | None = None,
    ) -> list[str]:
        """Return unacknowledged delivered envelopes to ``queued`` for retry."""
        filter_ids = {str(e).strip() for e in envelope_ids} if envelope_ids is not None else None
        released: list[str] = []
        with self._lock:
            for eid in self._enqueued_order:
                rec = self._envelopes_by_id[eid]
                if rec.state != "delivered":
                    continue
                if reader_id is not None and rec.claimed_by != reader_id:
                    continue
                if filter_ids is not None and eid not in filter_ids:
                    continue
                rec.state = "queued"
                rec.claimed_by = None
                self._partial_ack_retries += 1
                released.append(eid)
        return released

    def build_receipt(
        self,
        *,
        expected_digest: str | None = None,
        reported_cursor: int | None = None,
        cursor_history_override: Sequence[int] | None = None,
        drained_ids_override: Sequence[str] | None = None,
    ) -> DurableInboxDrainReceipt:
        """Verify all drain invariants and produce an immutable SHA-384 receipt."""
        with self._lock:
            enqueued = list(self._enqueued_order)
            drained = (
                list(drained_ids_override)
                if drained_ids_override is not None
                else list(self._drained_order)
            )
            history = (
                tuple(int(c) for c in cursor_history_override)
                if cursor_history_override is not None
                else tuple(self._cursor_history)
            )
            initial = self._initial_cursor
            final = int(reported_cursor) if reported_cursor is not None else self._watermark_cursor
            enqueued_cursors = [self._envelopes_by_id[eid].cursor for eid in enqueued]
            acked_cursors = [
                rec.cursor for rec in self._envelopes_by_id.values() if rec.state == "acknowledged"
            ]
            dups_suppressed = self._duplicate_deliveries_suppressed
            retries = self._partial_ack_retries
            elapsed_ms = round((time.perf_counter() - self._started_perf) * 1000.0, 3)

        ok_comp, comp_errs, comp_diags, digest, dropped_count, double_count = (
            validate_drain_completeness(
                enqueued,
                drained,
                initial_cursor=initial,
                final_cursor=final,
                cursor_history=history,
                expected_digest=expected_digest,
            )
        )
        ok_wm, wm_errs, wm_diags = validate_cursor_watermark(
            enqueued_cursors,
            acked_cursors,
            final,
            initial_cursor=initial,
        )

        error_codes: list[str] = list(comp_errs)
        for code in wm_errs:
            if code not in error_codes:
                error_codes.append(code)
        diagnostics = list(comp_diags) + list(wm_diags)
        passed = ok_comp and ok_wm and not error_codes

        return DurableInboxDrainReceipt(
            enqueued_count=len(enqueued),
            drained_count=len(drained),
            dropped_count=dropped_count,
            double_consumed_count=double_count,
            duplicate_deliveries_suppressed=dups_suppressed,
            partial_ack_retries=retries,
            initial_cursor=initial,
            final_cursor=final,
            cursor_history=history,
            sha384_digest=digest,
            passed=passed,
            error_codes=tuple(error_codes),
            diagnostics=tuple(diagnostics),
            duration_ms=elapsed_ms,
            timestamp_utc=_utc_now_iso(),
        )


def run_durable_inbox_drain_verifier(
    *,
    envelope_count: int = 32,
    reader_threads: int = 4,
    batch_size: int | None = 4,
    initial_cursor: int = 0,
    inject_duplicate_enqueues: bool = True,
    simulate_partial_ack_retry: bool = True,
) -> DurableInboxDrainReceipt:
    """Run end-to-end zero-drop drain verification under concurrent multi-reader contention.

    Covers:
    1. Clean zero-drop full drain with monotonic sequence cursors.
    2. Idempotent duplicate-delivery suppression.
    3. Partial-ack retry where unacked envelopes are re-delivered cleanly and
       already-acked envelopes are never double-consumed.
    4. Concurrent multi-reader contention coordinated with a ``threading.Barrier``.
    """
    if envelope_count < 0:
        raise ValueError("envelope_count must be >= 0")
    if reader_threads < 1:
        raise ValueError("reader_threads must be >= 1")
    if batch_size is not None and batch_size < 1:
        raise ValueError("batch_size must be >= 1 when specified")

    verifier = DurableInboxDrainVerifier(initial_cursor=initial_cursor)
    envelope_ids = [f"env-{idx:06d}" for idx in range(envelope_count)]
    verifier.enqueue_many(envelope_ids)

    if inject_duplicate_enqueues and envelope_ids:
        for eid in envelope_ids[: min(3, len(envelope_ids))]:
            verifier.enqueue(eid)

    if simulate_partial_ack_retry and len(envelope_ids) >= 2:
        # Claim first batch, ack only the second envelope (out-of-order),
        # confirm watermark stays at initial_cursor, then release unacked.
        first_claim = verifier.claim_batch("retry-probe", batch_size=2)
        if len(first_claim) == 2:
            first_eid = first_claim[0][1]
            second_eid = first_claim[1][1]
            verifier.acknowledge([second_eid], reader_id="retry-probe")
            # Re-ack already-acked envelope to exercise idempotent suppression.
            verifier.acknowledge([second_eid], reader_id="retry-probe")
            verifier.release_unacked(reader_id="retry-probe", envelope_ids=[first_eid])

    barrier = threading.Barrier(reader_threads)
    worker_errors: list[str] = []
    err_lock = threading.Lock()

    def _reader(idx: int) -> None:
        rid = f"reader-{idx}"
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            return
        while True:
            try:
                batch = verifier.claim_batch(rid, batch_size=batch_size)
                if not batch:
                    break
                verifier.acknowledge([eid for _cur, eid, _payload in batch], reader_id=rid)
            except (ValueError, RuntimeError) as exc:  # pragma: no cover - surfaced in diagnostics
                with err_lock:
                    worker_errors.append(f"{rid}: {exc}")
                break

    threads = [
        threading.Thread(target=_reader, args=(i,), name=f"hh3-drain-reader-{i}")
        for i in range(reader_threads)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    receipt = verifier.build_receipt()
    if worker_errors:
        merged_diags = receipt.diagnostics + tuple(worker_errors)
        return dataclasses.replace(
            receipt,
            passed=False,
            diagnostics=merged_diags,
        )
    return receipt
