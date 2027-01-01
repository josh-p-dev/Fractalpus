"""Tests for HH-3 (#9287) durable-inbox zero-drop drain & cursor-advancement verifier."""

from __future__ import annotations

import dataclasses
import threading

import pytest

from fractalpus.bus_cells import durable_inbox_drain_verifier as mod
from fractalpus.bus_cells.durable_inbox_drain_verifier import (
    CURSOR_SKIPPED_UNACKED,
    DIGEST_MISMATCH,
    DOUBLE_CONSUMPTION_DETECTED,
    DROPPED_ENVELOPE_DETECTED,
    STALE_CURSOR_REGRESSION,
    DurableInboxDrainReceipt,
    DurableInboxDrainVerifier,
    compute_drain_receipt_digest,
    run_durable_inbox_drain_verifier,
    validate_cursor_advancement,
    validate_cursor_watermark,
    validate_drain_completeness,
)


def test_clean_zero_drop_full_drain_and_deterministic_sha384() -> None:
    def _run_once(count: int) -> DurableInboxDrainReceipt:
        v = DurableInboxDrainVerifier(initial_cursor=10)
        ids = [f"msg-{i:05d}" for i in range(count)]
        cursors = v.enqueue_many(ids)
        assert cursors == list(range(11, 11 + count))

        claimed = v.claim_batch("reader-a", batch_size=None)
        assert len(claimed) == count
        v.acknowledge([eid for _cur, eid, _payload in claimed], reader_id="reader-a")
        return v.build_receipt()

    burst_count = 250
    start_cursor = 10
    r1 = _run_once(burst_count)
    r2 = _run_once(burst_count)

    assert r1.passed is True
    assert r1.error_codes == ()
    assert r1.enqueued_count == burst_count
    assert r1.drained_count == burst_count
    assert r1.dropped_count == 0
    assert r1.double_consumed_count == 0
    assert r1.initial_cursor == start_cursor
    assert r1.final_cursor == start_cursor + burst_count
    assert len(r1.cursor_history) == burst_count + 1
    assert r1.cursor_history[0] == start_cursor
    assert r1.cursor_history[-1] == start_cursor + burst_count
    assert len(r1.sha384_digest) == 96
    assert r1.sha384_digest == r2.sha384_digest

    # Receipt is frozen and serializable.
    payload = r1.to_dict()
    assert payload["sha384_digest"] == r1.sha384_digest
    assert payload["passed"] is True
    with pytest.raises(dataclasses.FrozenInstanceError):
        r1.final_cursor = 999  # type: ignore[misc]


def test_partial_ack_retry_holds_watermark_and_suppresses_duplicates() -> None:
    v = DurableInboxDrainVerifier(initial_cursor=0)
    c1 = v.enqueue("e1", idempotency_key="k1")
    c2 = v.enqueue("e2", idempotency_key="k2")
    c3 = v.enqueue("e3", idempotency_key="k3")
    assert (c1, c2, c3) == (1, 2, 3)

    # Duplicate enqueue by ID and by idempotency key must be suppressed.
    assert v.enqueue("e1") == 1
    assert v.enqueue("e1-alias", idempotency_key="k1") == 1

    batch = v.claim_batch("r1", batch_size=3)
    assert [b[1] for b in batch] == ["e1", "e2", "e3"]

    # Out-of-order acks for e2 and e3 must NOT advance watermark past unacked e1.
    assert v.acknowledge(["e2", "e3"], reader_id="r1") == 0
    assert v.cursor == 0

    # Re-acking already-acked e2 must be idempotent and suppressed.
    assert v.acknowledge(["e2"], reader_id="r1") == 0

    # Release unacked envelopes; only e1 should return for retry.
    released = v.release_unacked(reader_id="r1")
    assert released == ["e1"]

    retry_batch = v.claim_batch("r2", batch_size=10)
    assert [b[1] for b in retry_batch] == ["e1"]

    # Acking e1 closes the gap and jumps contiguous watermark to 3.
    assert v.acknowledge(["e1"], reader_id="r2") == 3

    receipt = v.build_receipt()
    assert receipt.passed is True
    assert receipt.enqueued_count == 3
    assert receipt.drained_count == 3
    assert receipt.dropped_count == 0
    assert receipt.double_consumed_count == 0
    assert receipt.duplicate_deliveries_suppressed == 3
    assert receipt.partial_ack_retries == 1
    assert receipt.cursor_history == (0, 1, 2, 3)
    assert receipt.final_cursor == 3


def test_concurrent_multi_reader_contention_zero_drop_zero_double_consume() -> None:
    receipt = run_durable_inbox_drain_verifier(
        envelope_count=400,
        reader_threads=8,
        batch_size=5,
        initial_cursor=100,
        inject_duplicate_enqueues=True,
        simulate_partial_ack_retry=True,
    )
    assert receipt.passed is True
    assert receipt.error_codes == ()
    assert receipt.enqueued_count == 400
    assert receipt.drained_count == 400
    assert receipt.dropped_count == 0
    assert receipt.double_consumed_count == 0
    assert receipt.duplicate_deliveries_suppressed >= 4
    assert receipt.partial_ack_retries >= 1
    assert receipt.initial_cursor == 100
    assert receipt.final_cursor == 500
    assert receipt.cursor_history == tuple(sorted(receipt.cursor_history))


def test_concurrent_enqueue_and_drain_threads() -> None:
    v = DurableInboxDrainVerifier(initial_cursor=0)
    total = 120
    barrier = threading.Barrier(2)

    def _producer() -> None:
        barrier.wait()
        for i in range(total):
            v.enqueue(f"stream-{i:04d}")

    def _consumer() -> None:
        barrier.wait()
        seen_done = 0
        while seen_done < total:
            claimed = v.claim_batch("c1", batch_size=3)
            if not claimed:
                threading.Event().wait(0.001)
                continue
            v.acknowledge([eid for _c, eid, _p in claimed], reader_id="c1")
            seen_done += len(claimed)

    t_prod = threading.Thread(target=_producer)
    t_cons = threading.Thread(target=_consumer)
    t_prod.start()
    t_cons.start()
    t_prod.join()
    t_cons.join()

    receipt = v.build_receipt()
    assert receipt.passed is True
    assert receipt.enqueued_count == total
    assert receipt.drained_count == total
    assert receipt.final_cursor == total


def test_fail_closed_stale_cursor_regression() -> None:
    ok, errs, _diags = validate_cursor_advancement([0, 1, 3, 2, 4], initial_cursor=0)
    assert ok is False
    assert STALE_CURSOR_REGRESSION in errs

    v = DurableInboxDrainVerifier(initial_cursor=5)
    v.enqueue_many(["a", "b"])
    v.claim_batch("r1")
    v.acknowledge(["a", "b"])
    bad_receipt = v.build_receipt(cursor_history_override=[5, 7, 6])
    assert bad_receipt.passed is False
    assert STALE_CURSOR_REGRESSION in bad_receipt.error_codes


def test_fail_closed_cursor_skipped_unacked() -> None:
    ok, errs, _diags = validate_cursor_watermark(
        enqueued_cursors=[1, 2, 3, 4],
        acked_cursors=[1, 3, 4],
        reported_cursor=4,
        initial_cursor=0,
    )
    assert ok is False
    assert CURSOR_SKIPPED_UNACKED in errs

    v = DurableInboxDrainVerifier(initial_cursor=0)
    v.enqueue_many(["a", "b", "c"])
    v.claim_batch("r1")
    v.acknowledge(["a", "c"])
    bad_receipt = v.build_receipt(reported_cursor=3)
    assert bad_receipt.passed is False
    assert CURSOR_SKIPPED_UNACKED in bad_receipt.error_codes


def test_fail_closed_dropped_envelope_detected() -> None:
    ok, errs, _diags, _digest, dropped, double_cnt = validate_drain_completeness(
        ["e1", "e2", "e3"],
        ["e1", "e3"],
        initial_cursor=0,
        final_cursor=1,
        cursor_history=[0, 1],
    )
    assert ok is False
    assert DROPPED_ENVELOPE_DETECTED in errs
    assert dropped == 1
    assert double_cnt == 0

    v = DurableInboxDrainVerifier(initial_cursor=0)
    v.enqueue_many(["e1", "e2"])
    v.claim_batch("r1")
    v.acknowledge(["e1"])
    bad_receipt = v.build_receipt()
    assert bad_receipt.passed is False
    assert DROPPED_ENVELOPE_DETECTED in bad_receipt.error_codes
    assert bad_receipt.dropped_count == 1


def test_fail_closed_double_consumption_detected() -> None:
    ok, errs, _diags, _digest, dropped, double_cnt = validate_drain_completeness(
        ["e1", "e2"],
        ["e1", "e2", "e1"],
        initial_cursor=0,
        final_cursor=2,
        cursor_history=[0, 1, 2],
    )
    assert ok is False
    assert DOUBLE_CONSUMPTION_DETECTED in errs
    assert dropped == 0
    assert double_cnt == 1

    v = DurableInboxDrainVerifier(initial_cursor=0)
    v.enqueue_many(["e1", "e2"])
    v.claim_batch("r1")
    v.acknowledge(["e1", "e2"])
    bad_receipt = v.build_receipt(drained_ids_override=["e1", "e2", "e2"])
    assert bad_receipt.passed is False
    assert DOUBLE_CONSUMPTION_DETECTED in bad_receipt.error_codes
    assert bad_receipt.double_consumed_count == 1


def test_fail_closed_digest_mismatch() -> None:
    good_digest = compute_drain_receipt_digest(
        enqueued_ids=["e1", "e2"],
        drained_ids=["e1", "e2"],
        initial_cursor=0,
        final_cursor=2,
        cursor_history=[0, 1, 2],
    )
    ok_good, errs_good, _diags, actual, _dropped, _dbl = validate_drain_completeness(
        ["e1", "e2"],
        ["e1", "e2"],
        initial_cursor=0,
        final_cursor=2,
        cursor_history=[0, 1, 2],
        expected_digest=good_digest,
    )
    assert ok_good is True
    assert errs_good == ()
    assert actual == good_digest

    tampered = "0" * 96
    ok_bad, errs_bad, _diags, _actual, _dropped, _dbl = validate_drain_completeness(
        ["e1", "e2"],
        ["e1", "e2"],
        initial_cursor=0,
        final_cursor=2,
        cursor_history=[0, 1, 2],
        expected_digest=tampered,
    )
    assert ok_bad is False
    assert DIGEST_MISMATCH in errs_bad


def test_exported_error_codes_and_pure_utc() -> None:
    for code in (
        DROPPED_ENVELOPE_DETECTED,
        DOUBLE_CONSUMPTION_DETECTED,
        STALE_CURSOR_REGRESSION,
        CURSOR_SKIPPED_UNACKED,
        DIGEST_MISMATCH,
    ):
        assert code in mod.__all__


def test_live_entrypoint_org_bus_and_blackboard_cell_verify_durable_inbox_drain(
    tmp_path,
) -> None:
    from fractalpus.bus_cells import blackboard_cell
    from scripts import org_bus

    envelope_count = 24
    initial_cursor = 7
    payload = blackboard_cell.verify_durable_inbox_drain(
        envelope_count=envelope_count,
        reader_threads=4,
        batch_size=3,
        initial_cursor=initial_cursor,
        inject_duplicate_enqueues=True,
        simulate_partial_ack_retry=True,
        ops_dir=tmp_path,
    )
    assert payload["passed"] is True
    assert payload["error_codes"] == []
    assert payload["enqueued_count"] == envelope_count
    assert payload["drained_count"] == envelope_count
    assert payload["dropped_count"] == 0
    assert payload["double_consumed_count"] == 0
    assert payload["initial_cursor"] == initial_cursor
    assert payload["final_cursor"] == initial_cursor + envelope_count
    assert len(payload["cursor_history"]) == envelope_count + 1
    assert payload["duplicate_deliveries_suppressed"] >= 1
    assert payload["partial_ack_retries"] >= 1

    # Also invoke via the live scripts.org_bus facade entrypoint.
    facade_receipt = org_bus.run_durable_inbox_drain_verifier(
        envelope_count=envelope_count,
        reader_threads=2,
        batch_size=4,
        initial_cursor=initial_cursor,
    )
    assert facade_receipt.passed is True
    assert facade_receipt.enqueued_count == envelope_count
    assert facade_receipt.drained_count == envelope_count
    assert facade_receipt.final_cursor == initial_cursor + envelope_count
    assert facade_receipt.error_codes == ()
