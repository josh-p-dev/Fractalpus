"""Speculative action executor with optimistic conflict detection and pre-warming.

Integrates with :class:`SharedWorldStateFabric` to predict and pre-warm UIA/bridge/
SmartScript targets and dispatches optimistic lease checks to the compiled
``speculative_conflict_detector`` native binary with a fail-closed pure-Python
parity fallback.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Self

from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

__all__ = [
    "ConflictDecision",
    "ConflictEvaluation",
    "OptimisticLeaseRequest",
    "PrewarmedEntry",
    "SpeculativeActionExecutor",
    "SpeculativeConflictClient",
    "SpeculativeExecutionResult",
    "SpeculativeExecutorMetrics",
]

ENV_DETECTOR_BIN = "FRACTALPUS_SPECULATIVE_CONFLICT_DETECTOR_BIN"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _default_binary_path() -> Path:
    repo_root = Path(__file__).resolve().parents[2]
    exe = "speculative_conflict_detector.exe" if os.name == "nt" else "speculative_conflict_detector"
    return repo_root / "native" / "speculative_conflict_detector" / "target" / "release" / exe


class ConflictDecision(str, Enum):
    """Decision returned by the speculative conflict detector."""

    COMMIT = "COMMIT"
    SERIALIZE = "SERIALIZE"
    ROLLBACK = "ROLLBACK"

    @classmethod
    def from_raw(cls, value: Any) -> ConflictDecision:
        if isinstance(value, cls):
            return value
        text = str(value).strip().upper()
        if text == "COMMIT":
            return cls.COMMIT
        if text == "SERIALIZE":
            return cls.SERIALIZE
        return cls.ROLLBACK


@dataclass(slots=True)
class OptimisticLeaseRequest:
    """Request to acquire, check, commit, or rollback an optimistic control lease."""

    surface_id: str
    control_key: str
    agent_id: str
    expected_epoch: int
    mode: str = "write"
    ttl_ms: int = 5000
    lease_id: str = ""
    isolated_surface: bool = True
    allow_focus_steal: bool = False


@dataclass(slots=True)
class ConflictEvaluation:
    """Result of evaluating an optimistic lease operation."""

    decision: ConflictDecision
    status: str
    lease_id: str
    surface_id: str
    control_key: str
    agent_id: str
    holder_agent_id: str
    current_epoch: int
    expected_epoch: int
    reason: str
    used_native: bool
    latency_ms: float


@dataclass(slots=True)
class PrewarmedEntry:
    """Cached resolved target payload bound to a specific world epoch."""

    surface_id: str
    control_key: str
    resolved_payload: Any
    world_epoch: int
    prewarmed_at_ms: int
    ttl_ms: int
    source: str


@dataclass(slots=True)
class SpeculativeExecutionResult:
    """Outcome of a speculative action execution."""

    ok: bool
    decision: ConflictDecision
    surface_id: str
    control_key: str
    agent_id: str
    epoch_before: int
    epoch_after: int
    prewarm_hit: bool
    rolled_back: bool
    serialized_retries: int
    used_native: bool
    fallback_reason: str
    latency_ms: float
    result: Any = None
    error: str = ""


@dataclass(slots=True)
class SpeculativeExecutorMetrics:
    """Aggregated telemetry for :class:`SpeculativeActionExecutor`."""

    total_executions: int
    commits: int
    serializes: int
    rollbacks: int
    prewarm_hits: int
    prewarm_misses: int
    focus_steal_count: int
    focus_steal_blocked: int
    used_native: bool
    fallback_reason: str


@dataclass(slots=True)
class _ParityLease:
    lease_id: str
    surface_id: str
    control_key: str
    agent_id: str
    mode: str
    expected_epoch: int
    expires_at_ms: int


class SpeculativeConflictClient:
    """Client for the ``speculative_conflict_detector`` native binary with Python parity.

    Dispatches JSON-lines commands (``acquire``, ``check``, ``commit``,
    ``rollback``, ``release``, ``inspect``, ``reset``) and falls back cleanly
    to an identical in-process pure-Python state machine when the binary is
    unavailable, invalid, or fails at runtime.
    """

    def __init__(
        self,
        *,
        binary_path: str | Path | None = None,
        prefer_native: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._proc: subprocess.Popen[str] | None = None
        self._used_native: bool = False
        self._fallback_reason: str = ""

        # Fail-closed pure-Python parity state
        self._epochs: dict[tuple[str, str], int] = {}
        self._leases: dict[tuple[str, str], _ParityLease] = {}

        self._init_native(binary_path=binary_path, prefer_native=prefer_native)

    @property
    def used_native(self) -> bool:
        return self._used_native

    @property
    def fallback_reason(self) -> str:
        return self._fallback_reason

    def _resolve_binary_candidate(self, binary_path: str | Path | None) -> Path:
        if binary_path is not None:
            return Path(binary_path)
        env_override = os.environ.get(ENV_DETECTOR_BIN, "").strip()
        if env_override:
            return Path(env_override)
        return _default_binary_path()

    def _init_native(
        self,
        *,
        binary_path: str | Path | None,
        prefer_native: bool,
    ) -> None:
        if not prefer_native:
            self._used_native = False
            self._fallback_reason = "native_disabled"
            return

        candidate = self._resolve_binary_candidate(binary_path)
        if not candidate.is_file():
            self._used_native = False
            self._fallback_reason = "binary_not_found"
            return

        try:
            proc = subprocess.Popen(
                [str(candidate)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self._used_native = False
            self._fallback_reason = f"native_spawn_error:{exc}"
            return

        self._proc = proc
        self._used_native = True
        self._fallback_reason = ""

    def _disable_native(self, reason: str) -> None:
        self._used_native = False
        if reason:
            self._fallback_reason = reason
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass

    def _native_call(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.stdout is None:
            return None
        try:
            proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                raise BrokenPipeError("native process closed stdout")
            data = json.loads(line)
            if not isinstance(data, dict):
                raise TypeError("native response was not a JSON object")
            return data
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            self._disable_native("native_io_error")
            return None

    def _to_evaluation(
        self,
        resp: dict[str, Any],
        request: OptimisticLeaseRequest,
        latency_ms: float,
    ) -> ConflictEvaluation:
        return ConflictEvaluation(
            decision=ConflictDecision.from_raw(resp.get("decision", ConflictDecision.ROLLBACK)),
            status=str(resp.get("status", "UNKNOWN")),
            lease_id=str(resp.get("lease_id", request.lease_id)),
            surface_id=str(resp.get("surface_id", request.surface_id)),
            control_key=str(resp.get("control_key", request.control_key)),
            agent_id=str(resp.get("agent_id", request.agent_id)),
            holder_agent_id=str(resp.get("holder_agent_id", "")),
            current_epoch=int(resp.get("current_epoch", 0)),
            expected_epoch=int(resp.get("expected_epoch", request.expected_epoch)),
            reason=str(resp.get("reason", "")),
            used_native=True,
            latency_ms=latency_ms,
        )

    def _evict_expired_parity_lease(self, key: tuple[str, str], now_ms: int) -> None:
        existing = self._leases.get(key)
        if existing is not None and now_ms >= existing.expires_at_ms:
            self._leases.pop(key, None)

    def acquire(
        self,
        request: OptimisticLeaseRequest,
        *,
        now_ms: int | None = None,
    ) -> ConflictEvaluation:
        ts = _now_ms() if now_ms is None else int(now_ms)
        t0 = time.perf_counter()
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "acquire",
                        "surface_id": request.surface_id,
                        "control_key": request.control_key,
                        "agent_id": request.agent_id,
                        "expected_epoch": int(request.expected_epoch),
                        "mode": request.mode,
                        "ttl_ms": int(request.ttl_ms),
                        "lease_id": request.lease_id,
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    return self._to_evaluation(resp, request, (time.perf_counter() - t0) * 1000.0)

            key = (request.surface_id, request.control_key)
            self._evict_expired_parity_lease(key, ts)
            current_epoch = self._epochs.get(key, 0)
            existing = self._leases.get(key)

            if request.expected_epoch != current_epoch:
                return ConflictEvaluation(
                    decision=ConflictDecision.ROLLBACK,
                    status="EPOCH_MISMATCH",
                    lease_id="",
                    surface_id=request.surface_id,
                    control_key=request.control_key,
                    agent_id=request.agent_id,
                    holder_agent_id=existing.agent_id if existing is not None else "",
                    current_epoch=current_epoch,
                    expected_epoch=request.expected_epoch,
                    reason=f"expected_epoch={request.expected_epoch} != current_epoch={current_epoch}",
                    used_native=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            if existing is not None and existing.agent_id != request.agent_id:
                return ConflictEvaluation(
                    decision=ConflictDecision.SERIALIZE,
                    status="LEASE_CONTENDED",
                    lease_id=existing.lease_id,
                    surface_id=request.surface_id,
                    control_key=request.control_key,
                    agent_id=request.agent_id,
                    holder_agent_id=existing.agent_id,
                    current_epoch=current_epoch,
                    expected_epoch=request.expected_epoch,
                    reason=f"held_by={existing.agent_id}",
                    used_native=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            lease_id = request.lease_id or (existing.lease_id if existing is not None else uuid.uuid4().hex)
            self._leases[key] = _ParityLease(
                lease_id=lease_id,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                mode=request.mode,
                expected_epoch=request.expected_epoch,
                expires_at_ms=ts + int(request.ttl_ms),
            )
            return ConflictEvaluation(
                decision=ConflictDecision.COMMIT,
                status="LEASE_ACQUIRED",
                lease_id=lease_id,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                holder_agent_id=request.agent_id,
                current_epoch=current_epoch,
                expected_epoch=request.expected_epoch,
                reason="ok",
                used_native=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    def check(
        self,
        request: OptimisticLeaseRequest,
        *,
        now_ms: int | None = None,
    ) -> ConflictEvaluation:
        ts = _now_ms() if now_ms is None else int(now_ms)
        t0 = time.perf_counter()
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "check",
                        "surface_id": request.surface_id,
                        "control_key": request.control_key,
                        "agent_id": request.agent_id,
                        "expected_epoch": int(request.expected_epoch),
                        "mode": request.mode,
                        "lease_id": request.lease_id,
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    return self._to_evaluation(resp, request, (time.perf_counter() - t0) * 1000.0)

            key = (request.surface_id, request.control_key)
            self._evict_expired_parity_lease(key, ts)
            current_epoch = self._epochs.get(key, 0)
            existing = self._leases.get(key)

            if request.expected_epoch != current_epoch:
                return ConflictEvaluation(
                    decision=ConflictDecision.ROLLBACK,
                    status="EPOCH_MISMATCH",
                    lease_id=request.lease_id,
                    surface_id=request.surface_id,
                    control_key=request.control_key,
                    agent_id=request.agent_id,
                    holder_agent_id=existing.agent_id if existing is not None else "",
                    current_epoch=current_epoch,
                    expected_epoch=request.expected_epoch,
                    reason=f"expected_epoch={request.expected_epoch} != current_epoch={current_epoch}",
                    used_native=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            if existing is not None and existing.agent_id != request.agent_id:
                return ConflictEvaluation(
                    decision=ConflictDecision.SERIALIZE,
                    status="LEASE_CONTENDED",
                    lease_id=existing.lease_id,
                    surface_id=request.surface_id,
                    control_key=request.control_key,
                    agent_id=request.agent_id,
                    holder_agent_id=existing.agent_id,
                    current_epoch=current_epoch,
                    expected_epoch=request.expected_epoch,
                    reason=f"held_by={existing.agent_id}",
                    used_native=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            return ConflictEvaluation(
                decision=ConflictDecision.COMMIT,
                status="CHECK_OK",
                lease_id=existing.lease_id if existing is not None else request.lease_id,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                holder_agent_id=existing.agent_id if existing is not None else "",
                current_epoch=current_epoch,
                expected_epoch=request.expected_epoch,
                reason="ok",
                used_native=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    def commit(
        self,
        request: OptimisticLeaseRequest,
        *,
        now_ms: int | None = None,
    ) -> ConflictEvaluation:
        ts = _now_ms() if now_ms is None else int(now_ms)
        t0 = time.perf_counter()
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "commit",
                        "surface_id": request.surface_id,
                        "control_key": request.control_key,
                        "agent_id": request.agent_id,
                        "expected_epoch": int(request.expected_epoch),
                        "lease_id": request.lease_id,
                        "now_ms": ts,
                    }
                )
                if resp is not None:
                    return self._to_evaluation(resp, request, (time.perf_counter() - t0) * 1000.0)

            key = (request.surface_id, request.control_key)
            self._evict_expired_parity_lease(key, ts)
            current_epoch = self._epochs.get(key, 0)
            existing = self._leases.get(key)

            if request.expected_epoch != current_epoch:
                if existing is not None and existing.agent_id == request.agent_id:
                    self._leases.pop(key, None)
                return ConflictEvaluation(
                    decision=ConflictDecision.ROLLBACK,
                    status="EPOCH_MISMATCH",
                    lease_id=request.lease_id,
                    surface_id=request.surface_id,
                    control_key=request.control_key,
                    agent_id=request.agent_id,
                    holder_agent_id=existing.agent_id if existing is not None else "",
                    current_epoch=current_epoch,
                    expected_epoch=request.expected_epoch,
                    reason=f"expected_epoch={request.expected_epoch} != current_epoch={current_epoch}",
                    used_native=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            if existing is not None and existing.agent_id != request.agent_id:
                return ConflictEvaluation(
                    decision=ConflictDecision.SERIALIZE,
                    status="LEASE_CONTENDED",
                    lease_id=existing.lease_id,
                    surface_id=request.surface_id,
                    control_key=request.control_key,
                    agent_id=request.agent_id,
                    holder_agent_id=existing.agent_id,
                    current_epoch=current_epoch,
                    expected_epoch=request.expected_epoch,
                    reason=f"held_by={existing.agent_id}",
                    used_native=False,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                )

            new_epoch = current_epoch + 1
            self._epochs[key] = new_epoch
            self._leases.pop(key, None)
            return ConflictEvaluation(
                decision=ConflictDecision.COMMIT,
                status="COMMITTED",
                lease_id=request.lease_id,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                holder_agent_id="",
                current_epoch=new_epoch,
                expected_epoch=request.expected_epoch,
                reason="ok",
                used_native=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    def rollback(
        self,
        request: OptimisticLeaseRequest,
        *,
        reason: str = "rollback",
    ) -> ConflictEvaluation:
        t0 = time.perf_counter()
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "rollback",
                        "surface_id": request.surface_id,
                        "control_key": request.control_key,
                        "agent_id": request.agent_id,
                        "expected_epoch": int(request.expected_epoch),
                        "lease_id": request.lease_id,
                        "reason": reason,
                    }
                )
                if resp is not None:
                    return self._to_evaluation(resp, request, (time.perf_counter() - t0) * 1000.0)

            key = (request.surface_id, request.control_key)
            current_epoch = self._epochs.get(key, 0)
            existing = self._leases.get(key)
            if existing is not None and (
                existing.agent_id == request.agent_id
                or (request.lease_id and existing.lease_id == request.lease_id)
            ):
                self._leases.pop(key, None)
            return ConflictEvaluation(
                decision=ConflictDecision.ROLLBACK,
                status="ROLLED_BACK",
                lease_id=request.lease_id,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                holder_agent_id="",
                current_epoch=current_epoch,
                expected_epoch=request.expected_epoch,
                reason=reason,
                used_native=False,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    def release(
        self,
        surface_id: str,
        control_key: str,
        agent_id: str,
        lease_id: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            if self._used_native:
                resp = self._native_call(
                    {
                        "op": "release",
                        "surface_id": surface_id,
                        "control_key": control_key,
                        "agent_id": agent_id,
                        "lease_id": lease_id,
                    }
                )
                if resp is not None:
                    return resp

            key = (surface_id, control_key)
            existing = self._leases.get(key)
            if existing is None:
                return {"ok": False, "status": "LEASE_NOT_FOUND"}
            if existing.agent_id != agent_id or (lease_id and existing.lease_id != lease_id):
                return {
                    "ok": False,
                    "status": "LEASE_CONFLICT",
                    "holder_agent_id": existing.agent_id,
                }
            self._leases.pop(key, None)
            return {"ok": True, "status": "RELEASED"}

    def inspect(self) -> dict[str, Any]:
        with self._lock:
            if self._used_native:
                resp = self._native_call({"op": "inspect"})
                if resp is not None:
                    return resp

            return {
                "ok": True,
                "epochs": {f"{s}:{c}": ep for (s, c), ep in self._epochs.items()},
                "active_leases": [
                    {
                        "lease_id": lease.lease_id,
                        "surface_id": lease.surface_id,
                        "control_key": lease.control_key,
                        "agent_id": lease.agent_id,
                        "mode": lease.mode,
                        "expected_epoch": lease.expected_epoch,
                        "expires_at_ms": lease.expires_at_ms,
                    }
                    for lease in self._leases.values()
                ],
                "used_native": self._used_native,
                "fallback_reason": self._fallback_reason,
            }

    def reset(self) -> dict[str, Any]:
        with self._lock:
            if self._used_native:
                resp = self._native_call({"op": "reset"})
                if resp is not None:
                    return resp

            self._epochs.clear()
            self._leases.clear()
            return {"ok": True, "status": "RESET"}

    def close(self) -> None:
        with self._lock:
            self._disable_native(self._fallback_reason)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()


class SpeculativeActionExecutor:
    """Executes Ghost Hands actions speculatively with pre-warming and rollback safety."""

    def __init__(
        self,
        *,
        fabric: SharedWorldStateFabric | None = None,
        conflict_client: SpeculativeConflictClient | None = None,
        binary_path: str | Path | None = None,
        prefer_native: bool = True,
    ) -> None:
        self._lock = threading.RLock()
        self._owns_fabric = fabric is None
        self._fabric = fabric if fabric is not None else SharedWorldStateFabric(prefer_native=False)
        self._owns_client = conflict_client is None
        self._client = (
            conflict_client
            if conflict_client is not None
            else SpeculativeConflictClient(binary_path=binary_path, prefer_native=prefer_native)
        )

        self._transitions: dict[tuple[str, str], Counter[tuple[str, str]]] = defaultdict(Counter)
        self._prewarm_cache: dict[tuple[str, str], PrewarmedEntry] = {}

        # Metrics
        self._total_executions = 0
        self._commits = 0
        self._serializes = 0
        self._rollbacks = 0
        self._prewarm_hits = 0
        self._prewarm_misses = 0
        self._focus_steal_count = 0
        self._focus_steal_blocked = 0

    @property
    def fabric(self) -> SharedWorldStateFabric:
        return self._fabric

    @property
    def conflict_client(self) -> SpeculativeConflictClient:
        return self._client

    def _atlas_key(self, surface_id: str, control_key: str) -> str:
        return f"prewarm:{surface_id}:{control_key}"

    def _current_epoch(self, surface_id: str, control_key: str) -> int:
        info = self._client.inspect()
        epochs = info.get("epochs")
        if isinstance(epochs, dict):
            return int(epochs.get(f"{surface_id}:{control_key}", 0))
        return 0

    def record_transition(
        self,
        from_surface: str,
        from_control: str,
        to_surface: str,
        to_control: str,
    ) -> None:
        with self._lock:
            self._transitions[(from_surface, from_control)][(to_surface, to_control)] += 1

    def predict_next_targets(
        self,
        surface_id: str,
        control_key: str,
        *,
        top_k: int = 3,
    ) -> list[tuple[str, str]]:
        with self._lock:
            counts = self._transitions.get((surface_id, control_key))
            if not counts:
                return []
            return [target for target, _ in counts.most_common(max(0, int(top_k)))]

    def prewarm_target(
        self,
        surface_id: str,
        control_key: str,
        *,
        resolve_fn: Callable[[str, str], Any],
        ttl_ms: int = 5000,
        source: str = "manual",
        now_ms: int | None = None,
    ) -> PrewarmedEntry:
        ts = _now_ms() if now_ms is None else int(now_ms)
        world_epoch = self._current_epoch(surface_id, control_key)
        resolved = resolve_fn(surface_id, control_key)
        entry = PrewarmedEntry(
            surface_id=surface_id,
            control_key=control_key,
            resolved_payload=resolved,
            world_epoch=world_epoch,
            prewarmed_at_ms=ts,
            ttl_ms=int(ttl_ms),
            source=source,
        )
        with self._lock:
            self._prewarm_cache[(surface_id, control_key)] = entry
        try:
            payload_json = json.dumps(resolved, default=str)
        except TypeError:
            payload_json = json.dumps({"repr": repr(resolved)})
        self._fabric.put_atlas(
            key=self._atlas_key(surface_id, control_key),
            kind="prewarm_target",
            payload_json=payload_json,
            dirty_hash=f"epoch:{world_epoch}",
            author_agent_id="speculative_executor",
            ttl_ms=int(ttl_ms),
            now_ms=ts,
        )
        return entry

    def prewarm_predicted(
        self,
        surface_id: str,
        control_key: str,
        *,
        resolve_fn: Callable[[str, str], Any],
        top_k: int = 3,
        ttl_ms: int = 5000,
    ) -> list[PrewarmedEntry]:
        targets = self.predict_next_targets(surface_id, control_key, top_k=top_k)
        warmed: list[PrewarmedEntry] = []
        for next_surface, next_control in targets:
            warmed.append(
                self.prewarm_target(
                    next_surface,
                    next_control,
                    resolve_fn=resolve_fn,
                    ttl_ms=ttl_ms,
                    source=f"predicted:{surface_id}:{control_key}",
                )
            )
        return warmed

    def invalidate_prewarm(
        self,
        surface_id: str,
        control_key: str | None = None,
    ) -> int:
        removed = 0
        with self._lock:
            if control_key is None:
                keys = [k for k in self._prewarm_cache if k[0] == surface_id]
                for key in keys:
                    self._prewarm_cache.pop(key, None)
                    removed += 1
                    self._fabric.invalidate_atlas(self._atlas_key(key[0], key[1]))
            else:
                if self._prewarm_cache.pop((surface_id, control_key), None) is not None:
                    removed = 1
                self._fabric.invalidate_atlas(self._atlas_key(surface_id, control_key))
        return removed

    def _lookup_prewarm(
        self,
        surface_id: str,
        control_key: str,
        current_epoch: int,
        now_ms: int,
    ) -> PrewarmedEntry | None:
        with self._lock:
            entry = self._prewarm_cache.get((surface_id, control_key))
            if entry is None:
                return None
            if (now_ms - entry.prewarmed_at_ms) > entry.ttl_ms:
                self._prewarm_cache.pop((surface_id, control_key), None)
                return None
            if entry.world_epoch != current_epoch:
                self._prewarm_cache.pop((surface_id, control_key), None)
                return None
            return entry

    def execute_speculative(
        self,
        request: OptimisticLeaseRequest,
        *,
        resolve_fn: Callable[[str, str], Any],
        action_fn: Callable[[Any], Any],
        rollback_fn: Callable[[Any, str], Any] | None = None,
        max_serialize_retries: int = 3,
        retry_delay_s: float = 0.002,
    ) -> SpeculativeExecutionResult:
        t0 = time.perf_counter()
        with self._lock:
            self._total_executions += 1

        # Zero human focus steal guard
        if request.allow_focus_steal or not request.isolated_surface:
            with self._lock:
                self._focus_steal_blocked += 1
                self._rollbacks += 1
            reason = (
                "focus_steal_disallowed"
                if request.allow_focus_steal
                else "non_isolated_surface_disallowed"
            )
            return SpeculativeExecutionResult(
                ok=False,
                decision=ConflictDecision.ROLLBACK,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                epoch_before=request.expected_epoch,
                epoch_after=request.expected_epoch,
                prewarm_hit=False,
                rolled_back=True,
                serialized_retries=0,
                used_native=self._client.used_native,
                fallback_reason=self._client.fallback_reason,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                result=None,
                error=reason,
            )

        now_ms = _now_ms()
        epoch_before = self._current_epoch(request.surface_id, request.control_key)

        # Pre-warmed target lookup
        prewarmed = self._lookup_prewarm(
            request.surface_id,
            request.control_key,
            epoch_before,
            now_ms,
        )
        if prewarmed is not None:
            prewarm_hit = True
            resolved_target = prewarmed.resolved_payload
            with self._lock:
                self._prewarm_hits += 1
        else:
            prewarm_hit = False
            with self._lock:
                self._prewarm_misses += 1
            resolved_target = resolve_fn(request.surface_id, request.control_key)

        # Acquire optimistic lease with bounded deterministic retries on SERIALIZE
        retries = 0
        acquire_eval: ConflictEvaluation | None = None
        for attempt in range(max(0, int(max_serialize_retries)) + 1):
            acquire_eval = self._client.acquire(request, now_ms=_now_ms())
            if acquire_eval.decision != ConflictDecision.SERIALIZE:
                break
            with self._lock:
                self._serializes += 1
            if attempt < max(0, int(max_serialize_retries)):
                retries += 1
                if retry_delay_s > 0:
                    time.sleep(retry_delay_s)

        assert acquire_eval is not None

        if acquire_eval.decision == ConflictDecision.SERIALIZE:
            return SpeculativeExecutionResult(
                ok=False,
                decision=ConflictDecision.SERIALIZE,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                epoch_before=epoch_before,
                epoch_after=acquire_eval.current_epoch,
                prewarm_hit=prewarm_hit,
                rolled_back=False,
                serialized_retries=retries,
                used_native=acquire_eval.used_native,
                fallback_reason=self._client.fallback_reason,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                result=None,
                error=acquire_eval.reason or "serialize_retries_exhausted",
            )

        if acquire_eval.decision == ConflictDecision.ROLLBACK:
            self.invalidate_prewarm(request.surface_id, request.control_key)
            if rollback_fn is not None:
                rollback_fn(resolved_target, acquire_eval.reason)
            with self._lock:
                self._rollbacks += 1
            return SpeculativeExecutionResult(
                ok=False,
                decision=ConflictDecision.ROLLBACK,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                epoch_before=epoch_before,
                epoch_after=acquire_eval.current_epoch,
                prewarm_hit=prewarm_hit,
                rolled_back=True,
                serialized_retries=retries,
                used_native=acquire_eval.used_native,
                fallback_reason=self._client.fallback_reason,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                result=None,
                error=acquire_eval.reason,
            )

        # COMMIT path: execute action and commit optimistic lease
        lease_req = OptimisticLeaseRequest(
            surface_id=request.surface_id,
            control_key=request.control_key,
            agent_id=request.agent_id,
            expected_epoch=request.expected_epoch,
            mode=request.mode,
            ttl_ms=request.ttl_ms,
            lease_id=acquire_eval.lease_id,
            isolated_surface=request.isolated_surface,
            allow_focus_steal=request.allow_focus_steal,
        )

        try:
            action_result = action_fn(resolved_target)
        except Exception as exc:  # noqa: BLE001 - rollback lease on any action failure
            self.invalidate_prewarm(request.surface_id, request.control_key)
            self._client.rollback(lease_req, reason=f"action_error:{exc}")
            if rollback_fn is not None:
                rollback_fn(resolved_target, str(exc))
            with self._lock:
                self._rollbacks += 1
            return SpeculativeExecutionResult(
                ok=False,
                decision=ConflictDecision.ROLLBACK,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                epoch_before=epoch_before,
                epoch_after=self._current_epoch(request.surface_id, request.control_key),
                prewarm_hit=prewarm_hit,
                rolled_back=True,
                serialized_retries=retries,
                used_native=acquire_eval.used_native,
                fallback_reason=self._client.fallback_reason,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                result=None,
                error=str(exc),
            )

        commit_eval = self._client.commit(lease_req, now_ms=_now_ms())
        if commit_eval.decision != ConflictDecision.COMMIT:
            self.invalidate_prewarm(request.surface_id, request.control_key)
            self._client.rollback(lease_req, reason=commit_eval.reason or "commit_conflict")
            if rollback_fn is not None:
                rollback_fn(resolved_target, commit_eval.reason)
            with self._lock:
                self._rollbacks += 1
            return SpeculativeExecutionResult(
                ok=False,
                decision=ConflictDecision.ROLLBACK,
                surface_id=request.surface_id,
                control_key=request.control_key,
                agent_id=request.agent_id,
                epoch_before=epoch_before,
                epoch_after=commit_eval.current_epoch,
                prewarm_hit=prewarm_hit,
                rolled_back=True,
                serialized_retries=retries,
                used_native=commit_eval.used_native,
                fallback_reason=self._client.fallback_reason,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                result=None,
                error=commit_eval.reason,
            )

        with self._lock:
            self._commits += 1
        return SpeculativeExecutionResult(
            ok=True,
            decision=ConflictDecision.COMMIT,
            surface_id=request.surface_id,
            control_key=request.control_key,
            agent_id=request.agent_id,
            epoch_before=epoch_before,
            epoch_after=commit_eval.current_epoch,
            prewarm_hit=prewarm_hit,
            rolled_back=False,
            serialized_retries=retries,
            used_native=commit_eval.used_native,
            fallback_reason=self._client.fallback_reason,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            result=action_result,
            error="",
        )

    def metrics(self) -> SpeculativeExecutorMetrics:
        with self._lock:
            return SpeculativeExecutorMetrics(
                total_executions=self._total_executions,
                commits=self._commits,
                serializes=self._serializes,
                rollbacks=self._rollbacks,
                prewarm_hits=self._prewarm_hits,
                prewarm_misses=self._prewarm_misses,
                focus_steal_count=self._focus_steal_count,
                focus_steal_blocked=self._focus_steal_blocked,
                used_native=self._client.used_native,
                fallback_reason=self._client.fallback_reason,
            )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
        if self._owns_fabric:
            self._fabric.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()
