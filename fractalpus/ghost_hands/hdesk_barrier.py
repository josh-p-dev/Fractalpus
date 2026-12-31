"""Cross-HDESK choreography barriers, foreground focus-theft guard, and LIFO teardown.

Modular cell composed by :mod:`fractalpus.ghost_hands.choreographer` to orchestrate
simultaneous native desktop applications (IDE, Terminal, Browser, Canvas/Office/CAD)
across isolated Win32 HDESKs, Watchable Virtual Desktops, and real Chrome tab groups.

Invariants:
- Zero invented concurrency caps (parallelism is governed by live host headroom).
- Exact numeric PID termination only (never kill by process name).
- User browser tabs (``managed_by_swarm=False``) are never closed during teardown.
- Fail-closed foreground focus-theft detection with verifiable integrity receipts.
"""

from __future__ import annotations

import ctypes
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol

from fractalpus.ghost_hands.errors import GhostHandsError

__all__ = [
    "PROTECTED_DESKTOP_NAMES",
    "BarrierCoordinator",
    "BarrierPhase",
    "BarrierPoisonedError",
    "BarrierReceipt",
    "BarrierTimeoutError",
    "ChoreographyBarrier",
    "DeterministicTeardownRegistry",
    "FocusIntegrityReceipt",
    "FocusViolationError",
    "ForegroundFocusGuard",
    "ForegroundFocusProbe",
    "ForegroundSnapshot",
    "OrphanHwndHdeskSweeper",
    "OrphanReapReport",
    "OrphanWindowRecord",
    "ReapActionReceipt",
    "TeardownEntryReceipt",
    "TeardownReport",
    "Win32ForegroundFocusProbe",
]


def _emit_hdesk_barrier_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Any = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.ghost_hands.choreographer import _emit_ghost_hands_decision_effect
    except Exception:  # noqa: BLE001
        return None
    return _emit_ghost_hands_decision_effect(
        action=action,
        consumer_id=consumer_id,
        activation_mechanism=activation_mechanism,
        before=before,
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        crashed=crashed,
        ops_dir=ops_dir,
        detail=detail,
        organ_id="fractalpus.ghost_hands.hdesk_barrier",
        phase_prefix="ghost_hands_hdesk",
    )


class BarrierTimeoutError(GhostHandsError, TimeoutError):
    """Raised when a cross-HDESK choreography barrier times out."""


class BarrierPoisonedError(GhostHandsError):
    """Raised when a barrier has been poisoned by an abort, failure, or kill switch."""


class FocusViolationError(GhostHandsError):
    """Raised fail-closed when unexpected foreground focus theft is detected."""

    def __init__(self, receipt: FocusIntegrityReceipt) -> None:
        self.receipt = receipt
        super().__init__(
            f"Foreground focus violation in lane {receipt.lane_id!r} "
            f"({receipt.surface_kind}): {receipt.violation_reason}"
        )


# ---------------------------------------------------------------------------
# 1. Atomic Cross-HDESK Coordination Barriers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BarrierPhase:
    """Declarative synchronization barrier specification across lanes."""

    phase_id: str
    expected_lanes: tuple[str, ...]
    quorum: int | None = None
    timeout_seconds: float | None = None
    poison_on_abort: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.phase_id, str) or not self.phase_id.strip():
            raise ValueError("phase_id must be a non-empty string")
        if not self.expected_lanes:
            raise ValueError("expected_lanes must contain at least one lane_id")
        if len(set(self.expected_lanes)) != len(self.expected_lanes):
            raise ValueError("expected_lanes must not contain duplicate lane_ids")
        effective_quorum = (
            len(self.expected_lanes) if self.quorum is None else self.quorum
        )
        if (
            isinstance(effective_quorum, bool)
            or not isinstance(effective_quorum, int)
            or effective_quorum < 1
            or effective_quorum > len(self.expected_lanes)
        ):
            raise ValueError(
                f"quorum must be an int in [1, {len(self.expected_lanes)}], "
                f"got {self.quorum!r}"
            )
        if self.timeout_seconds is not None and self.timeout_seconds <= 0:
            raise ValueError(
                f"timeout_seconds must be > 0 when set, got {self.timeout_seconds!r}"
            )

    @property
    def effective_quorum(self) -> int:
        return len(self.expected_lanes) if self.quorum is None else int(self.quorum)

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "expected_lanes": list(self.expected_lanes),
            "quorum": self.effective_quorum,
            "timeout_seconds": self.timeout_seconds,
            "poison_on_abort": self.poison_on_abort,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BarrierPhase:
        return cls(
            phase_id=str(data["phase_id"]),
            expected_lanes=tuple(str(x) for x in data.get("expected_lanes", ())),
            quorum=(
                int(data["quorum"]) if data.get("quorum") is not None else None
            ),
            timeout_seconds=(
                float(data["timeout_seconds"])
                if data.get("timeout_seconds") is not None
                else None
            ),
            poison_on_abort=bool(data.get("poison_on_abort", True)),
        )


@dataclass(frozen=True)
class BarrierReceipt:
    """Verifiable receipt emitted when a lane clears a choreography barrier."""

    phase_id: str
    lane_id: str
    surface_kind: str
    arrived_lanes: tuple[str, ...]
    quorum: int
    expected_count: int
    waited_ms: float
    released_at: float
    poisoned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase_id": self.phase_id,
            "lane_id": self.lane_id,
            "surface_kind": self.surface_kind,
            "arrived_lanes": list(self.arrived_lanes),
            "quorum": self.quorum,
            "expected_count": self.expected_count,
            "waited_ms": round(self.waited_ms, 3),
            "released_at": self.released_at,
            "poisoned": self.poisoned,
        }


class ChoreographyBarrier:
    """Thread-safe multi-lane barrier supporting wait-for-all, quorum, timeout, and poisoning."""

    def __init__(self, phase: BarrierPhase) -> None:
        self.phase = phase
        self._cond = threading.Condition()
        self._arrived: dict[str, dict[str, Any]] = {}
        self._released = False
        self._poisoned = False
        self._poison_reason: str | None = None
        self._poison_source: str | None = None
        self._receipts: list[BarrierReceipt] = []

    @property
    def is_poisoned(self) -> bool:
        with self._cond:
            return self._poisoned

    @property
    def is_released(self) -> bool:
        with self._cond:
            return self._released

    def poison(self, reason: str, *, source_lane: str | None = None) -> None:
        """Poison the barrier, deterministically waking and aborting all waiting lanes."""
        with self._cond:
            if not self._poisoned:
                self._poisoned = True
                self._poison_reason = reason or "barrier_poisoned"
                self._poison_source = source_lane
            self._cond.notify_all()

    def arrive(
        self,
        lane_id: str,
        *,
        surface_kind: str = "",
        timeout: float | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> BarrierReceipt:
        """Register *lane_id* arrival and wait until quorum is met, timeout, or poison."""
        if lane_id not in self.phase.expected_lanes:
            raise ValueError(
                f"Lane {lane_id!r} is not registered in barrier phase {self.phase.phase_id!r}"
            )
        effective_timeout = (
            timeout if timeout is not None else self.phase.timeout_seconds
        )
        t0 = time.monotonic()
        deadline = (
            (t0 + effective_timeout) if effective_timeout is not None else None
        )

        abort_exc: BarrierPoisonedError | BarrierTimeoutError | None = None
        abort_kind = ""
        abort_reason = ""
        receipt: BarrierReceipt | None = None

        with self._cond:
            if self._poisoned:
                abort_kind = "poisoned"
                abort_reason = str(self._poison_reason or "barrier_poisoned")
                abort_exc = BarrierPoisonedError(
                    f"Barrier {self.phase.phase_id!r} poisoned "
                    f"(source={self._poison_source!r}): {self._poison_reason}"
                )
            else:
                self._arrived[lane_id] = {
                    "surface_kind": surface_kind,
                    "arrived_at": time.time(),
                    "payload": dict(payload or {}),
                }

                if len(self._arrived) >= self.phase.effective_quorum:
                    self._released = True
                    self._cond.notify_all()
                else:
                    while not self._released and not self._poisoned:
                        if deadline is not None:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                if self.phase.poison_on_abort:
                                    self._poisoned = True
                                    self._poison_reason = (
                                        f"timeout after {effective_timeout}s waiting for "
                                        f"quorum {self.phase.effective_quorum}"
                                    )
                                    self._poison_source = lane_id
                                    self._cond.notify_all()
                                abort_kind = "timeout"
                                abort_reason = f"timeout_after_{effective_timeout}s"
                                abort_exc = BarrierTimeoutError(
                                    f"Barrier {self.phase.phase_id!r} timed out for lane "
                                    f"{lane_id!r} after {effective_timeout}s "
                                    f"(arrived={sorted(self._arrived.keys())})"
                                )
                                break
                            self._cond.wait(timeout=remaining)
                        else:
                            self._cond.wait()

                    if abort_exc is None and self._poisoned and not self._released:
                        abort_kind = "poisoned"
                        abort_reason = str(self._poison_reason or "barrier_poisoned")
                        abort_exc = BarrierPoisonedError(
                            f"Barrier {self.phase.phase_id!r} poisoned "
                            f"(source={self._poison_source!r}): {self._poison_reason}"
                        )

                if abort_exc is None:
                    waited_ms = (time.monotonic() - t0) * 1000.0
                    receipt = BarrierReceipt(
                        phase_id=self.phase.phase_id,
                        lane_id=lane_id,
                        surface_kind=surface_kind,
                        arrived_lanes=tuple(sorted(self._arrived.keys())),
                        quorum=self.phase.effective_quorum,
                        expected_count=len(self.phase.expected_lanes),
                        waited_ms=waited_ms,
                        released_at=time.time(),
                        poisoned=self._poisoned,
                    )
                    self._receipts.append(receipt)

        if abort_exc is not None:
            _emit_hdesk_barrier_decision_effect(
                action="barrier_arrive",
                consumer_id="fractalpus.ghost_hands.ghost_hands.barrier_consumer",
                activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:_execute_computer_actions",
                before=f"waiting:{self.phase.phase_id}",
                after=f"aborted:{abort_kind}",
                receipt_id=f"barrier:{self.phase.phase_id}:{lane_id}:abort:{int(time.time() * 1000)}",
                effective=False,
                crashed=False,
                detail={"phase_id": self.phase.phase_id, "lane_id": lane_id, "reason": abort_reason},
            )
            raise abort_exc

        assert receipt is not None
        _emit_hdesk_barrier_decision_effect(
            action="barrier_arrive",
            consumer_id="fractalpus.ghost_hands.ghost_hands.barrier_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:_execute_computer_actions",
            before=f"waiting:{self.phase.phase_id}",
            after=f"cleared:{lane_id}:q{receipt.quorum}/{receipt.expected_count}",
            receipt_id=f"barrier:{self.phase.phase_id}:{lane_id}:{int(receipt.released_at * 1000)}",
            effective=True,
            crashed=False,
            detail={
                "phase_id": self.phase.phase_id,
                "lane_id": lane_id,
                "quorum": receipt.quorum,
                "expected_count": receipt.expected_count,
            },
        )
        return receipt

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {
                "phase": self.phase.to_dict(),
                "arrived_lanes": sorted(self._arrived.keys()),
                "released": self._released,
                "poisoned": self._poisoned,
                "poison_reason": self._poison_reason,
                "poison_source": self._poison_source,
                "receipts": [r.to_dict() for r in self._receipts],
            }


class BarrierCoordinator:
    """Manages multiple named :class:`ChoreographyBarrier` phases for a run."""

    def __init__(self, phases: Collection[BarrierPhase] = ()) -> None:
        self._lock = threading.Lock()
        self._barriers: dict[str, ChoreographyBarrier] = {}
        for phase in phases:
            self.register_phase(phase)

    def register_phase(self, phase: BarrierPhase) -> ChoreographyBarrier:
        with self._lock:
            if phase.phase_id in self._barriers:
                raise ValueError(f"Duplicate barrier phase_id: {phase.phase_id!r}")
            barrier = ChoreographyBarrier(phase)
            self._barriers[phase.phase_id] = barrier
            return barrier

    def get(self, phase_id: str) -> ChoreographyBarrier:
        with self._lock:
            if phase_id not in self._barriers:
                raise KeyError(f"Unknown barrier phase_id: {phase_id!r}")
            return self._barriers[phase_id]

    def arrive(
        self,
        phase_id: str,
        lane_id: str,
        *,
        surface_kind: str = "",
        timeout: float | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> BarrierReceipt:
        return self.get(phase_id).arrive(
            lane_id,
            surface_kind=surface_kind,
            timeout=timeout,
            payload=payload,
        )

    def poison_all(self, reason: str, *, source_lane: str | None = None) -> None:
        with self._lock:
            barriers = list(self._barriers.values())
        for barrier in barriers:
            barrier.poison(reason, source_lane=source_lane)

    def receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            barriers = list(self._barriers.values())
        out: list[dict[str, Any]] = []
        for barrier in barriers:
            snap = barrier.snapshot()
            out.extend(snap["receipts"])
        return out

    def snapshots(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            items = list(self._barriers.items())
        return {pid: b.snapshot() for pid, b in items}


# ---------------------------------------------------------------------------
# 2. Zero Foreground Focus Theft Guard
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ForegroundSnapshot:
    """Point-in-time snapshot of the host's active foreground window and desktop."""

    hwnd: int
    desktop_name: str
    window_title: str = ""
    pid: int | None = None
    captured_at: float = field(default_factory=time.time)
    platform: str = sys.platform

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "desktop_name": self.desktop_name,
            "window_title": self.window_title,
            "pid": self.pid,
            "captured_at": self.captured_at,
            "platform": self.platform,
        }


@dataclass(frozen=True)
class FocusIntegrityReceipt:
    """Verifiable receipt for a foreground focus-integrity check."""

    intact: bool
    baseline: ForegroundSnapshot
    observed: ForegroundSnapshot
    lane_id: str = ""
    surface_kind: str = ""
    restored: bool = False
    violation_reason: str | None = None
    checked_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "intact": self.intact,
            "baseline": self.baseline.to_dict(),
            "observed": self.observed.to_dict(),
            "lane_id": self.lane_id,
            "surface_kind": self.surface_kind,
            "restored": self.restored,
            "violation_reason": self.violation_reason,
            "checked_at": self.checked_at,
        }


class ForegroundFocusProbe(Protocol):
    """Cross-platform probe interface for snapshotting/restoring foreground focus."""

    def snapshot(self) -> ForegroundSnapshot: ...

    def restore_foreground(self, hwnd: int) -> bool: ...


class Win32ForegroundFocusProbe:
    """Live Win32 foreground window/desktop probe with clean non-Windows fallback."""

    _UOI_NAME = 2

    def snapshot(self) -> ForegroundSnapshot:
        if sys.platform != "win32":
            return ForegroundSnapshot(
                hwnd=0,
                desktop_name="non_win32",
                window_title="",
                pid=None,
                captured_at=time.time(),
                platform=sys.platform,
            )

        hwnd = 0
        title = ""
        pid: int | None = None
        desktop_name = ""

        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            hwnd = int(user32.GetForegroundWindow() or 0)
            if hwnd > 0:
                buf = ctypes.create_unicode_buffer(512)
                length = int(user32.GetWindowTextW(hwnd, buf, 512) or 0)
                if length > 0:
                    title = buf.value[:length]
                proc_id = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
                if proc_id.value > 0:
                    pid = int(proc_id.value)

            tid = int(kernel32.GetCurrentThreadId())
            hdesk = user32.GetThreadDesktop(tid)
            if hdesk:
                needed = ctypes.c_ulong(0)
                name_buf = ctypes.create_unicode_buffer(256)
                ok = user32.GetUserObjectInformationW(
                    hdesk,
                    self._UOI_NAME,
                    name_buf,
                    ctypes.sizeof(name_buf),
                    ctypes.byref(needed),
                )
                if ok:
                    desktop_name = name_buf.value
        except Exception:  # noqa: BLE001, S110
            pass

        return ForegroundSnapshot(
            hwnd=hwnd,
            desktop_name=desktop_name or "unknown",
            window_title=title,
            pid=pid,
            captured_at=time.time(),
            platform="win32",
        )

    def restore_foreground(self, hwnd: int) -> bool:
        if sys.platform != "win32" or hwnd <= 0:
            return False
        try:
            return bool(ctypes.windll.user32.SetForegroundWindow(int(hwnd)))
        except Exception:  # noqa: BLE001
            return False


class ForegroundFocusGuard:
    """Detects and optionally auto-restores unexpected foreground focus theft."""

    def __init__(
        self,
        *,
        probe: ForegroundFocusProbe | None = None,
        fail_closed: bool = True,
        auto_restore: bool = True,
        allowed_hwnds: Collection[int] = (),
    ) -> None:
        self.probe: ForegroundFocusProbe = probe or Win32ForegroundFocusProbe()
        self.fail_closed = bool(fail_closed)
        self.auto_restore = bool(auto_restore)
        self.allowed_hwnds: frozenset[int] = frozenset(int(h) for h in allowed_hwnds)
        self._lock = threading.Lock()
        self._baseline: ForegroundSnapshot | None = None
        self._receipts: list[FocusIntegrityReceipt] = []

    @property
    def baseline(self) -> ForegroundSnapshot | None:
        with self._lock:
            return self._baseline

    def capture_baseline(self) -> ForegroundSnapshot:
        snap = self.probe.snapshot()
        with self._lock:
            self._baseline = snap
        return snap

    def verify(
        self,
        *,
        lane_id: str = "",
        surface_kind: str = "",
    ) -> FocusIntegrityReceipt:
        with self._lock:
            baseline = self._baseline
        if baseline is None:
            baseline = self.capture_baseline()

        observed = self.probe.snapshot()
        violation_reason: str | None = None

        if (
            baseline.hwnd > 0
            and observed.hwnd != baseline.hwnd
            and observed.hwnd not in self.allowed_hwnds
        ):
            violation_reason = (
                f"foreground HWND drifted from {baseline.hwnd} "
                f"({baseline.window_title!r}) to {observed.hwnd} "
                f"({observed.window_title!r})"
            )
        elif (
            baseline.desktop_name
            and observed.desktop_name
            and baseline.desktop_name != observed.desktop_name
        ):
            violation_reason = (
                f"active desktop drifted from {baseline.desktop_name!r} "
                f"to {observed.desktop_name!r}"
            )

        restored = False
        if violation_reason is not None and self.auto_restore and baseline.hwnd > 0:
            restored = bool(self.probe.restore_foreground(baseline.hwnd))

        receipt = FocusIntegrityReceipt(
            intact=(violation_reason is None),
            baseline=baseline,
            observed=observed,
            lane_id=lane_id,
            surface_kind=surface_kind,
            restored=restored,
            violation_reason=violation_reason,
        )
        with self._lock:
            self._receipts.append(receipt)

        _emit_hdesk_barrier_decision_effect(
            action="focus_verify",
            consumer_id="fractalpus.ghost_hands.ghost_hands.focus_guard_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:_execute_computer_actions",
            before=f"baseline:{baseline.hwnd}:{baseline.desktop_name}",
            after=f"observed:{observed.hwnd}:{observed.desktop_name}:{'intact' if receipt.intact else ('restored' if receipt.restored else 'violated')}",
            receipt_id=f"focus:{lane_id or 'global'}:{observed.hwnd}:{int(receipt.checked_at * 1000)}",
            effective=bool(receipt.intact or receipt.restored),
            crashed=False,
            detail={
                "lane_id": lane_id,
                "surface_kind": surface_kind,
                "intact": receipt.intact,
                "restored": receipt.restored,
            },
        )

        if not receipt.intact and self.fail_closed:
            raise FocusViolationError(receipt)
        return receipt

    @contextmanager
    def guard_lane(
        self,
        lane_id: str,
        surface_kind: str = "",
    ) -> Iterator[ForegroundSnapshot]:
        if self.baseline is None:
            self.capture_baseline()
        base = self.baseline
        assert base is not None
        try:
            yield base
        finally:
            self.verify(lane_id=lane_id, surface_kind=surface_kind)

    def receipts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r.to_dict() for r in self._receipts]

    def summary(self) -> dict[str, Any]:
        with self._lock:
            total = len(self._receipts)
            violations = sum(1 for r in self._receipts if not r.intact)
            restored = sum(1 for r in self._receipts if r.restored)
            base = self._baseline.to_dict() if self._baseline is not None else None
        return {
            "baseline": base,
            "checks": total,
            "violations": violations,
            "restored": restored,
            "intact": violations == 0,
        }


# ---------------------------------------------------------------------------
# 3. Deterministic Crash-Safe LIFO Teardown Registry
# ---------------------------------------------------------------------------


def _default_terminate_pid(pid: int) -> bool:
    """Terminate an exact numeric PID without ever killing by process name."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"PID must be a positive integer, got {pid!r}")
    if sys.platform == "win32":
        try:
            PROCESS_TERMINATE = 0x0001
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
            if not handle:
                return False
            try:
                return bool(kernel32.TerminateProcess(handle, 1))
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except ProcessLookupError:
        return False


def _default_close_hdesk(handle: int) -> bool:
    """Close a Win32 HDESK handle cleanly."""
    if sys.platform != "win32" or handle <= 0:
        return True
    try:
        return bool(ctypes.windll.user32.CloseDesktop(int(handle)))
    except Exception:  # noqa: BLE001
        return False


@dataclass(frozen=True)
class TeardownEntryReceipt:
    """Outcome receipt for a single resource torn down in LIFO order."""

    resource_id: str
    kind: str
    order_index: int
    status: str
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource_id": self.resource_id,
            "kind": self.kind,
            "order_index": self.order_index,
            "status": self.status,
            "error": self.error,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TeardownReport:
    """Aggregate report emitted by :class:`DeterministicTeardownRegistry`."""

    reason: str
    entries: tuple[TeardownEntryReceipt, ...]
    user_tabs_preserved: int
    errors: int
    completed_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "entries": [e.to_dict() for e in self.entries],
            "user_tabs_preserved": self.user_tabs_preserved,
            "errors": self.errors,
            "completed_at": self.completed_at,
        }


@dataclass
class _RegisteredResource:
    resource_id: str
    kind: str
    closer: Callable[[], Any]
    metadata: dict[str, Any] = field(default_factory=dict)
    preserve_user_tab: bool = False
    closed: bool = False


class DeterministicTeardownRegistry:
    """Thread-safe LIFO teardown stack for processes, HDESKs, VDs, and swarm tabs."""

    def __init__(
        self,
        *,
        pid_terminator: Callable[[int], bool] | None = None,
        hdesk_closer: Callable[[int], bool] | None = None,
    ) -> None:
        self._pid_terminator = pid_terminator or _default_terminate_pid
        self._hdesk_closer = hdesk_closer or _default_close_hdesk
        self._lock = threading.Lock()
        self._stack: list[_RegisteredResource] = []
        self._last_report: TeardownReport | None = None
        self._sweeper: OrphanHwndHdeskSweeper | None = None

    def register(
        self,
        resource_id: str,
        kind: str,
        closer: Callable[[], Any],
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Push a generic resource closer onto the LIFO teardown stack."""
        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ValueError("resource_id must be a non-empty string")
        with self._lock:
            self._stack.append(
                _RegisteredResource(
                    resource_id=resource_id,
                    kind=kind,
                    closer=closer,
                    metadata=dict(metadata or {}),
                )
            )

    def register_process(
        self,
        pid: int,
        *,
        lane_id: str = "",
        closer: Callable[[], Any] | None = None,
    ) -> None:
        """Register a spawned process by exact numeric PID (never by name)."""
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError(
                f"register_process requires an exact positive numeric PID, got {pid!r}"
            )
        fn = closer if closer is not None else (lambda p=pid: self._pid_terminator(p))
        self.register(
            resource_id=f"pid:{pid}",
            kind="process",
            closer=fn,
            metadata={"pid": pid, "lane_id": lane_id},
        )

    def register_hdesk(
        self,
        handle: int,
        *,
        desktop_name: str = "",
        closer: Callable[[], Any] | None = None,
    ) -> None:
        """Register a Win32 HDESK handle for deterministic LIFO closure."""
        if isinstance(handle, bool) or not isinstance(handle, int) or handle <= 0:
            raise ValueError(f"HDESK handle must be a positive int, got {handle!r}")
        fn = closer if closer is not None else (lambda h=handle: self._hdesk_closer(h))
        self.register(
            resource_id=f"hdesk:{desktop_name or handle}",
            kind="hdesk",
            closer=fn,
            metadata={"handle": handle, "desktop_name": desktop_name},
        )

    def register_watchable_vd(
        self,
        session_id: str,
        closer: Callable[[], Any],
        *,
        desktop_index: int | None = None,
    ) -> None:
        """Register a Watchable Virtual Desktop session for LIFO teardown."""
        self.register(
            resource_id=f"watchable_vd:{session_id}",
            kind="watchable_vd",
            closer=closer,
            metadata={"session_id": session_id, "desktop_index": desktop_index},
        )

    def register_browser_tab(
        self,
        target_id: str,
        closer: Callable[[], Any],
        *,
        managed_by_swarm: bool = True,
        tab_group_name: str = "",
    ) -> None:
        """Register a browser tab handle; user tabs (managed_by_swarm=False) are preserved."""
        if not isinstance(target_id, str) or not target_id.strip():
            raise ValueError("target_id must be a non-empty string")
        with self._lock:
            self._stack.append(
                _RegisteredResource(
                    resource_id=f"browser_tab:{target_id}",
                    kind="browser_tab",
                    closer=closer,
                    metadata={
                        "target_id": target_id,
                        "managed_by_swarm": bool(managed_by_swarm),
                        "tab_group_name": tab_group_name,
                    },
                    preserve_user_tab=not bool(managed_by_swarm),
                )
            )

    def teardown_all(self, *, reason: str = "completed") -> TeardownReport:
        """Execute all registered closers in strict LIFO order, never aborting early."""
        with self._lock:
            pending = [r for r in reversed(self._stack) if not r.closed]
            for r in pending:
                r.closed = True

        entries: list[TeardownEntryReceipt] = []
        user_tabs_preserved = 0
        errors = 0

        for idx, res in enumerate(pending):
            if res.preserve_user_tab:
                user_tabs_preserved += 1
                entries.append(
                    TeardownEntryReceipt(
                        resource_id=res.resource_id,
                        kind=res.kind,
                        order_index=idx,
                        status="PRESERVED_USER_TAB",
                        metadata=res.metadata,
                    )
                )
                continue
            try:
                res.closer()
                entries.append(
                    TeardownEntryReceipt(
                        resource_id=res.resource_id,
                        kind=res.kind,
                        order_index=idx,
                        status="CLOSED",
                        metadata=res.metadata,
                    )
                )
            except Exception as exc:  # noqa: BLE001
                errors += 1
                entries.append(
                    TeardownEntryReceipt(
                        resource_id=res.resource_id,
                        kind=res.kind,
                        order_index=idx,
                        status="ERROR",
                        error=f"{type(exc).__name__}: {exc}",
                        metadata=res.metadata,
                    )
                )

        report = TeardownReport(
            reason=reason,
            entries=tuple(entries),
            user_tabs_preserved=user_tabs_preserved,
            errors=errors,
            completed_at=time.time(),
        )
        with self._lock:
            self._last_report = report

        _emit_hdesk_barrier_decision_effect(
            action="teardown_all",
            consumer_id="fractalpus.ghost_hands.ghost_hands.teardown_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:_execute_computer_actions",
            before=f"pending:{len(pending)}",
            after=f"closed:{len(entries) - user_tabs_preserved - errors}:preserved:{user_tabs_preserved}:errors:{errors}",
            receipt_id=f"teardown:{reason}:{len(entries)}:{int(report.completed_at * 1000)}",
            effective=bool(pending) and errors == 0,
            crashed=bool(errors > 0),
            detail={
                "reason": reason,
                "pending": len(pending),
                "user_tabs_preserved": user_tabs_preserved,
                "errors": errors,
            },
        )
        return report

    def reap_orphans(
        self,
        *,
        orphan_windows: Collection[OrphanWindowRecord] = (),
        stale_hdesks: Collection[tuple[int, str]] = (),
        focus_guard: ForegroundFocusGuard | None = None,
        stale_ttl_ms: float | None = None,
        reason: str = "teardown_orphan_reap",
    ) -> OrphanReapReport:
        """Sweep orphaned HWNDs and stale HDESK handles using a lazy sweeper."""
        with self._lock:
            if self._sweeper is None:
                self._sweeper = OrphanHwndHdeskSweeper(
                    pid_terminator=self._pid_terminator,
                    hdesk_closer=self._hdesk_closer,
                    focus_guard=focus_guard,
                    stale_ttl_ms=stale_ttl_ms,
                )
            sweeper = self._sweeper
        return sweeper.reap_sweep(
            orphan_windows=orphan_windows,
            stale_hdesks=stale_hdesks,
            reason=reason,
        )

    @property
    def last_report(self) -> TeardownReport | None:
        with self._lock:
            return self._last_report

    def __enter__(self) -> DeterministicTeardownRegistry:  # noqa: PYI034
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        _tb: object,
    ) -> None:
        reason = f"exception:{exc_type.__name__}" if exc_type is not None else "context_exit"
        self.teardown_all(reason=reason)


# ---------------------------------------------------------------------------
# 4. Orphan-HWND & Stale-HDESK Sweeper
# ---------------------------------------------------------------------------


PROTECTED_DESKTOP_NAMES: frozenset[str] = frozenset(
    {"default", "winlogon", "disconnect", "screen-saver"}
)


def _default_is_pid_alive(pid: int) -> bool:
    """Return True if an exact positive numeric PID is currently alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError(f"PID must be a positive integer, got {pid!r}")
    if sys.platform == "win32":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                return False
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok) and int(exit_code.value) == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False


@dataclass(frozen=True)
class OrphanWindowRecord:
    """Record describing a candidate orphaned HWND and its owning PID/HDESK."""

    hwnd: int
    pid: int
    desktop_name: str
    window_title: str = ""
    hdesk_handle: int | None = None
    seat_id: str = ""
    last_heartbeat_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "desktop_name": self.desktop_name,
            "window_title": self.window_title,
            "hdesk_handle": self.hdesk_handle,
            "seat_id": self.seat_id,
            "last_heartbeat_ms": self.last_heartbeat_ms,
        }


@dataclass(frozen=True)
class ReapActionReceipt:
    """Verifiable outcome receipt for a single orphan-sweeper action."""

    resource_id: str
    kind: str
    status: str
    pid: int | None = None
    hwnd: int | None = None
    hdesk_handle: int | None = None
    desktop_name: str = ""
    reason: str = ""
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "resource_id": self.resource_id,
            "kind": self.kind,
            "status": self.status,
            "pid": self.pid,
            "hwnd": self.hwnd,
            "hdesk_handle": self.hdesk_handle,
            "desktop_name": self.desktop_name,
            "reason": self.reason,
            "error": self.error,
        }


@dataclass(frozen=True)
class OrphanReapReport:
    """Aggregate report emitted by :class:`OrphanHwndHdeskSweeper.reap_sweep`."""

    sweep_id: str
    reason: str
    reaped_pids: tuple[int, ...]
    closed_hdesks: tuple[int, ...]
    skipped_protected: int
    skipped_alive: int
    already_reaped: int
    errors: int
    focus_receipt: FocusIntegrityReceipt | None
    actions: tuple[ReapActionReceipt, ...]
    completed_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sweep_id": self.sweep_id,
            "reason": self.reason,
            "reaped_pids": list(self.reaped_pids),
            "closed_hdesks": list(self.closed_hdesks),
            "skipped_protected": self.skipped_protected,
            "skipped_alive": self.skipped_alive,
            "already_reaped": self.already_reaped,
            "errors": self.errors,
            "focus_receipt": (
                self.focus_receipt.to_dict()
                if self.focus_receipt is not None
                else None
            ),
            "actions": [a.to_dict() for a in self.actions],
            "completed_at": self.completed_at,
        }


class OrphanHwndHdeskSweeper:
    """Idempotent, focus-safe sweeper for orphaned HWNDs and stale HDESK handles."""

    def __init__(
        self,
        *,
        pid_liveness_probe: Callable[[int], bool] | None = None,
        pid_terminator: Callable[[int], bool] | None = None,
        hdesk_closer: Callable[[int], bool] | None = None,
        focus_guard: ForegroundFocusGuard | None = None,
        protected_desktops: Collection[str] = PROTECTED_DESKTOP_NAMES,
        stale_ttl_ms: float | None = None,
    ) -> None:
        self._pid_liveness_probe = pid_liveness_probe or _default_is_pid_alive
        self._pid_terminator = pid_terminator or _default_terminate_pid
        self._hdesk_closer = hdesk_closer or _default_close_hdesk
        self._focus_guard = focus_guard
        self._protected_desktops: frozenset[str] = frozenset(
            d.strip().lower()
            for d in protected_desktops
            if isinstance(d, str) and d.strip()
        )
        self._stale_ttl_ms = stale_ttl_ms
        self._lock = threading.Lock()
        self._reaped_pids: set[int] = set()
        self._closed_hdesks: set[int] = set()
        self._sweep_seq = 0

    def is_protected_desktop(
        self,
        desktop_name: str,
        *,
        active_desktop: str = "",
    ) -> bool:
        """Return True if *desktop_name* matches a protected or active desktop."""
        norm = desktop_name.strip().lower() if isinstance(desktop_name, str) else ""
        if not norm:
            return False
        if norm in self._protected_desktops:
            return True
        active_norm = (
            active_desktop.strip().lower() if isinstance(active_desktop, str) else ""
        )
        return bool(active_norm) and norm == active_norm

    def reap_sweep(
        self,
        *,
        orphan_windows: Collection[OrphanWindowRecord] = (),
        stale_hdesks: Collection[tuple[int, str]] = (),
        now_ms: int | None = None,
        reason: str = "orphan_sweep",
    ) -> OrphanReapReport:
        """Reap dead/expired orphan HWNDs and stale HDESK handles idempotently."""
        with self._lock:
            self._sweep_seq += 1
            effective_now_ms = (
                int(now_ms) if now_ms is not None else int(time.time() * 1000)
            )
            sweep_id = f"reap:{self._sweep_seq}:{effective_now_ms}"

            active_desktop = ""
            baseline_hwnd = 0
            baseline_pid: int | None = None
            if self._focus_guard is not None:
                if self._focus_guard.baseline is None:
                    self._focus_guard.capture_baseline()
                base = self._focus_guard.baseline
                if base is not None:
                    active_desktop = base.desktop_name
                    baseline_hwnd = base.hwnd
                    baseline_pid = base.pid

            actions: list[ReapActionReceipt] = []
            reaped_pids: list[int] = []
            closed_hdesks: list[int] = []
            skipped_protected = 0
            skipped_alive = 0
            already_reaped = 0
            errors = 0

            for rec in orphan_windows:
                if (
                    isinstance(rec.pid, bool)
                    or not isinstance(rec.pid, int)
                    or rec.pid <= 0
                ):
                    raise ValueError(
                        f"OrphanWindowRecord.pid must be a positive integer, got {rec.pid!r}"
                    )

                resource_id = f"orphan_hwnd:{rec.hwnd}:pid:{rec.pid}"
                is_protected = (
                    self.is_protected_desktop(
                        rec.desktop_name, active_desktop=active_desktop
                    )
                    or (baseline_hwnd > 0 and rec.hwnd == baseline_hwnd)
                    or (baseline_pid is not None and rec.pid == baseline_pid)
                )
                if is_protected:
                    skipped_protected += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=resource_id,
                            kind="orphan_hwnd",
                            status="SKIPPED_PROTECTED_DESKTOP",
                            pid=rec.pid,
                            hwnd=rec.hwnd,
                            hdesk_handle=rec.hdesk_handle,
                            desktop_name=rec.desktop_name,
                            reason="protected_desktop_or_baseline",
                        )
                    )
                    continue

                if rec.pid in self._reaped_pids:
                    already_reaped += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=resource_id,
                            kind="orphan_hwnd",
                            status="ALREADY_REAPED",
                            pid=rec.pid,
                            hwnd=rec.hwnd,
                            hdesk_handle=rec.hdesk_handle,
                            desktop_name=rec.desktop_name,
                            reason="pid_already_reaped",
                        )
                    )
                    continue

                is_dead = not self._pid_liveness_probe(rec.pid)
                is_expired = (
                    self._stale_ttl_ms is not None
                    and rec.last_heartbeat_ms is not None
                    and (effective_now_ms - rec.last_heartbeat_ms)
                    >= self._stale_ttl_ms
                )
                if not is_dead and not is_expired:
                    skipped_alive += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=resource_id,
                            kind="orphan_hwnd",
                            status="SKIPPED_ALIVE",
                            pid=rec.pid,
                            hwnd=rec.hwnd,
                            hdesk_handle=rec.hdesk_handle,
                            desktop_name=rec.desktop_name,
                            reason="process_alive_and_fresh",
                        )
                    )
                    continue

                reap_reason = "dead_pid" if is_dead else "stale_heartbeat_ttl"
                try:
                    self._pid_terminator(rec.pid)
                    self._reaped_pids.add(rec.pid)
                    reaped_pids.append(rec.pid)
                    actions.append(
                        ReapActionReceipt(
                            resource_id=resource_id,
                            kind="orphan_hwnd",
                            status="REAPED",
                            pid=rec.pid,
                            hwnd=rec.hwnd,
                            hdesk_handle=rec.hdesk_handle,
                            desktop_name=rec.desktop_name,
                            reason=reap_reason,
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=resource_id,
                            kind="orphan_hwnd",
                            status="ERROR",
                            pid=rec.pid,
                            hwnd=rec.hwnd,
                            hdesk_handle=rec.hdesk_handle,
                            desktop_name=rec.desktop_name,
                            reason=reap_reason,
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    )

                if (
                    rec.hdesk_handle is not None
                    and not isinstance(rec.hdesk_handle, bool)
                    and isinstance(rec.hdesk_handle, int)
                    and rec.hdesk_handle > 0
                    and rec.hdesk_handle not in self._closed_hdesks
                ):
                    hdesk_res_id = f"stale_hdesk:{rec.desktop_name or rec.hdesk_handle}"
                    try:
                        self._hdesk_closer(rec.hdesk_handle)
                        self._closed_hdesks.add(rec.hdesk_handle)
                        closed_hdesks.append(rec.hdesk_handle)
                        actions.append(
                            ReapActionReceipt(
                                resource_id=hdesk_res_id,
                                kind="stale_hdesk",
                                status="REAPED",
                                pid=rec.pid,
                                hwnd=rec.hwnd,
                                hdesk_handle=rec.hdesk_handle,
                                desktop_name=rec.desktop_name,
                                reason="orphan_window_hdesk",
                            )
                        )
                    except Exception as exc:  # noqa: BLE001
                        errors += 1
                        actions.append(
                            ReapActionReceipt(
                                resource_id=hdesk_res_id,
                                kind="stale_hdesk",
                                status="ERROR",
                                pid=rec.pid,
                                hwnd=rec.hwnd,
                                hdesk_handle=rec.hdesk_handle,
                                desktop_name=rec.desktop_name,
                                reason="orphan_window_hdesk",
                                error=f"{type(exc).__name__}: {exc}",
                            )
                        )

            for handle, desktop_name in stale_hdesks:
                if isinstance(handle, bool) or not isinstance(handle, int) or handle <= 0:
                    raise ValueError(
                        f"Stale HDESK handle must be a positive integer, got {handle!r}"
                    )
                hdesk_res_id = f"stale_hdesk:{desktop_name or handle}"
                if self.is_protected_desktop(
                    desktop_name, active_desktop=active_desktop
                ):
                    skipped_protected += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=hdesk_res_id,
                            kind="stale_hdesk",
                            status="SKIPPED_PROTECTED_DESKTOP",
                            hdesk_handle=handle,
                            desktop_name=desktop_name,
                            reason="protected_desktop",
                        )
                    )
                    continue

                if handle in self._closed_hdesks:
                    already_reaped += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=hdesk_res_id,
                            kind="stale_hdesk",
                            status="ALREADY_REAPED",
                            hdesk_handle=handle,
                            desktop_name=desktop_name,
                            reason="hdesk_already_closed",
                        )
                    )
                    continue

                try:
                    self._hdesk_closer(handle)
                    self._closed_hdesks.add(handle)
                    closed_hdesks.append(handle)
                    actions.append(
                        ReapActionReceipt(
                            resource_id=hdesk_res_id,
                            kind="stale_hdesk",
                            status="REAPED",
                            hdesk_handle=handle,
                            desktop_name=desktop_name,
                            reason="stale_hdesk_sweep",
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    errors += 1
                    actions.append(
                        ReapActionReceipt(
                            resource_id=hdesk_res_id,
                            kind="stale_hdesk",
                            status="ERROR",
                            hdesk_handle=handle,
                            desktop_name=desktop_name,
                            reason="stale_hdesk_sweep",
                            error=f"{type(exc).__name__}: {exc}",
                        )
                    )

            focus_receipt: FocusIntegrityReceipt | None = None
            if self._focus_guard is not None:
                focus_receipt = self._focus_guard.verify(
                    lane_id="orphan_sweeper",
                    surface_kind="hdesk_sweeper",
                )

            completed_at = time.time()
            report = OrphanReapReport(
                sweep_id=sweep_id,
                reason=reason,
                reaped_pids=tuple(reaped_pids),
                closed_hdesks=tuple(closed_hdesks),
                skipped_protected=skipped_protected,
                skipped_alive=skipped_alive,
                already_reaped=already_reaped,
                errors=errors,
                focus_receipt=focus_receipt,
                actions=tuple(actions),
                completed_at=completed_at,
            )

        _emit_hdesk_barrier_decision_effect(
            action="orphan_reap_sweep",
            consumer_id="fractalpus.ghost_hands.ghost_hands.orphan_sweeper_consumer",
            activation_mechanism="fractalpus/ghost_hands/ghost_hands.py:_execute_computer_actions",
            before=f"candidates:windows={len(orphan_windows)}:hdesks={len(stale_hdesks)}",
            after=(
                f"reaped_pids:{len(reaped_pids)}:closed_hdesks:{len(closed_hdesks)}"
                f":skipped_protected:{skipped_protected}:skipped_alive:{skipped_alive}"
                f":already_reaped:{already_reaped}:errors:{errors}"
            ),
            receipt_id=sweep_id,
            effective=bool(errors == 0),
            crashed=bool(errors > 0),
            detail={
                "sweep_id": sweep_id,
                "reason": reason,
                "reaped_pids": list(reaped_pids),
                "closed_hdesks": list(closed_hdesks),
                "skipped_protected": skipped_protected,
                "skipped_alive": skipped_alive,
                "already_reaped": already_reaped,
                "errors": errors,
            },
        )
        return report
