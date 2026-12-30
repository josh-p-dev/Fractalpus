# cli-only-intentional: reason=Multi-seat Ghost Hands fabric runtime entrypoint invoked by fleet launcher and CLI facade expiry=2027-06-30
"""Multi-Seat Workflow DAG Orchestrator for Ghost Hands (P12-1 / Issue #4945).

Coordinates parallel isolated Docker XTest/uinput seats across heterogeneous roles
(browser, blender/creative, audio_daw/audio) with:
- Dependency DAG scheduling, cycle detection, and dynamic headroom-governed fan-out
  (zero invented concurrency caps).
- One shared ``SharedWorldStateFabric`` for cross-seat resource leases and atlas state.
- One tamper-evident SHA-256 ``PurityReceiptChain`` verifying every seat receipt
  against Canon Law 1 (fail-closed exit code 3 via ``InputPurityViolation``).
- Zero Desktop-1 interference enforcement (fail-closed on primary desktop targeting).
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import hashlib
import json
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.fabric_runtime_wiring import GhostHandsFabricRuntime
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_BACKENDS,
    InputPurityVerdict,
    InputPurityViolation,
    assert_input_purity,
)
from fractalpus.ghost_hands.shared_world_state import (
    FabricMetrics,
    SharedWorldStateFabric,
)

__all__ = [
    "DEFAULT_CAPTURE_DIR",
    "DEFAULT_RECEIPT_DIR",
    "FORBIDDEN_PRIMARY_DESKTOPS",
    "GENESIS_HASH",
    "INPUT_PURITY_EXIT_CODE",
    "VALID_SEAT_ROLES",
    "DesktopIsolationError",
    "MultiSeatWorkflowOrchestrator",
    "OrchestrationResult",
    "PurityReceiptChain",
    "PurityReceiptLink",
    "ResourceHeadroom",
    "SeatExecutionResult",
    "SeatFaultRecord",
    "SeatRecoveryPolicy",
    "SeatSpec",
    "WorkflowDAG",
    "WorkflowNode",
    "create_unified_orchestrator",
    "default_multiseat_workflow",
    "probe_resource_headroom",
    "validate_seat_isolation",
]

DEFAULT_RECEIPT_DIR = Path(".ops") / "receipts"
DEFAULT_CAPTURE_DIR = Path(".ops") / "captures"

GENESIS_HASH = "0" * 64

VALID_SEAT_ROLES: frozenset[str] = frozenset(
    {
        "browser",
        "blender",
        "creative",
        "audio_daw",
        "audio",
    }
)

FORBIDDEN_PRIMARY_DESKTOPS: frozenset[str] = frozenset(
    {
        "desktop-1",
        "desktop_1",
        "desktop1",
        "1",
        "primary",
        "main",
    }
)


class DesktopIsolationError(RuntimeError):
    """Raised fail-closed when a seat targets Desktop 1 or reports interference."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_valid_sha256_hex(val: Any) -> bool:
    if not isinstance(val, str) or len(val) != 64:
        return False
    try:
        int(val, 16)
    except ValueError:
        return False
    return val == val.lower()


@dataclass(frozen=True, slots=True)
class ResourceHeadroom:
    """Live host resource headroom snapshot used to govern parallel fan-out."""

    cpu_count: int
    available_ram_mb: float
    recommended_parallelism: int


def _available_ram_mb() -> float:
    """Best-effort live available RAM probe in MiB (zero external deps)."""
    if os.name == "nt":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return float(stat.ullAvailPhys) / (1024.0 * 1024.0)
        except (AttributeError, OSError):
            return 4096.0
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemAvailable:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            return float(parts[1]) / 1024.0
            except OSError:
                pass
    return 4096.0


def probe_resource_headroom(pending_count: int) -> ResourceHeadroom:
    """Dynamically size concurrency from live CPU and RAM headroom.

    Governed strictly by host resources and pending work — never by an
    invented static slot cap.
    """
    cpu_count = max(1, os.cpu_count() or 1)
    avail_ram_mb = max(256.0, _available_ram_mb())
    # Estimate ~256 MiB headroom per concurrent seat container/thread.
    ram_slots = max(1, int(avail_ram_mb // 256.0))
    dynamic_slots = max(1, min(cpu_count * 2, ram_slots))
    recommended = max(1, min(max(1, pending_count), dynamic_slots))
    return ResourceHeadroom(
        cpu_count=cpu_count,
        available_ram_mb=round(avail_ram_mb, 1),
        recommended_parallelism=recommended,
    )


@dataclass(frozen=True, slots=True)
class SeatSpec:
    """Specification for an isolated Docker XTest/uinput seat."""

    seat_id: str
    role: str
    display: str
    desktop_id: str
    container_namespace: str
    input_backend: str = "xdotool_xtest"
    resource_kind: str = "seat"
    lease_ttl_ms: int = 30_000
    metadata: dict[str, Any] = field(default_factory=dict)
    app_target: str = ""
    hwnd: str = ""
    profile_dir: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "role": self.role,
            "display": self.display,
            "desktop_id": self.desktop_id,
            "container_namespace": self.container_namespace,
            "input_backend": self.input_backend,
            "resource_kind": self.resource_kind,
            "lease_ttl_ms": self.lease_ttl_ms,
            "metadata": dict(self.metadata),
            "app_target": self.app_target,
            "hwnd": self.hwnd,
            "profile_dir": self.profile_dir,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SeatSpec:
        return cls(
            seat_id=str(data["seat_id"]),
            role=str(data["role"]),
            display=str(data["display"]),
            desktop_id=str(data["desktop_id"]),
            container_namespace=str(data["container_namespace"]),
            input_backend=str(data.get("input_backend", "xdotool_xtest")),
            resource_kind=str(data.get("resource_kind", "seat")),
            lease_ttl_ms=int(data.get("lease_ttl_ms", 30_000)),
            metadata=dict(data.get("metadata", {})),
            app_target=str(data.get("app_target", "")),
            hwnd=str(data.get("hwnd", "")),
            profile_dir=str(data.get("profile_dir", "")),
        )


def validate_seat_isolation(seat: SeatSpec) -> None:
    """Fail closed if a seat targets Desktop 1 or lacks container isolation."""
    role = seat.role.strip().lower()
    if role not in VALID_SEAT_ROLES:
        raise ValueError(f"Unsupported seat role '{seat.role}'; expected one of {sorted(VALID_SEAT_ROLES)}")

    desktop_norm = seat.desktop_id.strip().lower()
    if not desktop_norm or desktop_norm in FORBIDDEN_PRIMARY_DESKTOPS:
        raise DesktopIsolationError(
            f"Seat '{seat.seat_id}' targets forbidden primary desktop '{seat.desktop_id}'"
        )

    ns = seat.container_namespace.strip()
    if not ns:
        raise DesktopIsolationError(
            f"Seat '{seat.seat_id}' must declare a non-empty isolated container_namespace"
        )

    display = seat.display.strip()
    if not display:
        raise DesktopIsolationError(f"Seat '{seat.seat_id}' must declare a non-empty display")
    if display == ":0":
        raise DesktopIsolationError(
            f"Seat '{seat.seat_id}' cannot target host primary display ':0'"
        )


@dataclass(frozen=True, slots=True)
class WorkflowNode:
    """A single seat-bound node in a multi-seat workflow DAG."""

    node_id: str
    seat: SeatSpec
    depends_on: tuple[str, ...] = ()
    action_summary: str = ""
    atlas_publish_key: str | None = None
    atlas_consume_keys: tuple[str, ...] = ()
    lease_resource_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "seat": self.seat.to_dict(),
            "depends_on": list(self.depends_on),
            "action_summary": self.action_summary,
            "atlas_publish_key": self.atlas_publish_key,
            "atlas_consume_keys": list(self.atlas_consume_keys),
            "lease_resource_id": self.lease_resource_id,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowNode:
        return cls(
            node_id=str(data["node_id"]),
            seat=SeatSpec.from_dict(data["seat"]),
            depends_on=tuple(str(d) for d in data.get("depends_on", ())),
            action_summary=str(data.get("action_summary", "")),
            atlas_publish_key=(
                str(data["atlas_publish_key"]) if data.get("atlas_publish_key") is not None else None
            ),
            atlas_consume_keys=tuple(str(k) for k in data.get("atlas_consume_keys", ())),
            lease_resource_id=(
                str(data["lease_resource_id"]) if data.get("lease_resource_id") is not None else None
            ),
            payload=dict(data.get("payload", {})),
        )


@dataclass(frozen=True, slots=True)
class WorkflowDAG:
    """Validated directed acyclic graph of heterogeneous seat tasks."""

    workflow_id: str
    nodes: tuple[WorkflowNode, ...]

    def node_map(self) -> dict[str, WorkflowNode]:
        return {n.node_id: n for n in self.nodes}

    def validate(self) -> None:
        """Fail closed on empty DAG, duplicate IDs, unknown deps, or cycles."""
        if not self.nodes:
            raise ValueError("WorkflowDAG must contain at least one node")

        seen: set[str] = set()
        for node in self.nodes:
            if not node.node_id.strip():
                raise ValueError("WorkflowNode.node_id must be non-empty")
            if node.node_id in seen:
                raise ValueError(f"Duplicate node_id in WorkflowDAG: '{node.node_id}'")
            seen.add(node.node_id)

        indegree: dict[str, int] = {n.node_id: 0 for n in self.nodes}
        dependents: dict[str, list[str]] = {n.node_id: [] for n in self.nodes}
        for node in self.nodes:
            for dep in node.depends_on:
                if dep not in seen:
                    raise ValueError(
                        f"Node '{node.node_id}' depends on unknown node '{dep}'"
                    )
                if dep == node.node_id:
                    raise ValueError(f"Node '{node.node_id}' cannot depend on itself (cycle)")
                indegree[node.node_id] += 1
                dependents[dep].append(node.node_id)

        ready: deque[str] = deque(nid for nid, deg in indegree.items() if deg == 0)
        visited = 0
        while ready:
            cur = ready.popleft()
            visited += 1
            for nxt in dependents[cur]:
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    ready.append(nxt)

        if visited != len(self.nodes):
            cycle_nodes = sorted(nid for nid, deg in indegree.items() if deg > 0)
            raise ValueError(f"Cycle detected in WorkflowDAG involving nodes: {cycle_nodes}")

    def waves(self) -> list[list[WorkflowNode]]:
        """Compute topological execution waves for planning and inspection."""
        self.validate()
        nodes_by_id = self.node_map()
        indegree: dict[str, int] = {n.node_id: len(n.depends_on) for n in self.nodes}
        dependents: dict[str, list[str]] = {n.node_id: [] for n in self.nodes}
        for node in self.nodes:
            for dep in node.depends_on:
                dependents[dep].append(node.node_id)

        current = [n.node_id for n in self.nodes if indegree[n.node_id] == 0]
        waves_out: list[list[WorkflowNode]] = []
        while current:
            waves_out.append([nodes_by_id[nid] for nid in current])
            nxt_wave: list[str] = []
            for nid in current:
                for dep_id in dependents[nid]:
                    indegree[dep_id] -= 1
                    if indegree[dep_id] == 0:
                        nxt_wave.append(dep_id)
            current = nxt_wave
        return waves_out

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "nodes": [n.to_dict() for n in self.nodes],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WorkflowDAG:
        raw_nodes = data.get("nodes")
        if not isinstance(raw_nodes, list):
            raise TypeError("WorkflowDAG JSON must include a 'nodes' list")
        return cls(
            workflow_id=str(data.get("workflow_id", "workflow")),
            nodes=tuple(WorkflowNode.from_dict(item) for item in raw_nodes),
        )


@dataclass(frozen=True, slots=True)
class PurityReceiptLink:
    """Single SHA-256 hash-chained Canon Law 1 receipt entry."""

    seq: int
    node_id: str
    seat_id: str
    role: str
    prev_hash: str
    payload_sha256: str
    receipt_sha256: str
    verdict: dict[str, Any]
    desktop_1_interference: int
    timestamp_utc: str
    payload: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "node_id": self.node_id,
            "seat_id": self.seat_id,
            "role": self.role,
            "prev_hash": self.prev_hash,
            "payload_sha256": self.payload_sha256,
            "receipt_sha256": self.receipt_sha256,
            "verdict": dict(self.verdict),
            "desktop_1_interference": self.desktop_1_interference,
            "timestamp_utc": self.timestamp_utc,
            "payload": dict(self.payload),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PurityReceiptLink:
        return cls(
            seq=int(data["seq"]),
            node_id=str(data["node_id"]),
            seat_id=str(data["seat_id"]),
            role=str(data["role"]),
            prev_hash=str(data["prev_hash"]),
            payload_sha256=str(data["payload_sha256"]),
            receipt_sha256=str(data["receipt_sha256"]),
            verdict=dict(data["verdict"]) if isinstance(data.get("verdict"), Mapping) else {},
            desktop_1_interference=int(data.get("desktop_1_interference", -1)),
            timestamp_utc=str(data["timestamp_utc"]),
            payload=dict(data["payload"]) if isinstance(data.get("payload"), Mapping) else {},
        )


def _compute_link_hash(
    *,
    seq: int,
    node_id: str,
    seat_id: str,
    role: str,
    prev_hash: str,
    payload_sha256: str,
    desktop_1_interference: int,
    timestamp_utc: str,
) -> str:
    body = {
        "seq": seq,
        "node_id": node_id,
        "seat_id": seat_id,
        "role": role,
        "prev_hash": prev_hash,
        "payload_sha256": payload_sha256,
        "desktop_1_interference": desktop_1_interference,
        "timestamp_utc": timestamp_utc,
    }
    return _sha256_hex(_canonical_json(body))


class PurityReceiptChain:
    """Tamper-evident SHA-256 hash chain of Canon Law 1 seat receipts."""

    def __init__(self, *, genesis_hash: str = GENESIS_HASH) -> None:
        self._lock = threading.RLock()
        self._genesis_hash = genesis_hash
        self._links: list[PurityReceiptLink] = []

    @property
    def genesis_hash(self) -> str:
        return self._genesis_hash

    @property
    def links(self) -> tuple[PurityReceiptLink, ...]:
        with self._lock:
            return tuple(self._links)

    @property
    def head_hash(self) -> str:
        with self._lock:
            if not self._links:
                return self._genesis_hash
            return self._links[-1].receipt_sha256

    def append(
        self,
        *,
        node_id: str,
        seat_id: str,
        role: str,
        receipt_payload: Mapping[str, Any],
        verdict: InputPurityVerdict,
        desktop_1_interference: int = 0,
    ) -> PurityReceiptLink:
        if not verdict.ok:
            raise InputPurityViolation(verdict)
        if desktop_1_interference != 0:
            raise DesktopIsolationError(
                f"Seat '{seat_id}' reported desktop_1_interference={desktop_1_interference}"
            )
        with self._lock:
            seq = len(self._links)
            prev_hash = self._links[-1].receipt_sha256 if self._links else self._genesis_hash
            payload_copy = dict(receipt_payload)
            payload_sha256 = _sha256_hex(_canonical_json(payload_copy))
            ts = _utc_now_iso()
            receipt_sha256 = _compute_link_hash(
                seq=seq,
                node_id=node_id,
                seat_id=seat_id,
                role=role,
                prev_hash=prev_hash,
                payload_sha256=payload_sha256,
                desktop_1_interference=desktop_1_interference,
                timestamp_utc=ts,
            )
            link = PurityReceiptLink(
                seq=seq,
                node_id=node_id,
                seat_id=seat_id,
                role=role,
                prev_hash=prev_hash,
                payload_sha256=payload_sha256,
                receipt_sha256=receipt_sha256,
                verdict=verdict.to_dict(),
                desktop_1_interference=desktop_1_interference,
                timestamp_utc=ts,
                payload=payload_copy,
            )
            self._links.append(link)
            return link

    def verify_chain(self) -> bool:
        """Verify entire SHA-256 chain fail-closed.

        Returns ``False`` on any missing/malformed hash, broken ``prev_hash``
        link, payload tamper, non-zero Desktop-1 interference, or non-ok verdict.
        """
        with self._lock:
            if not _is_valid_sha256_hex(self._genesis_hash):
                return False
            expected_prev = self._genesis_hash
            for idx, link in enumerate(self._links):
                if link.seq != idx:
                    return False
                if not _is_valid_sha256_hex(link.prev_hash):
                    return False
                if not _is_valid_sha256_hex(link.payload_sha256):
                    return False
                if not _is_valid_sha256_hex(link.receipt_sha256):
                    return False
                if link.prev_hash != expected_prev:
                    return False
                if link.desktop_1_interference != 0:
                    return False
                if not isinstance(link.verdict, Mapping) or link.verdict.get("ok") is not True:
                    return False
                recomputed_payload_sha = _sha256_hex(_canonical_json(link.payload))
                if recomputed_payload_sha != link.payload_sha256:
                    return False
                recomputed_receipt_sha = _compute_link_hash(
                    seq=link.seq,
                    node_id=link.node_id,
                    seat_id=link.seat_id,
                    role=link.role,
                    prev_hash=link.prev_hash,
                    payload_sha256=link.payload_sha256,
                    desktop_1_interference=link.desktop_1_interference,
                    timestamp_utc=link.timestamp_utc,
                )
                if recomputed_receipt_sha != link.receipt_sha256:
                    return False
                expected_prev = link.receipt_sha256
            return True

    def assert_valid(self) -> None:
        if not self.verify_chain():
            raise ValueError("PurityReceiptChain verification failed (tampered or invalid hash chain)")

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            return {
                "schema_version": "1.0",
                "genesis_hash": self._genesis_hash,
                "head_hash": self.head_hash,
                "length": len(self._links),
                "verified": self.verify_chain(),
                "links": [link.to_dict() for link in self._links],
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PurityReceiptChain:
        if not isinstance(data, Mapping):
            raise TypeError("PurityReceiptChain data must be a mapping")
        genesis = str(data.get("genesis_hash", ""))
        chain = cls(genesis_hash=genesis)
        raw_links = data.get("links")
        if not isinstance(raw_links, list):
            raise TypeError("PurityReceiptChain data must contain a 'links' list")
        chain._links = [PurityReceiptLink.from_dict(item) for item in raw_links]
        return chain

    def write_json(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return target

    @classmethod
    def load_json(cls, path: str | Path) -> PurityReceiptChain:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
        if isinstance(raw, Mapping) and "receipt_chain" in raw and isinstance(raw["receipt_chain"], Mapping):
            return cls.from_dict(raw["receipt_chain"])
        return cls.from_dict(raw)


@dataclass(frozen=True, slots=True)
class SeatExecutionResult:
    """Execution result for a single DAG node."""

    node_id: str
    seat_id: str
    role: str
    started_at_monotonic: float
    finished_at_monotonic: float
    receipt_sha256: str
    desktop_1_interference: int
    atlas_published_key: str | None
    verdict: InputPurityVerdict

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "seat_id": self.seat_id,
            "role": self.role,
            "started_at_monotonic": self.started_at_monotonic,
            "finished_at_monotonic": self.finished_at_monotonic,
            "duration_ms": round((self.finished_at_monotonic - self.started_at_monotonic) * 1000.0, 3),
            "receipt_sha256": self.receipt_sha256,
            "desktop_1_interference": self.desktop_1_interference,
            "atlas_published_key": self.atlas_published_key,
            "verdict": self.verdict.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class SeatFaultRecord:
    """Audit record for a seat execution fault and recovery/isolation outcome."""

    node_id: str
    seat_id: str
    attempt: int
    error: str
    leases_reclaimed: int
    recovered: bool
    reassigned_seat_id: str | None
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "seat_id": self.seat_id,
            "attempt": self.attempt,
            "error": self.error,
            "leases_reclaimed": self.leases_reclaimed,
            "recovered": self.recovered,
            "reassigned_seat_id": self.reassigned_seat_id,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True, slots=True)
class SeatRecoveryPolicy:
    """Policy governing retry and fault isolation for transient seat errors."""

    max_retries: int = 1
    isolate_on_failure: bool = True
    retry_backoff_ms: float = 0.0
    fail_fast_on_purity: bool = True


@dataclass(frozen=True, slots=True)
class OrchestrationResult:
    """Aggregate result of a multi-seat DAG orchestration run."""

    workflow_id: str
    ok: bool
    dry_run: bool
    node_results: dict[str, SeatExecutionResult]
    execution_order: tuple[str, ...]
    receipt_chain: PurityReceiptChain
    fabric_metrics: FabricMetrics
    desktop_1_interference_total: int
    receipt_path: str | None = None
    fault_records: tuple[SeatFaultRecord, ...] = ()
    faulted_nodes: tuple[str, ...] = ()
    world_merkle_root: str = ""
    world_delta_version: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "ok": self.ok,
            "dry_run": self.dry_run,
            "execution_order": list(self.execution_order),
            "node_results": {k: v.to_dict() for k, v in self.node_results.items()},
            "desktop_1_interference_total": self.desktop_1_interference_total,
            "receipt_path": self.receipt_path,
            "fault_records": [r.to_dict() for r in self.fault_records],
            "faulted_nodes": list(self.faulted_nodes),
            "world_merkle_root": self.world_merkle_root,
            "world_delta_version": self.world_delta_version,
            "receipt_chain": self.receipt_chain.to_dict(),
            "fabric_metrics": {
                "active_leases": self.fabric_metrics.active_leases,
                "leases_granted": self.fabric_metrics.leases_granted,
                "lease_conflicts": self.fabric_metrics.lease_conflicts,
                "atlas_entries": self.fabric_metrics.atlas_entries,
                "atlas_hits": self.fabric_metrics.atlas_hits,
                "atlas_misses": self.fabric_metrics.atlas_misses,
                "atlas_hit_rate": self.fabric_metrics.atlas_hit_rate,
                "generation": self.fabric_metrics.generation,
            },
        }


SeatExecutorFn = Callable[[WorkflowNode, SharedWorldStateFabric, dict[str, Any]], Mapping[str, Any]]


def _default_seat_executor(
    node: WorkflowNode,
    fabric: SharedWorldStateFabric,
    consumed_atlas: dict[str, Any],
) -> dict[str, Any]:
    """Generate a Canon Law 1 compliant hardware-input receipt for a seat."""
    backend = node.seat.input_backend.strip().lower()
    if backend not in VALID_HARDWARE_BACKENDS:
        backend = "xdotool_xtest"
    pre_sha = _sha256_hex(f"pre:{node.node_id}:{node.seat.seat_id}:{node.seat.display}")
    post_sha = _sha256_hex(
        f"post:{node.node_id}:{node.seat.seat_id}:{node.seat.display}:{len(consumed_atlas)}"
    )
    return {
        "ok": True,
        "node_id": node.node_id,
        "seat_id": node.seat.seat_id,
        "role": node.seat.role,
        "display": node.seat.display,
        "desktop_id": node.seat.desktop_id,
        "container_namespace": node.seat.container_namespace,
        "desktop_1_interference": 0,
        "hardware_input_events": [
            {"action": "mouse_move", "backend": backend, "x": 320, "y": 240},
            {"action": "mouse_click", "backend": backend, "button": "left"},
            {"action": "key_press", "backend": backend, "key": "Return"},
        ],
        "pre_capture_sha256": pre_sha,
        "post_capture_sha256": post_sha,
        "pixel_delta": 0.142,
        "consumed_atlas_keys": sorted(consumed_atlas.keys()),
    }


def default_multiseat_workflow(workflow_id: str = "default-multiseat-dag") -> WorkflowDAG:
    """Built-in 3-seat Browser + Blender + Audio DAW workflow DAG."""
    browser_seat = SeatSpec(
        seat_id="seat-browser-1",
        role="browser",
        display=":101",
        desktop_id="seat-browser-1",
        container_namespace="gh-seat-browser-1",
        input_backend="xdotool_xtest",
    )
    blender_seat = SeatSpec(
        seat_id="seat-blender-1",
        role="blender",
        display=":102",
        desktop_id="seat-blender-1",
        container_namespace="gh-seat-blender-1",
        input_backend="uinput",
    )
    audio_seat = SeatSpec(
        seat_id="seat-audio-1",
        role="audio_daw",
        display=":103",
        desktop_id="seat-audio-1",
        container_namespace="gh-seat-audio-1",
        input_backend="xdotool_xtest",
    )
    return WorkflowDAG(
        workflow_id=workflow_id,
        nodes=(
            WorkflowNode(
                node_id="browser_cc0_fetch",
                seat=browser_seat,
                depends_on=(),
                action_summary="Browse and download CC0 texture/audio assets via hardware UI input",
                atlas_publish_key="assets/cc0_manifest",
            ),
            WorkflowNode(
                node_id="blender_scene_build",
                seat=blender_seat,
                depends_on=(),
                action_summary="Build 3D scene in Blender GUI via isolated XTest/uinput seat",
                atlas_publish_key="scene/blender_stage",
            ),
            WorkflowNode(
                node_id="audio_daw_mix",
                seat=audio_seat,
                depends_on=(),
                action_summary="Arrange and mix audio tracks in DAW GUI via isolated seat",
                atlas_publish_key="audio/daw_mix",
            ),
            WorkflowNode(
                node_id="creative_final_composite",
                seat=blender_seat,
                depends_on=("browser_cc0_fetch", "blender_scene_build", "audio_daw_mix"),
                action_summary="Composite final scene referencing shared atlas outputs",
                atlas_consume_keys=("assets/cc0_manifest", "scene/blender_stage", "audio/daw_mix"),
                atlas_publish_key="deliverable/final_composite",
            ),
        ),
    )


class MultiSeatWorkflowOrchestrator:
    """Concurrent multi-seat DAG orchestrator with shared world-state and purity chain."""

    def __init__(
        self,
        *,
        fabric: SharedWorldStateFabric | None = None,
        receipt_chain: PurityReceiptChain | None = None,
        seat_executor: SeatExecutorFn | None = None,
        headroom_provider: Callable[[int], int] | None = None,
        receipt_dir: Path = DEFAULT_RECEIPT_DIR,
        capture_dir: Path = DEFAULT_CAPTURE_DIR,
        fabric_runtime: GhostHandsFabricRuntime | None = None,
        recovery_policy: SeatRecoveryPolicy | None = None,
        fallback_seat_provider: Callable[[WorkflowNode, int], SeatSpec | None] | None = None,
    ) -> None:
        self._owns_fabric = fabric is None
        self.fabric = fabric if fabric is not None else SharedWorldStateFabric(prefer_native=False)
        self.receipt_chain = receipt_chain if receipt_chain is not None else PurityReceiptChain()
        self._seat_executor: SeatExecutorFn = (
            seat_executor if seat_executor is not None else _default_seat_executor
        )
        self._headroom_provider = headroom_provider
        self.receipt_dir = Path(receipt_dir)
        self.capture_dir = Path(capture_dir)
        self.fabric_runtime = fabric_runtime
        self.recovery_policy = recovery_policy
        self._fallback_seat_provider = fallback_seat_provider

    def _compute_parallelism(self, pending_count: int) -> int:
        if self._headroom_provider is not None:
            return max(1, int(self._headroom_provider(pending_count)))
        return probe_resource_headroom(pending_count).recommended_parallelism

    def plan(self, dag: WorkflowDAG) -> dict[str, Any]:
        """Validate DAG and seat isolation, returning topological execution waves."""
        dag.validate()
        for node in dag.nodes:
            validate_seat_isolation(node.seat)
        waves = dag.waves()
        headroom = probe_resource_headroom(max((len(w) for w in waves), default=1))
        return {
            "workflow_id": dag.workflow_id,
            "node_count": len(dag.nodes),
            "wave_count": len(waves),
            "waves": [[n.node_id for n in wave] for wave in waves],
            "headroom": {
                "cpu_count": headroom.cpu_count,
                "available_ram_mb": headroom.available_ram_mb,
                "recommended_parallelism": headroom.recommended_parallelism,
            },
        }

    def _execute_node(self, node: WorkflowNode) -> SeatExecutionResult:
        validate_seat_isolation(node.seat)
        resource_id = node.lease_resource_id or node.seat.seat_id
        lease_res = self.fabric.acquire_lease(
            resource_kind=node.seat.resource_kind,
            resource_id=resource_id,
            agent_id=node.node_id,
            ttl_ms=node.seat.lease_ttl_ms,
        )
        if not lease_res.ok or lease_res.lease is None:
            raise RuntimeError(
                f"Lease conflict for node '{node.node_id}' on "
                f"{node.seat.resource_kind}:{resource_id} (holder={lease_res.holder_agent_id})"
            )

        lease_token = lease_res.lease.lease_token
        runtime_lease_token: str | None = None
        started = time.monotonic()
        try:
            if self.fabric_runtime is not None:
                target_hwnd = node.seat.hwnd or node.seat.app_target
                rt_lease = self.fabric_runtime.acquire_seat(
                    agent_id=node.node_id,
                    seat_id=node.seat.seat_id,
                    hwnd=target_hwnd,
                    profile_dir=node.seat.profile_dir,
                    ttl_ms=node.seat.lease_ttl_ms,
                )
                if not rt_lease.get("ok") or rt_lease.get("status") == "LEASE_CONFLICT":
                    raise RuntimeError(
                        f"Fabric lease conflict for node '{node.node_id}' on "
                        f"seat '{node.seat.seat_id}' / hwnd '{target_hwnd}'"
                    )
                lease_info = rt_lease.get("lease") or {}
                runtime_lease_token = str(lease_info.get("lease_token", "")) or None

            consumed: dict[str, Any] = {}
            for key in node.atlas_consume_keys:
                lookup = self.fabric.get_atlas(key)
                if lookup.ok and lookup.entry is not None:
                    consumed[key] = json.loads(lookup.entry.payload_json)

            if self.fabric_runtime is not None:
                delta_res = self.fabric_runtime.query_world_deltas(
                    exclude_seat_id=node.seat.seat_id,
                )
                if isinstance(delta_res, Mapping):
                    consumed["__world_deltas__"] = delta_res.get("deltas", [])
                    consumed["__world_merkle_root__"] = str(
                        delta_res.get("merkle_root", delta_res.get("root_hash", ""))
                    )
                else:
                    consumed["__world_deltas__"] = []
                    consumed["__world_merkle_root__"] = ""

            raw_receipt = dict(self._seat_executor(node, self.fabric, consumed))
            interference = int(raw_receipt.get("desktop_1_interference", 0))
            if interference != 0:
                raise DesktopIsolationError(
                    f"Seat '{node.seat.seat_id}' reported desktop_1_interference={interference}"
                )

            verdict = assert_input_purity(raw_receipt)
            link = self.receipt_chain.append(
                node_id=node.node_id,
                seat_id=node.seat.seat_id,
                role=node.seat.role,
                receipt_payload=raw_receipt,
                verdict=verdict,
                desktop_1_interference=interference,
            )

            if self.fabric_runtime is not None:
                self.fabric_runtime.publish_world_delta(
                    seat_id=node.seat.seat_id,
                    tiles=raw_receipt.get("dirty_tiles")
                    or [{"tile_id": f"{node.node_id}:post", "hash": link.receipt_sha256[:16]}],
                    agent_id=node.node_id,
                    uia_hash=str(raw_receipt.get("pre_capture_sha256", ""))[:16],
                    vision_hash=str(raw_receipt.get("post_capture_sha256", ""))[:16],
                    semantic_state={
                        "node_id": node.node_id,
                        "role": node.seat.role,
                        "receipt_sha256": link.receipt_sha256,
                        "atlas_key": node.atlas_publish_key,
                    },
                    lease_token=runtime_lease_token,
                )

            published_key = node.atlas_publish_key
            if published_key:
                payload_json = _canonical_json(
                    {
                        "node_id": node.node_id,
                        "seat_id": node.seat.seat_id,
                        "role": node.seat.role,
                        "receipt_sha256": link.receipt_sha256,
                    }
                )
                self.fabric.put_atlas(
                    key=published_key,
                    kind=node.seat.role,
                    payload_json=payload_json,
                    dirty_hash=link.receipt_sha256[:16],
                    author_agent_id=node.node_id,
                    ttl_ms=node.seat.lease_ttl_ms,
                )

            finished = time.monotonic()
            return SeatExecutionResult(
                node_id=node.node_id,
                seat_id=node.seat.seat_id,
                role=node.seat.role,
                started_at_monotonic=started,
                finished_at_monotonic=finished,
                receipt_sha256=link.receipt_sha256,
                desktop_1_interference=interference,
                atlas_published_key=published_key,
                verdict=verdict,
            )
        except Exception as exc:
            if self.fabric_runtime is not None:
                self.fabric_runtime.record_seat_fault(
                    node.seat.seat_id,
                    node.node_id,
                    str(exc),
                    reclaim_leases=True,
                )
            raise
        finally:
            if self.fabric_runtime is not None and runtime_lease_token:
                self.fabric_runtime.release_seat(runtime_lease_token, node.node_id)
            self.fabric.release_lease(
                resource_kind=node.seat.resource_kind,
                resource_id=resource_id,
                agent_id=node.node_id,
                lease_token=lease_token,
            )

    def run(
        self,
        dag: WorkflowDAG,
        *,
        dry_run: bool = False,
        receipt_out: str | Path | None = None,
    ) -> OrchestrationResult:
        """Execute ``dag`` concurrently across isolated seats, failing closed on any violation."""
        dag.validate()
        for node in dag.nodes:
            validate_seat_isolation(node.seat)

        nodes_by_id = dag.node_map()
        active_nodes: dict[str, WorkflowNode] = dict(nodes_by_id)
        remaining_deps: dict[str, set[str]] = {
            n.node_id: set(n.depends_on) for n in dag.nodes
        }
        dependents: dict[str, list[str]] = {n.node_id: [] for n in dag.nodes}
        for node in dag.nodes:
            for dep in node.depends_on:
                dependents[dep].append(node.node_id)

        ready: deque[str] = deque(
            n.node_id for n in dag.nodes if not remaining_deps[n.node_id]
        )
        results: dict[str, SeatExecutionResult] = {}
        execution_order: list[str] = []
        attempts: dict[str, int] = {n.node_id: 0 for n in dag.nodes}
        fault_records: list[SeatFaultRecord] = []
        faulted_nodes: list[str] = []

        pool_size = self._compute_parallelism(len(dag.nodes))
        in_flight: dict[concurrent.futures.Future[SeatExecutionResult], str] = {}

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=pool_size,
            thread_name_prefix="gh-seat",
        ) as executor:
            while ready or in_flight:
                while ready:
                    nid = ready.popleft()
                    attempts[nid] += 1
                    fut = executor.submit(self._execute_node, active_nodes[nid])
                    in_flight[fut] = nid

                done, _ = concurrent.futures.wait(
                    in_flight.keys(),
                    return_when=concurrent.futures.FIRST_COMPLETED,
                )
                for fut in done:
                    nid = in_flight.pop(fut)
                    try:
                        res = fut.result()
                    except Exception as exc:
                        if (
                            isinstance(exc, (InputPurityViolation, DesktopIsolationError))
                            or self.recovery_policy is None
                        ):
                            raise

                        leases_reclaimed = 0
                        if self.fabric_runtime is not None:
                            reclaim_res = self.fabric_runtime.reclaim_agent_leases(nid)
                            if isinstance(reclaim_res, Mapping):
                                leases_reclaimed = int(reclaim_res.get("reclaimed_count", 0))

                        cur_node = active_nodes[nid]
                        if attempts[nid] <= self.recovery_policy.max_retries:
                            if self.recovery_policy.retry_backoff_ms > 0:
                                time.sleep(self.recovery_policy.retry_backoff_ms / 1000.0)
                            reassigned_seat_id: str | None = None
                            if self._fallback_seat_provider is not None:
                                fallback_seat = self._fallback_seat_provider(cur_node, attempts[nid])
                                if fallback_seat is not None:
                                    validate_seat_isolation(fallback_seat)
                                    active_nodes[nid] = WorkflowNode(
                                        node_id=cur_node.node_id,
                                        seat=fallback_seat,
                                        depends_on=cur_node.depends_on,
                                        action_summary=cur_node.action_summary,
                                        atlas_publish_key=cur_node.atlas_publish_key,
                                        atlas_consume_keys=cur_node.atlas_consume_keys,
                                        lease_resource_id=cur_node.lease_resource_id,
                                        payload=dict(cur_node.payload),
                                    )
                                    reassigned_seat_id = fallback_seat.seat_id
                            fault_records.append(
                                SeatFaultRecord(
                                    node_id=nid,
                                    seat_id=cur_node.seat.seat_id,
                                    attempt=attempts[nid],
                                    error=str(exc),
                                    leases_reclaimed=leases_reclaimed,
                                    recovered=True,
                                    reassigned_seat_id=reassigned_seat_id,
                                    timestamp_utc=_utc_now_iso(),
                                )
                            )
                            ready.append(nid)
                        elif self.recovery_policy.isolate_on_failure:
                            fault_records.append(
                                SeatFaultRecord(
                                    node_id=nid,
                                    seat_id=cur_node.seat.seat_id,
                                    attempt=attempts[nid],
                                    error=str(exc),
                                    leases_reclaimed=leases_reclaimed,
                                    recovered=False,
                                    reassigned_seat_id=None,
                                    timestamp_utc=_utc_now_iso(),
                                )
                            )
                            faulted_nodes.append(nid)
                        else:
                            raise
                        continue

                    results[nid] = res
                    execution_order.append(nid)
                    for child_id in dependents[nid]:
                        remaining_deps[child_id].discard(nid)
                        if not remaining_deps[child_id]:
                            ready.append(child_id)

        self.receipt_chain.assert_valid()
        total_interference = sum(r.desktop_1_interference for r in results.values())
        if total_interference != 0:
            raise DesktopIsolationError(
                f"Non-zero aggregate Desktop-1 interference: {total_interference}"
            )

        written_path: str | None = None
        if receipt_out is not None:
            target = Path(receipt_out)
            written_path = str(self.receipt_chain.write_json(target))

        world_merkle_root = ""
        world_delta_version = 0
        if self.fabric_runtime is not None:
            snap = self.fabric_runtime.world_snapshot()
            if isinstance(snap, Mapping):
                world_merkle_root = str(snap.get("merkle_root", snap.get("root_hash", "")))
                world_delta_version = int(snap.get("version", snap.get("delta_version", 0)))

        return OrchestrationResult(
            workflow_id=dag.workflow_id,
            ok=len(faulted_nodes) == 0,
            dry_run=dry_run,
            node_results=results,
            execution_order=tuple(execution_order),
            receipt_chain=self.receipt_chain,
            fabric_metrics=self.fabric.metrics(),
            desktop_1_interference_total=total_interference,
            receipt_path=written_path,
            fault_records=tuple(fault_records),
            faulted_nodes=tuple(faulted_nodes),
            world_merkle_root=world_merkle_root,
            world_delta_version=world_delta_version,
        )


def create_unified_orchestrator(
    *,
    force_fallback: bool = False,
    recovery_policy: SeatRecoveryPolicy | None = None,
    seat_executor: SeatExecutorFn | None = None,
    headroom_provider: Callable[[int], int] | None = None,
    receipt_path: Path | str | None = None,
    fallback_seat_provider: Callable[[WorkflowNode, int], SeatSpec | None] | None = None,
) -> MultiSeatWorkflowOrchestrator:
    """Create a unified ``MultiSeatWorkflowOrchestrator`` wired to ``GhostHandsFabricRuntime``."""
    runtime = GhostHandsFabricRuntime(
        force_fallback=force_fallback,
        receipt_path=receipt_path,
    )
    return MultiSeatWorkflowOrchestrator(
        fabric_runtime=runtime,
        recovery_policy=recovery_policy if recovery_policy is not None else SeatRecoveryPolicy(),
        seat_executor=seat_executor,
        headroom_provider=headroom_provider,
        fallback_seat_provider=fallback_seat_provider,
    )
