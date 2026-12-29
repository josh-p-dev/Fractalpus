"""Anti-Fractalpus #1396 Flat Event-Sourced Work-Market Engine.

Provides an append-only, SHA-256 hash-chained event log with optimistic
disjoint-glob lease auctioning (`value / cost` clearing), deterministic
virtual-clock stale-lease reclamation, and an honest head-to-head benchmark
comparing Flat Work-Market dispatch against Hierarchical (L0->L1->L2->L3)
dispatch across both disjoint task pools and coupled DAG workloads.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

GENESIS_HASH = "0" * 64


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _sha256_hex(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def compute_event_hash(
    seq: int,
    prev_hash: str,
    event_type: str,
    payload: dict[str, Any],
) -> str:
    """Compute canonical SHA-256 hash chaining seq, prev_hash, event_type, and payload."""
    return _sha256_hex(
        {
            "seq": seq,
            "prev_hash": prev_hash,
            "event_type": event_type,
            "payload": payload,
        }
    )


def _normalize_glob(pattern: str) -> str:
    norm = pattern.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    while "//" in norm:
        norm = norm.replace("//", "/")
    return norm.rstrip("/")


@lru_cache(maxsize=4096)
def _segment_patterns_overlap(pat_a: str, pat_b: str) -> bool:
    """Exact language-intersection check for two single-segment glob patterns (* and ?)."""
    len_a = len(pat_a)
    len_b = len(pat_b)
    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len_a and j == len_b:
            memo[key] = True
            return True

        res = False
        if i < len_a and pat_a[i] == "*":
            # '*' matches empty string OR consumes one character matched by pat_b
            res = _dp(i + 1, j)
            if not res and j < len_b:
                if pat_b[j] == "*":
                    res = _dp(i, j + 1)
                else:
                    res = _dp(i, j + 1)
        elif j < len_b and pat_b[j] == "*":
            res = _dp(i, j + 1)
            if not res and i < len_a:
                res = _dp(i + 1, j)
        elif i < len_a and j < len_b:
            ch_a = pat_a[i]
            ch_b = pat_b[j]
            if ch_a == "?" or ch_b == "?" or ch_a == ch_b:
                res = _dp(i + 1, j + 1)

        memo[key] = res
        return res

    return _dp(0, 0)


@lru_cache(maxsize=4096)
def _segments_overlap(segs_a: tuple[str, ...], segs_b: tuple[str, ...]) -> bool:
    """Exact intersection check for two normalized path-segment tuples supporting '**'."""
    len_a = len(segs_a)
    len_b = len(segs_b)
    memo: dict[tuple[int, int], bool] = {}

    def _dp(i: int, j: int) -> bool:
        key = (i, j)
        if key in memo:
            return memo[key]
        if i == len_a and j == len_b:
            memo[key] = True
            return True

        res = False
        if i < len_a and segs_a[i] == "**":
            res = _dp(i + 1, j)
            if not res and j < len_b:
                res = _dp(i, j + 1)
        elif j < len_b and segs_b[j] == "**":
            res = _dp(i, j + 1)
            if not res and i < len_a:
                res = _dp(i + 1, j)
        elif i < len_a and j < len_b and _segment_patterns_overlap(segs_a[i], segs_b[j]):
            res = _dp(i + 1, j + 1)

        memo[key] = res
        return res

    return _dp(0, 0)


def globs_overlap(glob_a: str, glob_b: str) -> bool:
    """Return True if two file globs can match any common path or directory containment."""
    norm_a = _normalize_glob(glob_a)
    norm_b = _normalize_glob(glob_b)
    if not norm_a or not norm_b:
        return False
    segs_a = tuple(norm_a.split("/"))
    segs_b = tuple(norm_b.split("/"))
    if _segments_overlap(segs_a, segs_b):
        return True
    # Directory prefix containment: e.g. 'src/a' vs 'src/a/foo.py'
    if _segments_overlap(segs_a + ("**",), segs_b) and "." not in segs_a[-1] and "*" not in segs_a[-1]:
        return True
    return bool(
        _segments_overlap(segs_a, segs_b + ("**",))
        and "." not in segs_b[-1]
        and "*" not in segs_b[-1]
    )


def glob_sets_overlap(globs_a: Sequence[str], globs_b: Sequence[str]) -> bool:
    """Return True if any glob in globs_a overlaps any glob in globs_b."""
    for ga in globs_a:
        for gb in globs_b:
            if globs_overlap(ga, gb):
                return True
    return False


@dataclass(frozen=True)
class TaskPosted:
    seq: int
    prev_hash: str
    event_hash: str
    task_id: str
    globs: tuple[str, ...]
    value: float
    cost: float
    dependencies: tuple[str, ...]
    timestamp: float
    event_type: str = "TaskPosted"

    def payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "globs": list(self.globs),
            "value": self.value,
            "cost": self.cost,
            "dependencies": list(self.dependencies),
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "event_hash": self.event_hash,
            "event_type": self.event_type,
            **self.payload(),
        }


@dataclass(frozen=True)
class LeaseClaimed:
    seq: int
    prev_hash: str
    event_hash: str
    task_id: str
    worker_id: str
    lease_id: str
    globs: tuple[str, ...]
    bid_ratio: float
    expires_at: float
    timestamp: float
    event_type: str = "LeaseClaimed"

    def payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "lease_id": self.lease_id,
            "globs": list(self.globs),
            "bid_ratio": self.bid_ratio,
            "expires_at": self.expires_at,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "event_hash": self.event_hash,
            "event_type": self.event_type,
            **self.payload(),
        }


@dataclass(frozen=True)
class LeaseExpired:
    seq: int
    prev_hash: str
    event_hash: str
    task_id: str
    worker_id: str
    lease_id: str
    reason: str
    timestamp: float
    event_type: str = "LeaseExpired"

    def payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "lease_id": self.lease_id,
            "reason": self.reason,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "event_hash": self.event_hash,
            "event_type": self.event_type,
            **self.payload(),
        }


@dataclass(frozen=True)
class WorkCompleted:
    seq: int
    prev_hash: str
    event_hash: str
    task_id: str
    worker_id: str
    lease_id: str
    result_hash: str
    timestamp: float
    event_type: str = "WorkCompleted"

    def payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "lease_id": self.lease_id,
            "result_hash": self.result_hash,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "event_hash": self.event_hash,
            "event_type": self.event_type,
            **self.payload(),
        }


@dataclass(frozen=True)
class ConflictRejected:
    seq: int
    prev_hash: str
    event_hash: str
    task_id: str
    worker_id: str
    requested_globs: tuple[str, ...]
    conflicting_lease_id: str
    conflicting_globs: tuple[str, ...]
    reason: str
    timestamp: float
    event_type: str = "ConflictRejected"

    def payload(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "worker_id": self.worker_id,
            "requested_globs": list(self.requested_globs),
            "conflicting_lease_id": self.conflicting_lease_id,
            "conflicting_globs": list(self.conflicting_globs),
            "reason": self.reason,
            "timestamp": self.timestamp,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "prev_hash": self.prev_hash,
            "event_hash": self.event_hash,
            "event_type": self.event_type,
            **self.payload(),
        }


MarketEvent = (
    TaskPosted
    | LeaseClaimed
    | LeaseExpired
    | WorkCompleted
    | ConflictRejected
)


@dataclass(frozen=True)
class ChainVerificationResult:
    valid: bool
    event_count: int
    head_hash: str
    failed_seq: int | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "event_count": self.event_count,
            "head_hash": self.head_hash,
            "failed_seq": self.failed_seq,
            "reason": self.reason,
        }


@dataclass
class _TaskRecord:
    task_id: str
    globs: tuple[str, ...]
    value: float
    cost: float
    dependencies: tuple[str, ...]
    status: str = "open"  # open | leased | completed
    active_lease_id: str | None = None
    result_hash: str | None = None

    @property
    def bid_ratio(self) -> float:
        return self.value / self.cost


@dataclass
class _LeaseRecord:
    lease_id: str
    task_id: str
    worker_id: str
    globs: tuple[str, ...]
    expires_at: float


class FlatWorkMarket:
    """Append-only hash-chained flat work-market with optimistic disjoint-glob leases."""

    def __init__(self, initial_time: float = 0.0) -> None:
        self._now: float = float(initial_time)
        self._events: list[MarketEvent] = []
        self._tasks: dict[str, _TaskRecord] = {}
        self._active_leases: dict[str, _LeaseRecord] = {}
        self._lease_counter: int = 0

    @property
    def now(self) -> float:
        return self._now

    @property
    def events(self) -> tuple[MarketEvent, ...]:
        return tuple(self._events)

    @property
    def head_hash(self) -> str:
        return self._events[-1].event_hash if self._events else GENESIS_HASH

    def _next_seq_and_prev(self) -> tuple[int, str]:
        return len(self._events), self.head_hash

    def advance_clock(self, delta: float) -> list[LeaseExpired]:
        """Advance virtual clock by delta (>= 0) and auto-reclaim any expired leases."""
        if delta < 0:
            raise ValueError("Clock delta must be non-negative.")
        self._now = round(self._now + float(delta), 6)
        return self.reclaim_expired_leases()

    def post_task(
        self,
        task_id: str,
        globs: Sequence[str],
        value: float,
        cost: float,
        dependencies: Sequence[str] = (),
    ) -> TaskPosted:
        """Post a new task to the flat work-market."""
        if not task_id:
            raise ValueError("task_id must be non-empty.")
        if task_id in self._tasks:
            raise ValueError(f"Task '{task_id}' already exists.")
        if cost <= 0:
            raise ValueError("Task cost must be strictly positive.")
        if value < 0:
            raise ValueError("Task value must be non-negative.")
        norm_globs = tuple(_normalize_glob(g) for g in globs if _normalize_glob(g))
        if not norm_globs:
            raise ValueError("Task must declare at least one non-empty file glob.")
        deps = tuple(dependencies)

        seq, prev_hash = self._next_seq_and_prev()
        payload = {
            "task_id": task_id,
            "globs": list(norm_globs),
            "value": float(value),
            "cost": float(cost),
            "dependencies": list(deps),
            "timestamp": self._now,
        }
        ev_hash = compute_event_hash(seq, prev_hash, "TaskPosted", payload)
        event = TaskPosted(
            seq=seq,
            prev_hash=prev_hash,
            event_hash=ev_hash,
            task_id=task_id,
            globs=norm_globs,
            value=float(value),
            cost=float(cost),
            dependencies=deps,
            timestamp=self._now,
        )
        self._events.append(event)
        self._tasks[task_id] = _TaskRecord(
            task_id=task_id,
            globs=norm_globs,
            value=float(value),
            cost=float(cost),
            dependencies=deps,
        )
        return event

    def reclaim_expired_leases(self) -> list[LeaseExpired]:
        """Expire all leases whose expires_at <= now, releasing glob locks deterministically."""
        expired = sorted(
            (lease for lease in self._active_leases.values() if self._now >= lease.expires_at),
            key=lambda item: (item.expires_at, item.lease_id),
        )
        emitted: list[LeaseExpired] = []
        for lease in expired:
            del self._active_leases[lease.lease_id]
            task = self._tasks[lease.task_id]
            if task.status == "leased" and task.active_lease_id == lease.lease_id:
                task.status = "open"
                task.active_lease_id = None
            seq, prev_hash = self._next_seq_and_prev()
            payload = {
                "task_id": lease.task_id,
                "worker_id": lease.worker_id,
                "lease_id": lease.lease_id,
                "reason": "lease_ttl_expired",
                "timestamp": self._now,
            }
            ev_hash = compute_event_hash(seq, prev_hash, "LeaseExpired", payload)
            ev = LeaseExpired(
                seq=seq,
                prev_hash=prev_hash,
                event_hash=ev_hash,
                task_id=lease.task_id,
                worker_id=lease.worker_id,
                lease_id=lease.lease_id,
                reason="lease_ttl_expired",
                timestamp=self._now,
            )
            self._events.append(ev)
            emitted.append(ev)
        return emitted

    def _dependencies_satisfied(self, task: _TaskRecord) -> bool:
        return all(
            dep in self._tasks and self._tasks[dep].status == "completed"
            for dep in task.dependencies
        )

    def _find_conflicting_lease(self, globs: Sequence[str]) -> _LeaseRecord | None:
        for lease_id in sorted(self._active_leases.keys()):
            lease = self._active_leases[lease_id]
            if glob_sets_overlap(globs, lease.globs):
                return lease
        return None

    def eligible_tasks(self) -> list[str]:
        """Return open tasks with satisfied dependencies, ordered by descending value/cost."""
        ready = [
            t
            for t in self._tasks.values()
            if t.status == "open" and self._dependencies_satisfied(t)
        ]
        ready.sort(key=lambda t: (-t.bid_ratio, t.task_id))
        return [t.task_id for t in ready]

    def claim_lease(
        self,
        worker_id: str,
        task_id: str | None = None,
        ttl: float = 30.0,
    ) -> LeaseClaimed | ConflictRejected:
        """Optimistically claim a disjoint-glob lease for a task (or highest value/cost task)."""
        if ttl <= 0:
            raise ValueError("Lease TTL must be strictly positive.")
        self.reclaim_expired_leases()

        if task_id is None:
            candidates = self.eligible_tasks()
            if not candidates:
                raise LookupError("No eligible open tasks available to claim.")
            chosen: _TaskRecord | None = None
            for cid in candidates:
                cand = self._tasks[cid]
                if self._find_conflicting_lease(cand.globs) is None:
                    chosen = cand
                    break
            if chosen is None:
                chosen = self._tasks[candidates[0]]
            task = chosen
        else:
            if task_id not in self._tasks:
                raise KeyError(f"Unknown task_id '{task_id}'.")
            task = self._tasks[task_id]
            if task.status == "completed":
                raise ValueError(f"Task '{task_id}' is already completed.")
            if task.status == "leased" and task.active_lease_id in self._active_leases:
                conflict = self._active_leases[task.active_lease_id]
                return self._record_conflict(
                    task=task,
                    worker_id=worker_id,
                    conflict=conflict,
                    reason="task_already_leased",
                )
            if not self._dependencies_satisfied(task):
                raise ValueError(f"Task '{task_id}' has unsatisfied dependencies.")

        conflict = self._find_conflicting_lease(task.globs)
        if conflict is not None:
            return self._record_conflict(
                task=task,
                worker_id=worker_id,
                conflict=conflict,
                reason="overlapping_file_globs",
            )

        self._lease_counter += 1
        lease_id = f"lease-{self._lease_counter:06d}"
        expires_at = round(self._now + float(ttl), 6)
        bid_ratio = round(task.bid_ratio, 6)

        seq, prev_hash = self._next_seq_and_prev()
        payload = {
            "task_id": task.task_id,
            "worker_id": worker_id,
            "lease_id": lease_id,
            "globs": list(task.globs),
            "bid_ratio": bid_ratio,
            "expires_at": expires_at,
            "timestamp": self._now,
        }
        ev_hash = compute_event_hash(seq, prev_hash, "LeaseClaimed", payload)
        event = LeaseClaimed(
            seq=seq,
            prev_hash=prev_hash,
            event_hash=ev_hash,
            task_id=task.task_id,
            worker_id=worker_id,
            lease_id=lease_id,
            globs=task.globs,
            bid_ratio=bid_ratio,
            expires_at=expires_at,
            timestamp=self._now,
        )
        self._events.append(event)
        self._active_leases[lease_id] = _LeaseRecord(
            lease_id=lease_id,
            task_id=task.task_id,
            worker_id=worker_id,
            globs=task.globs,
            expires_at=expires_at,
        )
        task.status = "leased"
        task.active_lease_id = lease_id
        return event

    def _record_conflict(
        self,
        *,
        task: _TaskRecord,
        worker_id: str,
        conflict: _LeaseRecord,
        reason: str,
    ) -> ConflictRejected:
        seq, prev_hash = self._next_seq_and_prev()
        payload = {
            "task_id": task.task_id,
            "worker_id": worker_id,
            "requested_globs": list(task.globs),
            "conflicting_lease_id": conflict.lease_id,
            "conflicting_globs": list(conflict.globs),
            "reason": reason,
            "timestamp": self._now,
        }
        ev_hash = compute_event_hash(seq, prev_hash, "ConflictRejected", payload)
        event = ConflictRejected(
            seq=seq,
            prev_hash=prev_hash,
            event_hash=ev_hash,
            task_id=task.task_id,
            worker_id=worker_id,
            requested_globs=task.globs,
            conflicting_lease_id=conflict.lease_id,
            conflicting_globs=conflict.globs,
            reason=reason,
            timestamp=self._now,
        )
        self._events.append(event)
        return event

    def clear_auction(
        self,
        worker_ids: Sequence[str],
        ttl: float = 30.0,
    ) -> list[LeaseClaimed | ConflictRejected]:
        """Clear highest value/cost eligible tasks across the given worker_ids."""
        self.reclaim_expired_leases()
        results: list[LeaseClaimed | ConflictRejected] = []
        for worker_id in worker_ids:
            if not self.eligible_tasks():
                break
            results.append(self.claim_lease(worker_id=worker_id, task_id=None, ttl=ttl))
        return results

    def complete_work(
        self,
        worker_id: str,
        lease_id: str,
        result_hash: str,
    ) -> WorkCompleted:
        """Complete a leased task and release its glob locks."""
        self.reclaim_expired_leases()
        if lease_id not in self._active_leases:
            raise KeyError(f"Lease '{lease_id}' is not active (expired or unknown).")
        lease = self._active_leases[lease_id]
        if lease.worker_id != worker_id:
            raise PermissionError(
                f"Lease '{lease_id}' is owned by '{lease.worker_id}', not '{worker_id}'."
            )
        del self._active_leases[lease_id]
        task = self._tasks[lease.task_id]
        task.status = "completed"
        task.active_lease_id = None
        task.result_hash = result_hash

        seq, prev_hash = self._next_seq_and_prev()
        payload = {
            "task_id": lease.task_id,
            "worker_id": worker_id,
            "lease_id": lease_id,
            "result_hash": result_hash,
            "timestamp": self._now,
        }
        ev_hash = compute_event_hash(seq, prev_hash, "WorkCompleted", payload)
        event = WorkCompleted(
            seq=seq,
            prev_hash=prev_hash,
            event_hash=ev_hash,
            task_id=lease.task_id,
            worker_id=worker_id,
            lease_id=lease_id,
            result_hash=result_hash,
            timestamp=self._now,
        )
        self._events.append(event)
        return event

    def verify_chain(self) -> ChainVerificationResult:
        """Verify SHA-256 hash chain integrity from genesis to head; fail closed on tampering."""
        expected_prev = GENESIS_HASH
        for idx, event in enumerate(self._events):
            if event.seq != idx:
                return ChainVerificationResult(
                    valid=False,
                    event_count=len(self._events),
                    head_hash=self.head_hash,
                    failed_seq=idx,
                    reason=f"sequence_mismatch: expected {idx}, got {event.seq}",
                )
            if event.prev_hash != expected_prev:
                return ChainVerificationResult(
                    valid=False,
                    event_count=len(self._events),
                    head_hash=self.head_hash,
                    failed_seq=idx,
                    reason="prev_hash_mismatch",
                )
            recomputed = compute_event_hash(
                event.seq,
                event.prev_hash,
                event.event_type,
                event.payload(),
            )
            if event.event_hash != recomputed:
                return ChainVerificationResult(
                    valid=False,
                    event_count=len(self._events),
                    head_hash=self.head_hash,
                    failed_seq=idx,
                    reason="event_hash_tampered",
                )
            expected_prev = event.event_hash

        return ChainVerificationResult(
            valid=True,
            event_count=len(self._events),
            head_hash=expected_prev,
        )

    def snapshot_state(self) -> dict[str, Any]:
        """Return deterministic canonical state snapshot."""
        return {
            "now": self._now,
            "tasks": {
                tid: {
                    "globs": list(t.globs),
                    "value": t.value,
                    "cost": t.cost,
                    "dependencies": list(t.dependencies),
                    "status": t.status,
                    "active_lease_id": t.active_lease_id,
                    "result_hash": t.result_hash,
                }
                for tid, t in sorted(self._tasks.items())
            },
            "active_leases": {
                lid: {
                    "task_id": lease.task_id,
                    "worker_id": lease.worker_id,
                    "globs": list(lease.globs),
                    "expires_at": lease.expires_at,
                }
                for lid, lease in sorted(self._active_leases.items())
            },
            "event_count": len(self._events),
            "head_hash": self.head_hash,
        }

    def state_hash(self) -> str:
        return _sha256_hex(self.snapshot_state())


@dataclass(frozen=True)
class WorkloadBenchmarkMetrics:
    workload_kind: str
    task_count: int
    flat_dispatch_overhead_ms: float
    hierarchy_dispatch_overhead_ms: float
    flat_total_latency_ms: float
    hierarchy_total_latency_ms: float
    flat_conflicts: int
    hierarchy_conflicts: int
    flat_retries: int
    hierarchy_retries: int
    winner: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "workload_kind": self.workload_kind,
            "task_count": self.task_count,
            "flat_dispatch_overhead_ms": self.flat_dispatch_overhead_ms,
            "hierarchy_dispatch_overhead_ms": self.hierarchy_dispatch_overhead_ms,
            "flat_total_latency_ms": self.flat_total_latency_ms,
            "hierarchy_total_latency_ms": self.hierarchy_total_latency_ms,
            "flat_conflicts": self.flat_conflicts,
            "hierarchy_conflicts": self.hierarchy_conflicts,
            "flat_retries": self.flat_retries,
            "hierarchy_retries": self.hierarchy_retries,
            "winner": self.winner,
        }


@dataclass(frozen=True)
class BenchmarkResult:
    disjoint: WorkloadBenchmarkMetrics
    coupled: WorkloadBenchmarkMetrics
    flat_wins_disjoint: bool
    hierarchy_wins_coupled: bool
    honest_verdict: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "disjoint": self.disjoint.to_dict(),
            "coupled": self.coupled.to_dict(),
            "flat_wins_disjoint": self.flat_wins_disjoint,
            "hierarchy_wins_coupled": self.hierarchy_wins_coupled,
            "honest_verdict": self.honest_verdict,
        }


def _default_disjoint_tasks() -> list[dict[str, Any]]:
    return [
        {
            "task_id": f"disjoint-{i:02d}",
            "globs": [f"pkg/mod_{i:02d}/*.py"],
            "value": float(10 + (i % 5) * 4),
            "cost": float(2 + (i % 3)),
            "dependencies": [],
            "exec_ms": 20.0,
        }
        for i in range(12)
    ]


def _default_coupled_tasks() -> list[dict[str, Any]]:
    """Coupled multi-stage DAG with shared integration globs."""
    tasks: list[dict[str, Any]] = []
    # 3 stages x 3 tasks sharing integration globs across stages
    for stage in range(3):
        prev_stage_ids = [f"coupled-s{stage - 1}-t{k}" for k in range(3)] if stage > 0 else []
        for k in range(3):
            tasks.append(
                {
                    "task_id": f"coupled-s{stage}-t{k}",
                    "globs": [f"core/stage_{stage}/*.py", "core/shared_schema.py"],
                    "value": float(25 - stage * 3 + k),
                    "cost": 5.0,
                    "dependencies": prev_stage_ids,
                    "exec_ms": 25.0,
                }
            )
    return tasks


def _simulate_workload(
    workload_kind: str,
    task_specs: Sequence[dict[str, Any]],
    worker_count: int,
) -> WorkloadBenchmarkMetrics:
    # 1. Flat Work-Market simulation (1-hop direct auction, optimistic glob claiming)
    market = FlatWorkMarket(initial_time=0.0)
    exec_ms_map: dict[str, float] = {}
    for spec in task_specs:
        market.post_task(
            task_id=str(spec["task_id"]),
            globs=list(spec["globs"]),
            value=float(spec["value"]),
            cost=float(spec["cost"]),
            dependencies=list(spec.get("dependencies", ())),
        )
        exec_ms_map[str(spec["task_id"])] = float(spec.get("exec_ms", 20.0))

    workers = [f"worker-{i}" for i in range(max(1, worker_count))]
    flat_conflicts = 0
    flat_retries = 0
    flat_dispatch_overhead_ms = 0.0
    flat_total_latency_ms = 0.0
    flat_hop_ms = 2.0
    conflict_retry_penalty_ms = 18.0

    completed_count = 0
    total_tasks = len(task_specs)
    safety_rounds = total_tasks * 6 + 10
    rounds = 0
    while completed_count < total_tasks and rounds < safety_rounds:
        rounds += 1
        eligible = market.eligible_tasks()
        if not eligible:
            break
        active_round_leases: list[LeaseClaimed] = []
        # In flat optimistic dispatch, workers race over currently eligible tasks
        for idx, wid in enumerate(workers):
            if idx >= len(eligible):
                break
            target_tid = eligible[idx]
            flat_dispatch_overhead_ms += flat_hop_ms
            res = market.claim_lease(worker_id=wid, task_id=target_tid, ttl=60.0)
            if isinstance(res, LeaseClaimed):
                active_round_leases.append(res)
            else:
                flat_conflicts += 1
                flat_retries += 1
                flat_dispatch_overhead_ms += conflict_retry_penalty_ms

        if not active_round_leases:
            break
        round_exec = max(exec_ms_map[lease.task_id] for lease in active_round_leases)
        flat_total_latency_ms += round_exec + flat_hop_ms
        market.advance_clock(round_exec / 1000.0)
        for lease in active_round_leases:
            market.complete_work(
                worker_id=lease.worker_id,
                lease_id=lease.lease_id,
                result_hash=_sha256_hex({"task_id": lease.task_id, "worker": lease.worker_id}),
            )
            completed_count += 1

    flat_total_latency_ms += flat_retries * conflict_retry_penalty_ms

    # 2. Hierarchical (L0 -> L1 -> L2 -> L3) simulation:
    # Upfront DAG planning + tier handoff overhead, but zero optimistic glob conflicts
    # because L1/L2 explicitly sequence overlapping-glob tasks and batch shared-schema edits.
    tier_handoff_ms = 14.0  # L0->L1->L2->L3 coordination overhead per wave
    per_task_review_ms = 6.0
    # Compute topological waves
    remaining = {str(s["task_id"]): dict(s) for s in task_specs}
    done: set[str] = set()
    waves: list[list[dict[str, Any]]] = []
    while remaining:
        ready_wave = [
            spec
            for spec in remaining.values()
            if all(dep in done for dep in spec.get("dependencies", ()))
        ]
        if not ready_wave:
            break
        waves.append(ready_wave)
        for spec in ready_wave:
            tid = str(spec["task_id"])
            done.add(tid)
            del remaining[tid]

    hierarchy_dispatch_overhead_ms = 0.0
    hierarchy_total_latency_ms = 0.0
    for wave in waves:
        hierarchy_dispatch_overhead_ms += tier_handoff_ms + len(wave) * per_task_review_ms
        # Within a wave, hierarchy batches shared-glob tasks into a single coordinated
        # integration pass rather than letting workers collide optimistically.
        has_shared_globs = any(
            glob_sets_overlap(wave[i]["globs"], wave[j]["globs"])
            for i in range(len(wave))
            for j in range(i + 1, len(wave))
        )
        if has_shared_globs:
            # Coordinated batching: 1.25x single-task exec instead of N serial retries
            wave_exec = max(float(s.get("exec_ms", 20.0)) for s in wave) * 1.25
        else:
            batches = (len(wave) + max(1, worker_count) - 1) // max(1, worker_count)
            wave_exec = batches * max(float(s.get("exec_ms", 20.0)) for s in wave)
        hierarchy_total_latency_ms += tier_handoff_ms + len(wave) * per_task_review_ms + wave_exec

    winner = (
        "flat_work_market"
        if flat_total_latency_ms < hierarchy_total_latency_ms
        else "hierarchical_l0_l3"
    )
    return WorkloadBenchmarkMetrics(
        workload_kind=workload_kind,
        task_count=total_tasks,
        flat_dispatch_overhead_ms=round(flat_dispatch_overhead_ms, 3),
        hierarchy_dispatch_overhead_ms=round(hierarchy_dispatch_overhead_ms, 3),
        flat_total_latency_ms=round(flat_total_latency_ms, 3),
        hierarchy_total_latency_ms=round(hierarchy_total_latency_ms, 3),
        flat_conflicts=flat_conflicts,
        hierarchy_conflicts=0,
        flat_retries=flat_retries,
        hierarchy_retries=0,
        winner=winner,
    )


def benchmark_vs_hierarchy(
    disjoint_tasks: Sequence[dict[str, Any]] | None = None,
    coupled_tasks: Sequence[dict[str, Any]] | None = None,
    worker_count: int = 4,
) -> BenchmarkResult:
    """Honest head-to-head benchmark: Flat Work-Market vs Hierarchical L0->L3 Dispatch."""
    d_specs = list(disjoint_tasks) if disjoint_tasks is not None else _default_disjoint_tasks()
    c_specs = list(coupled_tasks) if coupled_tasks is not None else _default_coupled_tasks()

    disjoint_metrics = _simulate_workload("disjoint_pool", d_specs, worker_count=worker_count)
    coupled_metrics = _simulate_workload("coupled_dag", c_specs, worker_count=worker_count)

    flat_wins_disjoint = (
        disjoint_metrics.winner == "flat_work_market"
        and disjoint_metrics.flat_dispatch_overhead_ms
        < disjoint_metrics.hierarchy_dispatch_overhead_ms
    )
    hierarchy_wins_coupled = coupled_metrics.winner == "hierarchical_l0_l3"

    if flat_wins_disjoint and hierarchy_wins_coupled:
        verdict = (
            "Hybrid adaptive topology confirmed: Flat Work-Market wins disjoint task pools "
            "with lower dispatch overhead, while Hierarchical L0->L3 wins tightly coupled "
            "shared-glob DAGs by eliminating speculative contention."
        )
    else:
        verdict = (
            f"Mixed outcome: disjoint_winner={disjoint_metrics.winner}, "
            f"coupled_winner={coupled_metrics.winner}."
        )

    return BenchmarkResult(
        disjoint=disjoint_metrics,
        coupled=coupled_metrics,
        flat_wins_disjoint=flat_wins_disjoint,
        hierarchy_wins_coupled=hierarchy_wins_coupled,
        honest_verdict=verdict,
    )
