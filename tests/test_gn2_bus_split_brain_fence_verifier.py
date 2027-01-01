"""Adversarial chaos tests for GN-2 (#9170) split-brain & stale-lease fencing verifier."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path

import pytest

from fractalpus.bus_cells.split_brain_fence_verifier import (
    INBOX_CLOBBER_REJECTED,
    INBOX_DELIVERED,
    INBOX_DUPLICATE_NOOP,
    PQC_LEGACY_ALG_REJECTED,
    ROTATION_SEQ_REGRESSED,
    STALE_LEADER_FENCED,
    FencedBusLedger,
    verify_split_brain_fencing_chaos,
)


def test_stale_shift_n_writes_fenced_after_rebind(tmp_path: Path) -> None:
    ledger = FencedBusLedger(tmp_path / "bus.sqlite")
    assert ledger.init_lease(role_key="coord", lease_cid="shift-n", rotation_seq=1)["ok"]
    assert ledger.rebind_lease(role_key="coord", new_leader_cid="shift-n1", new_rotation_seq=2)["ok"]

    stale = ledger.try_fenced_write(
        role_key="coord",
        attempted_cid="shift-n",
        attempted_rotation_seq=1,
        payload={"msg": "stale"},
    )
    assert not stale.ok
    assert stale.error_code == STALE_LEADER_FENCED

    fresh = ledger.try_fenced_write(
        role_key="coord",
        attempted_cid="shift-n1",
        attempted_rotation_seq=2,
        payload={"msg": "fresh"},
    )
    assert fresh.ok
    assert ledger.count_active_holders("coord") == 1
    active = ledger.active_lease("coord")
    assert active is not None
    assert active["lease_cid"] == "shift-n1"
    assert active["rotation_seq"] == 2

    leases = ledger.list_leases("coord")
    assert len(leases) == 2
    assert leases[0]["status"] == "retired"
    assert leases[1]["status"] == "active"


def test_out_of_order_and_regressed_rotation_seq_rejected(tmp_path: Path) -> None:
    ledger = FencedBusLedger(tmp_path / "bus.sqlite")
    assert ledger.init_lease(role_key="coord", lease_cid="cid-1", rotation_seq=5)["ok"]

    equal = ledger.rebind_lease(role_key="coord", new_leader_cid="cid-2", new_rotation_seq=5)
    assert not equal["ok"]
    assert equal["error_code"] == ROTATION_SEQ_REGRESSED

    regressed = ledger.rebind_lease(role_key="coord", new_leader_cid="cid-2", new_rotation_seq=3)
    assert not regressed["ok"]
    assert regressed["error_code"] == ROTATION_SEQ_REGRESSED
    assert ledger.count_active_holders("coord") == 1


@pytest.mark.parametrize("legacy_alg", ["ed25519", "rsa", "ecdsa", "unknown-alg"])
def test_legacy_non_pqc_algorithms_rejected_fail_closed(tmp_path: Path, legacy_alg: str) -> None:
    ledger = FencedBusLedger(tmp_path / "bus.sqlite")
    rebind = ledger.rebind_lease(
        role_key="coord",
        new_leader_cid="cid-1",
        new_rotation_seq=1,
        signature_alg=legacy_alg,
    )
    assert not rebind["ok"]
    assert rebind["error_code"] == PQC_LEGACY_ALG_REJECTED

    assert ledger.init_lease(role_key="coord", lease_cid="cid-ok", rotation_seq=1)["ok"]
    write = ledger.try_fenced_write(
        role_key="coord",
        attempted_cid="cid-ok",
        attempted_rotation_seq=1,
        payload={"a": 1},
        signature_alg=legacy_alg,
    )
    assert not write.ok
    assert write.error_code == PQC_LEGACY_ALG_REJECTED

    inbox = ledger.deliver_inbox_message(
        message_id="m-legacy",
        role_key="coord",
        sender_cid="cid-ok",
        sender_rotation_seq=1,
        recipient_role="coord",
        payload={"a": 1},
        signature_alg=legacy_alg,
    )
    assert not inbox.ok
    assert inbox.error_code == PQC_LEGACY_ALG_REJECTED


def test_inbox_idempotency_clobber_rejection_and_zero_drop(tmp_path: Path) -> None:
    ledger = FencedBusLedger(tmp_path / "bus.sqlite")
    assert ledger.init_lease(role_key="coord", lease_cid="cid-1", rotation_seq=1)["ok"]

    first = ledger.deliver_inbox_message(
        message_id="m-1",
        role_key="coord",
        sender_cid="cid-1",
        sender_rotation_seq=1,
        recipient_role="worker",
        payload={"k": "v1"},
        partition_tag="partition-a",
    )
    assert first.ok
    assert first.status == INBOX_DELIVERED

    dup = ledger.deliver_inbox_message(
        message_id="m-1",
        role_key="coord",
        sender_cid="cid-1",
        sender_rotation_seq=1,
        recipient_role="worker",
        payload={"k": "v1"},
        partition_tag="partition-b",
    )
    assert dup.ok
    assert dup.status == INBOX_DUPLICATE_NOOP

    clobber = ledger.deliver_inbox_message(
        message_id="m-1",
        role_key="coord",
        sender_cid="cid-1",
        sender_rotation_seq=1,
        recipient_role="worker",
        payload={"k": "tampered"},
        partition_tag="partition-b",
    )
    assert not clobber.ok
    assert clobber.error_code == INBOX_CLOBBER_REJECTED

    messages = ledger.fetch_inbox_messages("worker")
    assert len(messages) == 1
    assert messages[0]["payload"] == {"k": "v1"}


def test_concurrent_rebind_and_fencing_chaos_receipt(tmp_path: Path) -> None:
    result = verify_split_brain_fencing_chaos(
        role_key="l1-gn2",
        shift_n_cid="cid-shift-n",
        shift_n1_cid="cid-shift-n1",
        initial_rotation_seq=10,
        stale_write_threads=6,
        authorized_write_threads=6,
        inbox_message_count=12,
        db_path=tmp_path / "chaos.sqlite",
    )
    assert result.ok
    assert result.error_code == ""
    assert result.stale_writes_attempted == 6
    assert result.stale_writes_fenced == 6
    assert result.authorized_writes_succeeded == 6
    assert result.split_brain_windows == 0
    assert result.regressed_rebind_rejected
    assert result.legacy_alg_rejected
    assert result.inbox_expected == 12
    assert result.inbox_delivered == 12
    assert result.inbox_dropped == 0
    assert result.inbox_clobbers_rejected == 1
    assert len(result.digest_sha384) == hashlib.sha384().digest_size * 2

    # Verify concurrent rebind attempts yield exactly 1 winner per rotation_seq
    ledger = FencedBusLedger(tmp_path / "race.sqlite")
    assert ledger.init_lease(role_key="race", lease_cid="cid-0", rotation_seq=1)["ok"]
    barrier = threading.Barrier(4)
    outcomes: list[bool] = []
    lock = threading.Lock()

    def _compete(idx: int) -> None:
        barrier.wait()
        res = ledger.rebind_lease(
            role_key="race",
            new_leader_cid=f"cid-{idx}",
            new_rotation_seq=2,
        )
        with lock:
            outcomes.append(bool(res["ok"]))

    threads = [threading.Thread(target=_compete, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 3
    assert ledger.count_active_holders("race") == 1


def test_org_bus_and_bus_cells_live_entrypoint_dispatch(tmp_path: Path) -> None:
    """Verify split_brain_fence_verifier is reachable and functional via live org_bus/bus_cells."""
    from fractalpus import bus_cells
    from scripts import org_bus

    assert "split_brain_fence_verifier" in bus_cells.discover_cell_names()
    assert org_bus.FencedBusLedger is FencedBusLedger
    assert bus_cells.resolve_symbol("verify_split_brain_fencing_chaos") is verify_split_brain_fencing_chaos

    result = org_bus.verify_split_brain_fencing_chaos(
        role_key="l1-gn2-entrypoint",
        shift_n_cid="cid-ep-n",
        shift_n1_cid="cid-ep-n1",
        initial_rotation_seq=20,
        stale_write_threads=2,
        authorized_write_threads=2,
        inbox_message_count=4,
        db_path=tmp_path / "ep_chaos.sqlite",
    )
    assert result.ok
    assert result.error_code == ""
    assert result.stale_writes_fenced == 2
    assert result.authorized_writes_succeeded == 2
    assert result.split_brain_windows == 0
    assert result.regressed_rebind_rejected
    assert result.legacy_alg_rejected
    assert result.inbox_expected == 4
    assert result.inbox_delivered == 4
    assert result.inbox_dropped == 0
    assert len(result.digest_sha384) == hashlib.sha384().digest_size * 2
