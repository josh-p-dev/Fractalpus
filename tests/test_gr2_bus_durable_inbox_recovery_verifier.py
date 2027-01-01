"""Behavioral and adversarial tests for GR-2 durable-inbox burst ordering & crash-recovery verifier."""
from __future__ import annotations

import hashlib
import json
import pathlib

from fractalpus.bus_cells import durable_inbox_cell
from fractalpus.bus_cells.durable_inbox_recovery_verifier import (
    DIGEST_MISMATCH,
    DUPLICATE_DELIVERY_DETECTED,
    MESSAGE_LOSS_DETECTED,
    ORDER_VIOLATION_DETECTED,
    DurableInboxRecoveryReceipt,
    compute_delivery_order_digest,
    inject_crash_fault_artifacts,
    run_durable_inbox_recovery_verifier,
    verify_delivery_order_and_digest,
)


def test_clean_burst_delivery_preserves_fifo_and_zero_loss(tmp_path: pathlib.Path) -> None:
    receipt = run_durable_inbox_recovery_verifier(
        inbox_dir=tmp_path / "inbox_clean",
        conversation_id="gr2-clean",
        sender_threads=6,
        messages_per_sender=10,
        inject_crash_faults=False,
        replay_duplicates=0,
    )
    assert isinstance(receipt, DurableInboxRecoveryReceipt)
    assert receipt.passed is True
    assert receipt.expected_messages == 60
    assert receipt.delivered_messages == 60
    assert receipt.missing_count == 0
    assert receipt.duplicate_count == 0
    assert receipt.order_violations == 0
    assert receipt.error_codes == ()
    assert receipt.delivery_digest
    assert bytes.fromhex(receipt.delivery_digest)
    assert receipt.delivery_digest == receipt.delivery_digest.lower()
    as_dict = receipt.to_dict()
    assert as_dict["passed"] is True
    assert as_dict["delivery_digest"] == receipt.delivery_digest


def test_crash_fault_injection_zero_impact_on_valid_messages(tmp_path: pathlib.Path) -> None:
    inbox = tmp_path / "inbox_crash"
    receipt = run_durable_inbox_recovery_verifier(
        inbox_dir=inbox,
        conversation_id="gr2-crash",
        sender_threads=4,
        messages_per_sender=8,
        inject_crash_faults=True,
        replay_duplicates=0,
    )
    assert receipt.passed is True
    assert receipt.crash_artifacts_injected == 4
    assert receipt.delivered_messages == 32
    assert receipt.missing_count == 0
    assert receipt.duplicate_count == 0
    assert receipt.order_violations == 0

    # Extra manual fault injection check on a fresh inbox
    fresh = tmp_path / "inbox_manual"
    durable_inbox_cell.write_durable_inbox_sentinel(
        "manual-cid",
        "valid-1",
        error="e404",
        inbox_dir=fresh,
        message_id="m1",
    )
    durable_inbox_cell.write_durable_inbox_sentinel(
        "manual-cid",
        "valid-2",
        error="e404",
        inbox_dir=fresh,
        message_id="m2",
    )
    assert inject_crash_fault_artifacts(fresh, "manual-cid") == 4
    delivered = durable_inbox_cell.consume_durable_inbox("manual-cid", inbox_dir=fresh)
    assert [e["message_id"] for e in delivered] == ["m1", "m2"]


def test_idempotent_replay_deduplication(tmp_path: pathlib.Path) -> None:
    receipt = run_durable_inbox_recovery_verifier(
        inbox_dir=tmp_path / "inbox_replay",
        conversation_id="gr2-replay",
        sender_threads=3,
        messages_per_sender=5,
        inject_crash_faults=False,
        replay_duplicates=4,
    )
    assert receipt.passed is True
    assert receipt.expected_messages == 15
    assert receipt.delivered_messages == 15
    assert receipt.replays_attempted == 8
    assert receipt.replays_suppressed == 8
    assert receipt.duplicate_count == 0
    assert receipt.missing_count == 0
    assert receipt.order_violations == 0


def test_verify_delivery_order_and_digest_fail_closed() -> None:
    expected = ["m0", "m1", "m2", "m3"]
    digest = compute_delivery_order_digest(expected)
    expected_digest = hashlib.sha384(
        json.dumps(expected, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()
    assert digest == expected_digest
    assert digest == compute_delivery_order_digest(list(expected))
    assert digest != compute_delivery_order_digest(list(reversed(expected)))

    ok, codes, diags, actual = verify_delivery_order_and_digest(
        expected, expected, expected_digest=digest
    )
    assert ok is True
    assert codes == ()
    assert diags == ()
    assert actual == digest

    # Missing message
    ok, codes, _, _ = verify_delivery_order_and_digest(expected, ["m0", "m1", "m3"])
    assert ok is False
    assert MESSAGE_LOSS_DETECTED in codes

    # Duplicate delivery
    ok, codes, _, _ = verify_delivery_order_and_digest(
        expected, ["m0", "m1", "m1", "m2", "m3"]
    )
    assert ok is False
    assert DUPLICATE_DELIVERY_DETECTED in codes

    # Order inversion
    ok, codes, _, _ = verify_delivery_order_and_digest(expected, ["m0", "m2", "m1", "m3"])
    assert ok is False
    assert ORDER_VIOLATION_DETECTED in codes

    # Digest mismatch
    ok, codes, _, _ = verify_delivery_order_and_digest(
        expected, expected, expected_digest="0" * 96
    )
    assert ok is False
    assert DIGEST_MISMATCH in codes


def test_durable_inbox_cell_verify_entrypoint(tmp_path: pathlib.Path) -> None:
    receipt = durable_inbox_cell.verify_durable_inbox_crash_recovery(
        inbox_dir=tmp_path / "inbox_e2e",
        conversation_id="gr2-e2e",
        sender_threads=4,
        messages_per_sender=6,
        inject_crash_faults=True,
        replay_duplicates=3,
        ops_dir=tmp_path / ".ops",
    )
    assert receipt.passed is True
    assert receipt.expected_messages == 24
    assert receipt.delivered_messages == 24
    assert receipt.crash_artifacts_injected == 4
    assert receipt.replays_suppressed == 6
    assert receipt.error_codes == ()
