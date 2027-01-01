"""Unit & concurrency tests for CJ-2 #8400 Strangler-Fig slot-swap delegation."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from fractalpus.local_self_upgrade import (
    activate_release_slot,
    rollback_release_slot,
)


class _FakeSlotStore:
    """In-memory fake SlotStore tracking calls and active release."""

    def __init__(self, *, initial_release: str = "v1.0.0") -> None:
        self.active_release: str = initial_release
        self.previous_release: str | None = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()

    def stage_release(
        self,
        *,
        release_id: str,
        source_path: Path | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.calls.append(
                (
                    "stage_release",
                    {
                        "release_id": release_id,
                        "source_path": str(source_path) if source_path else None,
                        "metadata": dict(metadata or {}),
                    },
                )
            )
        return {"staged": True, "release_id": release_id}

    def activate_release(
        self,
        *,
        release_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self.previous_release = self.active_release
            self.active_release = release_id
            self.calls.append(
                (
                    "activate_release",
                    {"release_id": release_id, "metadata": dict(metadata or {})},
                )
            )
        return {
            "activated": True,
            "release_id": release_id,
            "previous_release": self.previous_release,
        }

    def rollback(
        self,
        *,
        to_release_id: str | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            target = to_release_id or self.previous_release or self.active_release
            self.active_release = target
            self.calls.append(
                ("rollback", {"to_release_id": to_release_id, "reason": reason})
            )
        return {"rolled_back": True, "active_release": target, "reason": reason}


class _FakeRollbackJournal:
    """In-memory fake RollbackJournal recording events."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self._lock = threading.Lock()

    def record(self, event: str, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.events.append((event, dict(payload)))
        return {"recorded": True, "event": event}


def test_activate_release_slot_delegates_stage_and_activate(tmp_path: Path) -> None:
    store = _FakeSlotStore(initial_release="v1.0.0")
    journal = _FakeRollbackJournal()
    lock_path = tmp_path / "upgrade.lock"

    res = activate_release_slot(
        "v1.1.0",
        lock_path=lock_path,
        state_dir=tmp_path,
        metadata={"commit": "abc123"},
        canary_fn=lambda rid, _act: rid == "v1.1.0",
        slot_store=store,
        rollback_journal=journal,
    )

    assert res["ok"] is True
    assert res["status"] == "activated"
    assert res["coalesced"] is False
    assert res["rolled_back"] is False
    assert res["canary_ok"] is True
    assert store.active_release == "v1.1.0"
    assert [name for name, _ in store.calls] == ["stage_release", "activate_release"]
    assert [name for name, _ in journal.events] == ["stage_release", "activate_release"]
    assert not lock_path.exists()


def test_activate_release_slot_rolls_back_on_canary_failure(tmp_path: Path) -> None:
    store = _FakeSlotStore(initial_release="v1.0.0")
    journal = _FakeRollbackJournal()
    lock_path = tmp_path / "upgrade.lock"

    res = activate_release_slot(
        "v1.2.0",
        lock_path=lock_path,
        state_dir=tmp_path,
        canary_fn=lambda _rid, _act: False,
        slot_store=store,
        rollback_journal=journal,
    )

    assert res["ok"] is False
    assert res["status"] == "rolled_back"
    assert res["rolled_back"] is True
    assert res["canary_ok"] is False
    assert store.active_release == "v1.0.0"
    assert [name for name, _ in store.calls] == [
        "stage_release",
        "activate_release",
        "rollback",
    ]
    assert [name for name, _ in journal.events] == [
        "stage_release",
        "activate_release",
        "rollback",
    ]
    assert not lock_path.exists()


def test_rollback_release_slot_delegates_under_mutex(tmp_path: Path) -> None:
    store = _FakeSlotStore(initial_release="v2.0.0")
    journal = _FakeRollbackJournal()
    lock_path = tmp_path / "upgrade.lock"

    res = rollback_release_slot(
        to_release_id="v1.9.0",
        reason="operator_request",
        lock_path=lock_path,
        state_dir=tmp_path,
        slot_store=store,
        rollback_journal=journal,
    )

    assert res["ok"] is True
    assert res["status"] == "rolled_back"
    assert res["coalesced"] is False
    assert res["rolled_back"] is True
    assert store.active_release == "v1.9.0"
    assert store.calls == [
        ("rollback", {"to_release_id": "v1.9.0", "reason": "operator_request"})
    ]
    assert [name for name, _ in journal.events] == ["rollback"]
    assert not lock_path.exists()


def test_five_concurrent_activate_calls_coalesce_single_flight(tmp_path: Path) -> None:
    store = _FakeSlotStore(initial_release="v1.0.0")
    journal = _FakeRollbackJournal()
    lock_path = tmp_path / "upgrade.lock"
    barrier = threading.Barrier(5)

    def _slow_canary(_rid: str, _act: dict[str, Any]) -> bool:
        time.sleep(0.15)
        return True

    def _worker(idx: int) -> dict[str, Any]:
        barrier.wait(timeout=5.0)
        return activate_release_slot(
            f"v2.0.{idx}",
            lock_path=lock_path,
            state_dir=tmp_path,
            canary_fn=_slow_canary,
            slot_store=store,
            rollback_journal=journal,
        )

    with ThreadPoolExecutor(max_workers=5) as pool:
        results = list(pool.map(_worker, range(5)))

    assert all(r["ok"] is True for r in results)
    activated = [r for r in results if r["status"] == "activated"]
    coalesced = [r for r in results if r["status"] == "coalesced"]
    assert len(activated) == 1
    assert len(coalesced) == 4
    assert all(r["coalesced"] is True for r in coalesced)
    assert [name for name, _ in store.calls] == ["stage_release", "activate_release"]
    assert [name for name, _ in journal.events] == ["stage_release", "activate_release"]
    assert not lock_path.exists()
