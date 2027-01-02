"""Sync and async lease context management cell for ``fractalpus.budget.ledger``."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from fractalpus.budget.ledger_cells.models import (
    CommitReceipt,
    ReservationHandle,
    ReservationStateError,
)


class LeaseContext:
    """Context object yielded by BudgetLedger.lease() and BudgetLedger.sync_lease()."""

    def __init__(self, ledger: Any, handle: ReservationHandle) -> None:
        self._ledger = ledger
        self._handle = handle
        self._committed = False
        self._rolled_back = False

    @property
    def handle(self) -> ReservationHandle:
        return self._handle

    @property
    def reservation_id(self) -> str:
        return self._handle.reservation_id

    def commit(self, actual_usd: float, *, allow_expired: bool = True) -> CommitReceipt:
        receipt = self._ledger.commit(
            self._handle.reservation_id,
            actual_usd,
            allow_expired=allow_expired,
        )
        self._committed = True
        return receipt

    def rollback(self, reason: str = "") -> bool:
        rolled_back = self._ledger.rollback(self._handle.reservation_id, reason=reason)
        self._rolled_back = True
        return rolled_back


@contextmanager
def sync_lease_context(
    ledger: Any,
    agent_id: str,
    scope_key: str,
    estimated_usd: float,
    lease_ttl_s: float = 60.0,
    *,
    cap_usd: float | None = None,
) -> Iterator[LeaseContext]:
    """Run a synchronous reserve/rollback lease context against ``ledger``."""
    handle = ledger.reserve(
        agent_id,
        scope_key,
        estimated_usd,
        lease_ttl_s,
        cap_usd=cap_usd,
    )
    ctx = LeaseContext(ledger, handle)
    exc_occurred = False
    try:
        yield ctx
    except BaseException:
        exc_occurred = True
        raise
    finally:
        if not ctx._committed and not ctx._rolled_back:
            reason = "exception" if exc_occurred else "uncommitted_exit"
            try:
                ctx.rollback(reason=reason)
            except ReservationStateError:
                if not exc_occurred:
                    raise


@asynccontextmanager
async def async_lease_context(
    ledger: Any,
    agent_id: str,
    scope_key: str,
    estimated_usd: float,
    lease_ttl_s: float = 60.0,
    *,
    cap_usd: float | None = None,
) -> AsyncIterator[LeaseContext]:
    """Run a cancellation-safe async reserve/rollback lease context against ``ledger``."""
    reserve_task = asyncio.create_task(
        asyncio.to_thread(
            ledger.reserve,
            agent_id,
            scope_key,
            estimated_usd,
            lease_ttl_s,
            cap_usd=cap_usd,
        )
    )
    try:
        handle = await asyncio.shield(reserve_task)
    except asyncio.CancelledError:
        while not reserve_task.done():
            try:
                await asyncio.shield(reserve_task)
            except asyncio.CancelledError:
                continue
            except BaseException:  # noqa: BLE001
                break
        if (
            reserve_task.done()
            and not reserve_task.cancelled()
            and reserve_task.exception() is None
        ):
            acquired = reserve_task.result()

            def _rollback_on_cancel() -> None:
                try:
                    ledger.rollback(acquired.reservation_id, "cancelled_during_acquire")
                except ReservationStateError:
                    pass

            rb_task = asyncio.create_task(asyncio.to_thread(_rollback_on_cancel))
            while not rb_task.done():
                try:
                    await asyncio.shield(rb_task)
                except asyncio.CancelledError:
                    continue
                except BaseException:  # noqa: BLE001
                    break
            if rb_task.done() and not rb_task.cancelled():
                rb_task.exception()
        raise
    ctx = LeaseContext(ledger, handle)
    exc_occurred = False
    try:
        yield ctx
    except BaseException:
        exc_occurred = True
        raise
    finally:
        if not ctx._committed and not ctx._rolled_back:
            reason = "exception" if exc_occurred else "uncommitted_exit"
            try:
                await asyncio.to_thread(ctx.rollback, reason)
            except ReservationStateError:
                if not exc_occurred:
                    raise
