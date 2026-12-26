"""Behavioral tests for idempotent EXPIRED reservation settlement in BudgetLedger.

Covers M2-D:
1. Reaped EXPIRED long-lived shift retirement via real budget_finalize_launch()
   with zero ReservationStateError and zero degraded-organ warnings.
2. Un-reaped past-TTL commit(), commit_scopes(), settle_reservation(),
   settle_expired(), LeaseContext.commit(..., allow_expired=...), and
   module-level fractalpus.budget helpers.
3. Sequential idempotency, conflicting actual_usd rejection, and 16-thread
   concurrent settlement with exact SQLite Decimal conservation invariants.
4. Strict cap enforcement (single and atomic multi-scope rollback) and
   fail-closed state-machine checks.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import sqlite3
import threading
import time
from typing import Any

import pytest

import fractalpus.budget as budget_pkg
from fractalpus.budget import (
    BudgetLedger,
    CommitReceipt,
    InsufficientBudgetError,
    ReservationStateError,
    settle_expired,
    settle_reservation,
)
from fractalpus.bus_cells import budget_circuit_cell


def _read_reservation_row(db_path: Any, reservation_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        assert row is not None, f"Missing reservation row for {reservation_id!r}"
        return row
    finally:
        conn.close()


def _read_window_spend_decimal(db_path: Any, scope_key: str, window_id: str) -> Decimal:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT spent_usd FROM window_spend WHERE scope_key = ? AND window_id = ?",
            (scope_key, window_id),
        ).fetchone()
        return Decimal("0") if row is None else Decimal(row["spent_usd"])
    finally:
        conn.close()


def _assert_decimal_conservation(
    ledger: BudgetLedger,
    db_path: Any,
    scope_key: str,
    window_id: str,
    *,
    now: float | None = None,
) -> None:
    """Verify exact Decimal conservation between reservations, window_spend, and snapshot."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT state, estimated_usd, actual_usd FROM reservations "
            "WHERE scope_key = ? AND window_id = ?",
            (scope_key, window_id),
        ).fetchall()
    finally:
        conn.close()

    committed_sum = sum(
        (Decimal(r["actual_usd"]) for r in rows if r["state"] == "COMMITTED"),
        Decimal("0"),
    )
    active_reserved_sum = sum(
        (Decimal(r["estimated_usd"]) for r in rows if r["state"] == "RESERVED"),
        Decimal("0"),
    )
    window_spent = _read_window_spend_decimal(db_path, scope_key, window_id)
    assert window_spent == committed_sum, (
        f"window_spend={window_spent} != sum(COMMITTED actual_usd)={committed_sum}"
    )

    snap = ledger.snapshot(scope_key, now=now)
    assert Decimal(str(snap.spent_usd)) == window_spent
    assert Decimal(str(snap.active_reserved_usd)) == active_reserved_sum
    expected_available = max(
        0.0,
        float(Decimal(str(snap.cap_usd)) - window_spent - active_reserved_sum),
    )
    assert snap.available_usd == pytest.approx(expected_available, abs=1e-12)


class TestReapedExpiredFinalize:
    """Scenario 1: Reaped EXPIRED reservation retired via real budget_finalize_launch()."""

    def test_reaped_expired_finalize_zero_and_nonzero_no_degraded_warnings(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_path = tmp_path / "budget.db"
        degraded_calls: list[dict[str, Any]] = []

        def _spy_degraded(organ: str, exc: BaseException, **kwargs: Any) -> None:
            degraded_calls.append({"organ": organ, "exc": exc, "kwargs": kwargs})

        monkeypatch.setattr(budget_circuit_cell, "record_degraded_organ", _spy_degraded)

        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            t0 = time.time() - 60.0
            h_zero = ledger.reserve(
                "shift-long-zero",
                "org_bus",
                estimated_usd=0.25,
                lease_ttl_s=1.0,
                now=t0,
            )
            h_nonzero = ledger.reserve(
                "shift-long-nonzero",
                "org_bus",
                estimated_usd=0.40,
                lease_ttl_s=1.0,
                now=t0,
            )

            reaped = ledger.reap_expired("org_bus", now=t0 + 2.0)
            assert reaped == 2

            for h in (h_zero, h_nonzero):
                row = _read_reservation_row(db_path, h.reservation_id)
                assert row["state"] == "EXPIRED"
                assert row["expired_at"] is not None

            # Finalize expired reservation with actual_usd=0.0
            r_zero = budget_circuit_cell.budget_finalize_launch(
                ledger, h_zero, ok=True, actual_usd=0.0
            )
            assert isinstance(r_zero, dict)
            assert r_zero["action"] == "commit"
            assert r_zero["reservation_id"] == h_zero.reservation_id
            assert r_zero["actual_usd"] == 0.0
            assert r_zero["refund_usd"] == pytest.approx(0.25)
            assert r_zero["overage_usd"] == 0.0
            assert r_zero["spent_usd_after"] == 0.0

            # Finalize expired reservation with non-zero actual_usd > est (overage)
            r_nonzero = budget_circuit_cell.budget_finalize_launch(
                ledger, h_nonzero, ok=True, actual_usd=0.55
            )
            assert isinstance(r_nonzero, dict)
            assert r_nonzero["action"] == "commit"
            assert r_nonzero["reservation_id"] == h_nonzero.reservation_id
            assert r_nonzero["actual_usd"] == pytest.approx(0.55)
            assert r_nonzero["overage_usd"] == pytest.approx(0.15)
            assert r_nonzero["refund_usd"] == 0.0
            assert r_nonzero["spent_usd_after"] == pytest.approx(0.55)

            assert degraded_calls == [], f"Unexpected degraded organ warnings: {degraded_calls}"

            row_zero = _read_reservation_row(db_path, h_zero.reservation_id)
            assert row_zero["state"] == "COMMITTED"
            assert row_zero["expired_at"] is not None
            assert row_zero["committed_at"] is not None
            assert Decimal(row_zero["refund_usd"]) == Decimal("0.25")
            assert Decimal(row_zero["overage_usd"]) == Decimal("0")

            row_nonzero = _read_reservation_row(db_path, h_nonzero.reservation_id)
            assert row_nonzero["state"] == "COMMITTED"
            assert row_nonzero["expired_at"] is not None
            assert row_nonzero["committed_at"] is not None
            assert Decimal(row_nonzero["overage_usd"]) == Decimal("0.15")
            assert Decimal(row_nonzero["refund_usd"]) == Decimal("0")

            _assert_decimal_conservation(ledger, db_path, "org_bus", h_zero.window_id)


class TestUnreapedPastTtlAndHelpers:
    """Scenario 2: Un-reaped past-TTL commit/commit_scopes + settle helpers + LeaseContext."""

    def test_unreaped_past_ttl_commit_and_commit_scopes(self, tmp_path: Any) -> None:
        db_path = tmp_path / "budget_unreaped.db"
        with BudgetLedger(db_path, default_cap_usd=5.0) as ledger:
            t0 = 1_700_000_000.0
            t_after = t0 + 120.0

            # Single commit past TTL without calling reap_expired()
            h_single = ledger.reserve(
                "agent-single",
                "scope_single",
                estimated_usd=0.30,
                lease_ttl_s=1.0,
                now=t0,
            )
            receipt = ledger.commit(h_single.reservation_id, 0.12, now=t_after)
            assert isinstance(receipt, CommitReceipt)
            assert receipt.actual_usd == pytest.approx(0.12)
            assert receipt.refund_usd == pytest.approx(0.18)
            assert receipt.overage_usd == 0.0
            assert receipt.spent_usd_after == pytest.approx(0.12)

            row_s = _read_reservation_row(db_path, h_single.reservation_id)
            assert row_s["state"] == "COMMITTED"
            assert row_s["expired_at"] == pytest.approx(t_after)
            assert Decimal(row_s["refund_usd"]) == Decimal("0.18")
            assert Decimal(row_s["overage_usd"]) == Decimal("0")
            _assert_decimal_conservation(ledger, db_path, "scope_single", h_single.window_id, now=t_after)

            # Multi-scope commit_scopes past TTL without calling reap_expired()
            handles = ledger.reserve_scopes(
                "agent-multi",
                ["scope_a", "scope_b"],
                estimated_usd=0.20,
                lease_ttl_s=1.0,
                now=t0,
            )
            receipts = ledger.commit_scopes(handles, 0.35, now=t_after)
            assert len(receipts) == 2
            for h, rc in zip(handles, receipts, strict=True):
                assert rc.reservation_id == h.reservation_id
                assert rc.overage_usd == pytest.approx(0.15)
                assert rc.refund_usd == 0.0
                row_m = _read_reservation_row(db_path, h.reservation_id)
                assert row_m["state"] == "COMMITTED"
                assert row_m["expired_at"] == pytest.approx(t_after)
                assert Decimal(row_m["overage_usd"]) == Decimal("0.15")
                assert Decimal(row_m["refund_usd"]) == Decimal("0")
                _assert_decimal_conservation(ledger, db_path, h.scope_key, h.window_id, now=t_after)

    def test_settle_methods_module_exports_and_lease_context(self, tmp_path: Any) -> None:
        assert "settle_reservation" in budget_pkg.__all__
        assert "settle_expired" in budget_pkg.__all__

        db_path = tmp_path / "budget_helpers.db"
        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            t0 = 1_700_000_000.0
            t_after = t0 + 10.0

            h1 = ledger.reserve("a1", "helpers", 0.50, lease_ttl_s=1.0, now=t0)
            rc1 = ledger.settle_reservation(h1.reservation_id, 0.25, now=t_after)
            assert rc1.actual_usd == pytest.approx(0.25)
            assert rc1.refund_usd == pytest.approx(0.25)

            h2 = ledger.reserve("a2", "helpers", 0.50, lease_ttl_s=1.0, now=t0)
            ledger.reap_expired("helpers", now=t_after)
            rc2 = ledger.settle_expired(h2.reservation_id, 0.75, now=t_after)
            assert rc2.actual_usd == pytest.approx(0.75)
            assert rc2.overage_usd == pytest.approx(0.25)

            h3 = ledger.reserve("a3", "helpers", 0.20, lease_ttl_s=1.0, now=t0)
            rc3 = settle_reservation(ledger, h3.reservation_id, 0.20, now=t_after)
            assert rc3.actual_usd == pytest.approx(0.20)

            h4 = ledger.reserve("a4", "helpers", 0.30, lease_ttl_s=1.0, now=t0)
            ledger.reap_expired("helpers", now=t_after)
            rc4 = settle_expired(ledger, h4.reservation_id, 0.10, now=t_after)
            assert rc4.actual_usd == pytest.approx(0.10)
            assert rc4.refund_usd == pytest.approx(0.20)

            # LeaseContext.commit(..., allow_expired=True) on expired reservation
            h5 = ledger.reserve("a5", "helpers", 0.40, lease_ttl_s=0.05, now=time.time() - 5.0)
            ledger.reap_expired("helpers")
            ctx_allow = budget_pkg.LeaseContext(ledger, h5)
            rc5 = ctx_allow.commit(0.15, allow_expired=True)
            assert rc5.actual_usd == pytest.approx(0.15)
            assert rc5.refund_usd == pytest.approx(0.25)

            # LeaseContext.commit(..., allow_expired=False) fails closed on expired
            h6 = ledger.reserve("a6", "helpers", 0.40, lease_ttl_s=0.05, now=time.time() - 5.0)
            ledger.reap_expired("helpers")
            ctx_deny = budget_pkg.LeaseContext(ledger, h6)
            with pytest.raises(ReservationStateError):
                ctx_deny.commit(0.15, allow_expired=False)

            _assert_decimal_conservation(ledger, db_path, "helpers", h1.window_id, now=t_after)


class TestIdempotencyAndConcurrency:
    """Scenario 3: Idempotency, conflicting actual_usd rejection, and 16-thread race."""

    def test_sequential_double_commit_idempotent_and_conflict_rejected(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_path = tmp_path / "budget_idemp.db"
        degraded_calls: list[Any] = []
        monkeypatch.setattr(
            budget_circuit_cell,
            "record_degraded_organ",
            lambda *a, **kw: degraded_calls.append((a, kw)),
        )

        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            t0 = time.time() - 30.0
            h = ledger.reserve("agent-idemp", "idemp", 0.50, lease_ttl_s=1.0, now=t0)
            ledger.reap_expired("idemp", now=t0 + 2.0)

            rc1 = ledger.commit(h.reservation_id, 0.33, now=t0 + 3.0)
            rc2 = ledger.commit(h.reservation_id, 0.33, now=t0 + 4.0)
            assert rc1 == rc2
            assert _read_window_spend_decimal(db_path, "idemp", h.window_id) == Decimal("0.33")

            # Double finalize via budget_finalize_launch returns idempotent receipt, no warnings
            fin = budget_circuit_cell.budget_finalize_launch(ledger, h, ok=True, actual_usd=0.33)
            assert isinstance(fin, dict)
            assert fin["action"] == "commit"
            assert fin["spent_usd_after"] == pytest.approx(0.33)
            assert degraded_calls == []

            # Conflicting second commit with different actual_usd raises ReservationStateError
            with pytest.raises(ReservationStateError):
                ledger.commit(h.reservation_id, 0.44, now=t0 + 5.0)

            assert _read_window_spend_decimal(db_path, "idemp", h.window_id) == Decimal("0.33")
            _assert_decimal_conservation(ledger, db_path, "idemp", h.window_id)

    def test_multithreaded_16_threads_same_expired_and_mixed_reservations(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        db_path = tmp_path / "budget_race.db"
        degraded_calls: list[Any] = []
        monkeypatch.setattr(
            budget_circuit_cell,
            "record_degraded_organ",
            lambda *a, **kw: degraded_calls.append((a, kw)),
        )

        with BudgetLedger(db_path, default_cap_usd=100.0) as ledger:
            now_ts = time.time()
            # Shared EXPIRED reservation raced by 16 threads
            shared_expired = ledger.reserve(
                "shared-expired",
                "race",
                estimated_usd=0.50,
                lease_ttl_s=1.0,
                now=now_ts - 60.0,
            )
            ledger.reap_expired("race", now=now_ts - 30.0)

            # Mix of active, expired, and rolled-back reservations
            active_handles = [
                ledger.reserve(f"active-{i}", "race", 0.25, lease_ttl_s=600.0, now=now_ts)
                for i in range(4)
            ]
            unreaped_expired_handles = [
                ledger.reserve(f"unreaped-{i}", "race", 0.30, lease_ttl_s=1.0, now=now_ts - 60.0)
                for i in range(4)
            ]
            rolled_back_handles = [
                ledger.reserve(f"rb-{i}", "race", 0.20, lease_ttl_s=600.0, now=now_ts)
                for i in range(4)
            ]
            for h in rolled_back_handles:
                assert ledger.rollback(h.reservation_id, reason="cancelled") is True

            # Leave 2 active reservations uncommitted to verify active_reserved conservation
            still_reserved = [
                ledger.reserve(f"open-{i}", "race", 0.15, lease_ttl_s=600.0, now=now_ts)
                for i in range(2)
            ]
            assert len(still_reserved) == 2

            n_threads = 16
            barrier = threading.Barrier(n_threads)
            errors: list[BaseException] = []
            errors_lock = threading.Lock()
            receipts: list[CommitReceipt] = []
            receipts_lock = threading.Lock()

            def _worker(tid: int) -> None:
                try:
                    barrier.wait(timeout=10.0)
                    # Every thread races on the same reaped EXPIRED reservation
                    if tid % 2 == 0:
                        rc = ledger.commit(shared_expired.reservation_id, 0.42)
                        with receipts_lock:
                            receipts.append(rc)
                    else:
                        fin = budget_circuit_cell.budget_finalize_launch(
                            ledger, shared_expired, ok=True, actual_usd=0.42
                        )
                        assert isinstance(fin, dict)
                        assert fin["action"] == "commit"
                        assert fin["actual_usd"] == pytest.approx(0.42)

                    # Each group also settles active / un-reaped expired reservations
                    ah = active_handles[tid % len(active_handles)]
                    ledger.commit(ah.reservation_id, 0.20)

                    uh = unreaped_expired_handles[tid % len(unreaped_expired_handles)]
                    ledger.commit(uh.reservation_id, 0.10)

                    # Rolled-back reservation must always fail closed
                    rbh = rolled_back_handles[tid % len(rolled_back_handles)]
                    with pytest.raises(ReservationStateError):
                        ledger.commit(rbh.reservation_id, 0.05)
                except BaseException as exc:
                    with errors_lock:
                        errors.append(exc)

            with ThreadPoolExecutor(max_workers=n_threads) as pool:
                list(pool.map(_worker, range(n_threads)))

            assert errors == [], f"Unexpected concurrent errors: {errors}"
            assert degraded_calls == [], f"Unexpected degraded organ warnings: {degraded_calls}"
            assert len(receipts) == n_threads // 2

            expected_total = (
                Decimal("0.42")
                + Decimal("0.20") * len(active_handles)
                + Decimal("0.10") * len(unreaped_expired_handles)
            )
            actual_total = _read_window_spend_decimal(db_path, "race", shared_expired.window_id)
            assert actual_total == expected_total

            _assert_decimal_conservation(
                ledger,
                db_path,
                "race",
                shared_expired.window_id,
                now=now_ts,
            )


class TestCapEnforcementAndFailClosed:
    """Scenario 4: Cap enforcement on expired settlement and fail-closed checks."""

    def test_expired_commit_cap_enforcement_leaves_db_unchanged(self, tmp_path: Any) -> None:
        db_path = tmp_path / "budget_cap.db"
        with BudgetLedger(db_path, default_cap_usd=1.00) as ledger:
            t0 = 1_700_000_000.0
            h_first = ledger.reserve("a1", "cap_scope", 0.60, lease_ttl_s=60.0, now=t0)
            ledger.commit(h_first.reservation_id, 0.70, now=t0 + 1.0)

            h_expired = ledger.reserve("a2", "cap_scope", 0.20, lease_ttl_s=1.0, now=t0)
            ledger.reap_expired("cap_scope", now=t0 + 5.0)

            # 0.70 + 0.35 = 1.05 > 1.00 cap -> InsufficientBudgetError, DB unchanged
            with pytest.raises(InsufficientBudgetError):
                ledger.commit(h_expired.reservation_id, 0.35, now=t0 + 6.0)

            row = _read_reservation_row(db_path, h_expired.reservation_id)
            assert row["state"] == "EXPIRED"
            assert row["actual_usd"] is None
            assert _read_window_spend_decimal(db_path, "cap_scope", h_expired.window_id) == Decimal("0.70")
            _assert_decimal_conservation(ledger, db_path, "cap_scope", h_expired.window_id, now=t0 + 6.0)

    def test_expired_commit_scopes_atomic_rollback_on_second_scope_cap(self, tmp_path: Any) -> None:
        db_path = tmp_path / "budget_cap_scopes.db"
        with BudgetLedger(db_path) as ledger:
            ledger.set_cap("s1", 2.00)
            ledger.set_cap("s2", 1.00)
            t0 = 1_700_000_000.0

            # Use 0.80 of s2's 1.00 cap
            h_pre = ledger.reserve("pre", "s2", 0.50, lease_ttl_s=60.0, now=t0)
            ledger.commit(h_pre.reservation_id, 0.80, now=t0 + 1.0)

            # Reserve 0.15 in both s1 (plenty of room) and s2 (0.20 room)
            handles = ledger.reserve_scopes("multi", ["s1", "s2"], 0.15, lease_ttl_s=1.0, now=t0)
            ledger.reap_expired(now=t0 + 5.0)

            # Settle at 0.25 -> s1 fits (0.25 <= 2.00), s2 exceeds (0.80 + 0.25 = 1.05 > 1.00)
            with pytest.raises(InsufficientBudgetError):
                ledger.commit_scopes(handles, 0.25, now=t0 + 6.0)

            # Atomic rollback: s1 must remain EXPIRED with 0 spend; s2 remains EXPIRED with 0.80 spend
            row_s1 = _read_reservation_row(db_path, handles[0].reservation_id)
            row_s2 = _read_reservation_row(db_path, handles[1].reservation_id)
            assert row_s1["state"] == "EXPIRED"
            assert row_s2["state"] == "EXPIRED"
            assert row_s1["actual_usd"] is None
            assert row_s2["actual_usd"] is None
            assert _read_window_spend_decimal(db_path, "s1", handles[0].window_id) == Decimal("0")
            assert _read_window_spend_decimal(db_path, "s2", handles[1].window_id) == Decimal("0.80")

    def test_fail_closed_state_transitions(self, tmp_path: Any) -> None:
        db_path = tmp_path / "budget_fail_closed.db"
        with BudgetLedger(db_path, default_cap_usd=10.0) as ledger:
            t0 = 1_700_000_000.0

            # ROLLED_BACK -> commit() raises ReservationStateError
            h_rb = ledger.reserve("a-rb", "fc", 0.50, lease_ttl_s=60.0, now=t0)
            assert ledger.rollback(h_rb.reservation_id, reason="nope") is True
            with pytest.raises(ReservationStateError):
                ledger.commit(h_rb.reservation_id, 0.10, now=t0 + 1.0, allow_expired=True)
            with pytest.raises(ReservationStateError):
                ledger.commit(h_rb.reservation_id, 0.10, now=t0 + 1.0, allow_expired=False)

            # COMMITTED -> rollback() raises ReservationStateError
            h_cm = ledger.reserve("a-cm", "fc", 0.50, lease_ttl_s=60.0, now=t0)
            ledger.commit(h_cm.reservation_id, 0.25, now=t0 + 1.0)
            with pytest.raises(ReservationStateError):
                ledger.rollback(h_cm.reservation_id, reason="too late")

            # Reaped EXPIRED + allow_expired=False -> ReservationStateError
            h_exp = ledger.reserve("a-exp", "fc", 0.50, lease_ttl_s=1.0, now=t0)
            ledger.reap_expired("fc", now=t0 + 5.0)
            with pytest.raises(ReservationStateError):
                ledger.commit(h_exp.reservation_id, 0.10, now=t0 + 6.0, allow_expired=False)
            assert _read_reservation_row(db_path, h_exp.reservation_id)["state"] == "EXPIRED"

            # Un-reaped past-TTL + allow_expired=False -> flips to EXPIRED and raises
            h_ttl = ledger.reserve("a-ttl", "fc", 0.50, lease_ttl_s=1.0, now=t0)
            with pytest.raises(ReservationStateError):
                ledger.commit(h_ttl.reservation_id, 0.10, now=t0 + 6.0, allow_expired=False)
            row_ttl = _read_reservation_row(db_path, h_ttl.reservation_id)
            assert row_ttl["state"] == "EXPIRED"
            assert row_ttl["expired_at"] == pytest.approx(t0 + 6.0)

            # Un-reaped past-TTL commit_scopes(..., allow_expired=False) -> raises ReservationStateError
            handles_ttl = ledger.reserve_scopes("a-ms", ["fc", "fc2"], 0.20, lease_ttl_s=1.0, now=t0)
            with pytest.raises(ReservationStateError):
                ledger.commit_scopes(handles_ttl, 0.10, now=t0 + 6.0, allow_expired=False)
            assert _read_reservation_row(db_path, handles_ttl[0].reservation_id)["state"] == "RESERVED"
            assert _read_reservation_row(db_path, handles_ttl[1].reservation_id)["state"] == "RESERVED"
