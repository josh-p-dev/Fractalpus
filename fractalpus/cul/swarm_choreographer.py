"""Event-driven multi-app SwarmChoreographer over PoolScheduler, ElementStore, and StigmergicBusBridge."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
import hashlib
import heapq
import hmac
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.cul.element_store import (
    ElementRecord,
    ElementStore,
    SharedElementAnchor,
    compute_semantic_fingerprint,
)
from fractalpus.cul.errors import CulError, KillSwitchError, TerminalUIError
from fractalpus.cul.jev_vision_pyramid import (
    compute_dhash_64,
    dhash_hamming_distance,
    redact_png_regions,
)
from fractalpus.cul.pool_scheduler import (
    ClipboardLease,
    PoolScheduler,
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    SURFACE_DESKTOP_WATCHABLE_VD,
    SurfaceSlotLease,
    VALID_SURFACE_KINDS,
)
from fractalpus.stigmergic_bus_bridge import (
    ChoreographyArtifact,
    ChoreographyWakeEvent,
    StigmergicBusBridge,
)

__all__ = [
    "ChoreographyError",
    "ChoreographyCycleError",
    "ChoreographyTimeoutError",
    "ChoreographyCollisionError",
    "VisualAssertionError",
    "IrreversibleActionError",
    "ReversibilityClass",
    "VisualAssertionSpec",
    "VisualAssertionReceipt",
    "RollbackReceipt",
    "SurfaceSpec",
    "CheckpointSnapshot",
    "WatchableVDTelemetry",
    "ChoreographyNode",
    "ChoreographyGraph",
    "ChoreographyContext",
    "NodeExecutionResult",
    "ChoreographyRunReport",
    "SwarmChoreographer",
]


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crash_count: int = 0,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.swarm_choreographer"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": int(crash_count),
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


class ChoreographyError(CulError):
    """Base error for multi-app swarm choreography failures."""

    code: str = "choreography_error"


class ChoreographyCycleError(ChoreographyError):
    """Raised when a choreography graph contains a cycle or invalid dependency."""

    code: str = "choreography_cycle"


class ChoreographyTimeoutError(ChoreographyError):
    """Raised when a choreography node or topic wait exceeds its timeout."""

    code: str = "choreography_timeout"


class ChoreographyCollisionError(ChoreographyError):
    """Raised when concurrent execution violates surface or clipboard exclusivity."""

    code: str = "choreography_collision"


class VisualAssertionError(ChoreographyError):
    """Raised when a visual pre- or post-condition assertion fails."""

    code: str = "visual_assertion_failed"


class IrreversibleActionError(TerminalUIError):
    """Raised when an irreversible external action is attempted without explicit opt-in."""

    code: str = "irreversible_action"


class ReversibilityClass(str, Enum):
    """Reversibility classification governing transactional choreography safety."""

    IDEMPOTENT_READ = "idempotent_read"
    REVERSIBLE_LOCAL_UI = "reversible_local_ui"
    COMPENSATABLE_LOCAL_FS = "compensatable_local_fs"
    IRREVERSIBLE_EXTERNAL = "irreversible_external"


@dataclass(frozen=True)
class VisualAssertionSpec:
    """Declarative visual pre/post-condition assertion for a ChoreographyNode.

    Supports ``$0`` local 64-bit dHash distance bounds, forbidden modal/dialog
    signature matching, and optional hosted Jev ``noul`` checks with ``#000000``
    region redaction before egress and deterministic fallback when unkeyed.
    """

    expected_dhash: str | None = None
    max_dhash_distance: int | None = None
    min_dhash_distance: int | None = None
    forbidden_dhashes: tuple[str, ...] = ()
    forbidden_max_distance: int = 6
    capture_frame: Callable[[ChoreographyContext], bytes | None] | None = None
    sensitive_regions: tuple[tuple[int, int, int, int], ...] = ()
    jev_noul_prompt: str | None = None
    jev_noul_min_score: float = 0.70
    jev_fail_closed: bool = False
    jev_model: str = HOSTED_JEV_MODEL_ID
    capture_provenance: str = "isolated_hdesk_hwnd"
    require_frame: bool = False
    label: str = ""

    def __post_init__(self) -> None:
        if self.capture_frame is not None and not callable(self.capture_frame):
            raise TypeError("capture_frame must be callable or None")
        if self.forbidden_max_distance < 0 or self.forbidden_max_distance > 64:
            raise ValueError(
                f"forbidden_max_distance must be in [0, 64], got {self.forbidden_max_distance!r}"
            )
        if self.max_dhash_distance is not None and not (0 <= self.max_dhash_distance <= 64):
            raise ValueError(
                f"max_dhash_distance must be in [0, 64], got {self.max_dhash_distance!r}"
            )
        if self.min_dhash_distance is not None and not (0 <= self.min_dhash_distance <= 64):
            raise ValueError(
                f"min_dhash_distance must be in [0, 64], got {self.min_dhash_distance!r}"
            )
        if not (0.0 <= float(self.jev_noul_min_score) <= 1.0):
            raise ValueError(
                f"jev_noul_min_score must be in [0.0, 1.0], got {self.jev_noul_min_score!r}"
            )


@dataclass(frozen=True)
class VisualAssertionReceipt:
    """Structured receipt emitted for every visual pre/post-condition check."""

    node_id: str
    lane_id: str
    phase: str  # "pre" | "post"
    passed: bool
    check_mode: str  # "local_dhash" | "forbidden_signature" | "jev_noul" | "jev_fallback" | "skipped_no_frame"
    failure_reason: str | None = None
    frame_sha256: str | None = None
    observed_dhash: str | None = None
    expected_dhash: str | None = None
    dhash_distance: int | None = None
    matched_forbidden_dhash: str | None = None
    redacted_region_count: int = 0
    jev_call_id: str | None = None
    jev_status: str | None = None
    jev_noul_score: float | None = None
    estimated_cost_usd: float | None = None
    duration_ms: float = 0.0
    abort_latency_ms: float | None = None
    label: str = ""


@dataclass(frozen=True)
class RollbackReceipt:
    """Structured receipt emitted for each CheckpointSnapshot rollback attempt."""

    node_id: str
    lane_id: str
    checkpoint_id: str
    status: str  # "ROLLED_BACK" | "ROLLBACK_FAILED"
    rollback_registered: bool
    reason: str
    error_type: str | None = None
    duration_ms: float = 0.0
    completed_at: float = 0.0


@dataclass(frozen=True)
class SurfaceSpec:
    """Declarative specification for an isolated desktop or browser execution surface."""

    surface_kind: str
    surface_id: str
    app_origin: str
    route_pattern: str = "/"
    app_family: str = ""
    needs_clipboard: bool = False
    watchable_vd_id: str | None = None
    tab_group_id: str | None = None
    allow_foreground_steal: bool = False

    def __post_init__(self) -> None:
        if self.surface_kind not in VALID_SURFACE_KINDS:
            raise ValueError(
                f"surface_kind must be one of {VALID_SURFACE_KINDS}, "
                f"got {self.surface_kind!r}"
            )
        if not isinstance(self.surface_id, str) or not self.surface_id.strip():
            raise ValueError("surface_id must be a non-empty string")
        if not isinstance(self.app_origin, str) or not self.app_origin.strip():
            raise ValueError("app_origin must be a non-empty string")


@dataclass(frozen=True)
class CheckpointSnapshot:
    """Immutable snapshot of a node checkpoint before, during, or after execution."""

    checkpoint_id: str
    run_id: str
    node_id: str
    lane_id: str
    surface_kind: str
    surface_id: str
    fencing_token: int
    captured_at: float
    state_snapshot: dict[str, Any]
    rollback_registered: bool
    status: str  # "CAPTURED" | "COMMITTED" | "ROLLED_BACK" | "ROLLBACK_FAILED"


@dataclass(frozen=True)
class WatchableVDTelemetry:
    """Runtime status snapshot for a Watchable Virtual Desktop surface."""

    vd_id: str
    lane_id: str
    node_id: str
    surface_id: str
    status: str  # "ACTIVE" | "COMPLETED" | "ROLLED_BACK" | "FAILED"
    focus_stolen: bool
    fencing_token: int
    updated_at: float


@dataclass
class ChoreographyNode:
    """Single executable node inside a multi-app choreography DAG."""

    node_id: str
    lane_id: str
    surface: SurfaceSpec
    action: Callable[[ChoreographyContext], Any]
    depends_on: tuple[str, ...] = ()
    consumes_topics: tuple[str, ...] = ()
    produces_topic: str | None = None
    target_lanes: tuple[str, ...] = ()
    reversibility: ReversibilityClass = ReversibilityClass.REVERSIBLE_LOCAL_UI
    rollback: Callable[[CheckpointSnapshot, BaseException | None], Any] | None = None
    timeout_s: float = 30.0
    lease_ttl_sec: float = 30.0
    element_query: str | None = None
    element_role_tag: str = ""
    element_attrs: str = ""
    element_visible_text: str = ""
    pre_visual_assertion: VisualAssertionSpec | None = None
    post_visual_assertion: VisualAssertionSpec | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        if not isinstance(self.lane_id, str) or not self.lane_id.strip():
            raise ValueError("lane_id must be a non-empty string")
        if not callable(self.action):
            raise TypeError(f"action for node {self.node_id!r} must be callable")
        if self.rollback is not None and not callable(self.rollback):
            raise TypeError(f"rollback for node {self.node_id!r} must be callable")
        if isinstance(self.timeout_s, bool) or float(self.timeout_s) <= 0.0:
            raise ValueError(f"timeout_s must be > 0, got {self.timeout_s!r}")
        if isinstance(self.lease_ttl_sec, bool) or float(self.lease_ttl_sec) <= 0.0:
            raise ValueError(
                f"lease_ttl_sec must be > 0, got {self.lease_ttl_sec!r}"
            )
        self.depends_on = tuple(str(dep) for dep in self.depends_on)
        self.consumes_topics = tuple(str(topic) for topic in self.consumes_topics)
        self.target_lanes = tuple(str(lane) for lane in self.target_lanes)
        self.timeout_s = float(self.timeout_s)
        self.lease_ttl_sec = float(self.lease_ttl_sec)


class ChoreographyGraph:
    """Validated DAG describing multi-app nodes, dependencies, and lane handoffs."""

    def __init__(self) -> None:
        self._nodes: dict[str, ChoreographyNode] = {}

    def add_node(self, node: ChoreographyNode) -> ChoreographyGraph:
        """Add *node* to the graph fluently, rejecting duplicate node IDs."""
        if node.node_id in self._nodes:
            raise ValueError(f"Duplicate node_id: {node.node_id!r}")
        self._nodes[node.node_id] = node
        return self

    @property
    def nodes(self) -> dict[str, ChoreographyNode]:
        """Return a shallow copy of the graph node mapping."""
        return dict(self._nodes)

    def get_node(self, node_id: str) -> ChoreographyNode:
        """Return the node registered under *node_id* or raise ``KeyError``."""
        return self._nodes[node_id]

    def dependents_of(self, node_id: str) -> tuple[str, ...]:
        """Return sorted direct dependent node IDs for *node_id*."""
        return tuple(
            sorted(
                candidate_id
                for candidate_id, candidate in self._nodes.items()
                if node_id in candidate.depends_on
            )
        )

    def _validate_structure_and_topo(self) -> list[str]:
        in_degree: dict[str, int] = {}
        dependents: dict[str, list[str]] = {nid: [] for nid in self._nodes}

        for nid, node in self._nodes.items():
            seen_deps: set[str] = set()
            for dep in node.depends_on:
                if dep == nid:
                    _emit_cul_decision_effect(
                        action="graph_validate",
                        consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                        activation_mechanism="choreography_graph_topo_validation",
                        before="unvalidated_graph",
                        after=f"cycle_error:self_dependency:{nid}",
                        receipt_id=f"graph_validate:self_dep:{nid}",
                        effective=False,
                        detail={"node_id": nid, "error_type": "ChoreographyCycleError"},
                    )
                    raise ChoreographyCycleError(
                        f"Node {nid!r} cannot depend on itself",
                        details={"node_id": nid},
                    )
                if dep not in self._nodes:
                    _emit_cul_decision_effect(
                        action="graph_validate",
                        consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                        activation_mechanism="choreography_graph_topo_validation",
                        before="unvalidated_graph",
                        after=f"cycle_error:missing_dependency:{nid}:{dep}",
                        receipt_id=f"graph_validate:missing_dep:{nid}:{dep}",
                        effective=False,
                        detail={
                            "node_id": nid,
                            "missing_dependency": dep,
                            "error_type": "ChoreographyCycleError",
                        },
                    )
                    raise ChoreographyCycleError(
                        f"Node {nid!r} depends on missing node {dep!r}",
                        details={"node_id": nid, "missing_dependency": dep},
                    )
                if dep in seen_deps:
                    continue
                seen_deps.add(dep)
                dependents[dep].append(nid)
            in_degree[nid] = len(seen_deps)

        ready: list[str] = sorted(
            nid for nid, deg in in_degree.items() if deg == 0
        )
        heapq.heapify(ready)
        order: list[str] = []

        while ready:
            current = heapq.heappop(ready)
            order.append(current)
            for child in dependents[current]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    heapq.heappush(ready, child)

        if len(order) != len(self._nodes):
            cycle_nodes = sorted(
                nid for nid, deg in in_degree.items() if deg > 0
            )
            _emit_cul_decision_effect(
                action="graph_validate",
                consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                activation_mechanism="choreography_graph_topo_validation",
                before="unvalidated_graph",
                after=f"cycle_error:{len(cycle_nodes)}_nodes",
                receipt_id=f"graph_validate:cycle:{len(cycle_nodes)}",
                effective=False,
                detail={
                    "cycle_nodes": cycle_nodes,
                    "error_type": "ChoreographyCycleError",
                },
            )
            raise ChoreographyCycleError(
                f"Cycle detected in choreography graph involving: {cycle_nodes}",
                details={"cycle_nodes": cycle_nodes},
            )
        return order

    def validate(self, *, allow_irreversible: bool = False) -> list[str]:
        """Validate acyclicity and reversibility policy; return deterministic topo order."""
        order = self._validate_structure_and_topo()
        if not allow_irreversible:
            irreversible = sorted(
                nid
                for nid, node in self._nodes.items()
                if node.reversibility == ReversibilityClass.IRREVERSIBLE_EXTERNAL
            )
            if irreversible:
                _emit_cul_decision_effect(
                    action="graph_validate",
                    consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                    activation_mechanism="choreography_graph_reversibility_gate",
                    before="topo_validated_graph",
                    after=f"irreversible_rejected:{len(irreversible)}_nodes",
                    receipt_id=f"graph_validate:irreversible:{len(irreversible)}",
                    effective=False,
                    detail={
                        "irreversible_nodes": irreversible,
                        "allow_irreversible": allow_irreversible,
                        "error_type": "IrreversibleActionError",
                    },
                )
                raise IrreversibleActionError(
                    "Graph contains IRREVERSIBLE_EXTERNAL nodes without "
                    f"allow_irreversible=True: {irreversible}",
                    details={"irreversible_nodes": irreversible},
                )
        _emit_cul_decision_effect(
            action="graph_validate",
            consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
            activation_mechanism="choreography_graph_validation",
            before="unvalidated_graph",
            after=f"validated_topo:{len(order)}_nodes",
            receipt_id=f"graph_validate:ok:{len(order)}",
            effective=True,
            detail={
                "node_count": len(order),
                "allow_irreversible": allow_irreversible,
            },
        )
        return order

    def topological_waves(self) -> list[list[str]]:
        """Return deterministic parallel execution waves after validating acyclicity."""
        self._validate_structure_and_topo()
        remaining_deps: dict[str, set[str]] = {
            nid: set(node.depends_on) for nid, node in self._nodes.items()
        }
        waves: list[list[str]] = []
        while remaining_deps:
            ready = sorted(
                nid for nid, deps in remaining_deps.items() if not deps
            )
            if not ready:
                raise ChoreographyCycleError(
                    "Cycle detected while computing topological waves"
                )
            waves.append(ready)
            ready_set = set(ready)
            for nid in ready:
                remaining_deps.pop(nid, None)
            for deps in remaining_deps.values():
                deps.difference_update(ready_set)
        return waves


@dataclass(frozen=True)
class NodeExecutionResult:
    """Per-node execution outcome recorded in a ChoreographyRunReport."""

    node_id: str
    lane_id: str
    surface_kind: str
    surface_id: str
    status: str  # "COMPLETED" | "FAILED" | "TIMED_OUT" | "ROLLED_BACK" | "SKIPPED_UPSTREAM_FAILED"
    output: Any = None
    error_type: str | None = None
    error_message: str | None = None
    fencing_token: int = 0
    checkpoint_id: str = ""
    rolled_back: bool = False
    duration_ms: float = 0.0
    published_artifact_id: str | None = None


@dataclass(frozen=True)
class ChoreographyRunReport:
    """Aggregated telemetry, checkpoints, and rollback outcomes for one run."""

    run_id: str
    status: str  # "COMMITTED" | "PARTIAL_ROLLBACK" | "ROLLED_BACK" | "FAILED"
    node_results: dict[str, NodeExecutionResult]
    checkpoints: tuple[CheckpointSnapshot, ...]
    rolled_back_nodes: tuple[str, ...]
    isolated_sibling_nodes: tuple[str, ...]
    watchable_vd_telemetry: tuple[WatchableVDTelemetry, ...]
    focus_collision_count: int
    clipboard_collision_count: int
    peak_concurrent_slots: int
    peak_concurrent_desktops: int
    peak_concurrent_browser_groups: int
    semantic_element_reuses: int
    handoff_events_delivered: int
    honesty_label: str = "unit_verified"
    visual_assertion_receipts: tuple[VisualAssertionReceipt, ...] = ()
    rollback_receipts: tuple[RollbackReceipt, ...] = ()


@dataclass
class _RunState:
    """Mutable per-run state guarded by an internal lock."""

    run_id: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    active_surface_keys: set[str] = field(default_factory=set)
    active_slots: int = 0
    active_desktops: int = 0
    active_browser_groups: int = 0
    peak_concurrent_slots: int = 0
    peak_concurrent_desktops: int = 0
    peak_concurrent_browser_groups: int = 0
    active_clipboard_holders: int = 0
    focus_collision_count: int = 0
    clipboard_collision_count: int = 0
    semantic_element_reuses: int = 0
    handoff_events_delivered: int = 0
    same_lane_artifacts: dict[tuple[str, str], ChoreographyArtifact] = field(
        default_factory=dict
    )
    checkpoints_by_id: dict[str, CheckpointSnapshot] = field(default_factory=dict)
    checkpoint_state_maps: dict[str, dict[str, Any]] = field(default_factory=dict)
    uncommitted_order: list[str] = field(default_factory=list)
    lane_uncommitted: dict[str, list[str]] = field(default_factory=dict)
    node_by_checkpoint: dict[str, ChoreographyNode] = field(default_factory=dict)
    checkpoint_id_by_node: dict[str, str] = field(default_factory=dict)
    rolled_back_node_ids: list[str] = field(default_factory=list)
    watchable_vd_by_node: dict[str, WatchableVDTelemetry] = field(default_factory=dict)
    watchable_vd_events: list[WatchableVDTelemetry] = field(default_factory=list)
    node_results: dict[str, NodeExecutionResult] = field(default_factory=dict)
    abort_event: threading.Event = field(default_factory=threading.Event)
    kill_switch_exc: KillSwitchError | None = None
    visual_assertion_failed: bool = False
    visual_assertion_receipts: list[VisualAssertionReceipt] = field(default_factory=list)
    rollback_receipts: list[RollbackReceipt] = field(default_factory=list)


def _normalize_surface_key(surface_kind: str, surface_id: str) -> str:
    stripped = surface_id.strip()
    if surface_kind == SURFACE_DESKTOP_HDESK:
        return f"{SURFACE_DESKTOP_HDESK}:{stripped.lower().removeprefix('hdesk://')}"
    return f"{surface_kind}:{stripped}"


def _verify_artifact_digest(artifact: ChoreographyArtifact) -> None:
    canonical = json.dumps(
        artifact.payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    expected = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(expected, str(artifact.content_sha256)):
        raise ChoreographyError(
            f"Artifact {artifact.artifact_id!r} failed content_sha256 verification",
            code="artifact_integrity_error",
            details={
                "artifact_id": artifact.artifact_id,
                "topic": artifact.topic,
            },
        )


def _compute_transitive_dependents(
    start_node_id: str,
    dependents_map: Mapping[str, Sequence[str]],
) -> set[str]:
    visited: set[str] = set()
    queue: deque[str] = deque(dependents_map.get(start_node_id, ()))
    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        for child in dependents_map.get(current, ()):
            if child not in visited:
                queue.append(child)
    return visited


class ChoreographyContext:
    """Execution context injected into each ChoreographyNode action."""

    def __init__(
        self,
        *,
        run_id: str,
        node: ChoreographyNode,
        surface_lease: SurfaceSlotLease,
        clipboard_lease: ClipboardLease | None,
        bus: StigmergicBusBridge,
        element_store: ElementStore,
        pool_scheduler: PoolScheduler,
        upstream_artifacts: dict[str, ChoreographyArtifact],
        checkpoint: CheckpointSnapshot,
        run_state: _RunState,
    ) -> None:
        self.run_id = run_id
        self._node = node
        self.node_id = node.node_id
        self.lane_id = node.lane_id
        self.surface_lease = surface_lease
        self.clipboard_lease = clipboard_lease
        self.bus = bus
        self.element_store = element_store
        self._pool_scheduler = pool_scheduler
        self.upstream_artifacts = upstream_artifacts
        self.checkpoint = checkpoint
        self._run_state = run_state
        self._published_topics: set[str] = set()
        self._last_published_artifact_id: str | None = None

    def record_state(self, key: str, value: Any) -> None:
        """Thread-safely record mutable state into the active node checkpoint."""
        with self._run_state.lock:
            state_map = self._run_state.checkpoint_state_maps.setdefault(
                self.checkpoint.checkpoint_id,
                {},
            )
            state_map[str(key)] = value
            updated = replace(
                self._run_state.checkpoints_by_id[self.checkpoint.checkpoint_id],
                state_snapshot=dict(state_map),
            )
            self._run_state.checkpoints_by_id[self.checkpoint.checkpoint_id] = updated
            self.checkpoint = updated

    def publish_artifact(
        self,
        topic: str,
        payload: Mapping[str, Any],
        *,
        target_lanes: Sequence[str] = (),
        verified: bool = True,
        ttl_s: float | None = 300.0,
    ) -> ChoreographyArtifact:
        """Publish a verified artifact on the stigmergic bus and record run cache."""
        targets = tuple(target_lanes) if target_lanes else self._node.target_lanes
        artifact = self.bus.publish_choreography_artifact(
            self.run_id,
            topic,
            payload,
            source_lane=self.lane_id,
            source_surface=self.surface_lease.surface_kind,
            target_lanes=targets,
            verified=verified,
            fencing_token=self.surface_lease.fencing_token,
            ttl_s=ttl_s,
        )
        with self._run_state.lock:
            self._run_state.same_lane_artifacts[(self.lane_id, artifact.topic)] = (
                artifact
            )
        self._published_topics.add(artifact.topic)
        self._last_published_artifact_id = artifact.artifact_id
        return artifact

    def wait_for_artifact(
        self,
        topic: str,
        *,
        timeout_s: float = 5.0,
    ) -> ChoreographyWakeEvent | None:
        """Wait event-driven for *topic*, verify SHA-256, and record handoff."""
        event = self.bus.wait_for_lane_wakeup(
            self.lane_id,
            topic=topic,
            run_id=self.run_id,
            timeout_s=0.0,
        )
        if event is not None:
            if event.artifact is not None:
                _verify_artifact_digest(event.artifact)
                self.upstream_artifacts[topic] = event.artifact
            with self._run_state.lock:
                self._run_state.handoff_events_delivered += 1
            return event

        # Fast-path same-lane cache when the producer was in this exact lane.
        with self._run_state.lock:
            cached = self._run_state.same_lane_artifacts.get((self.lane_id, topic))
        if cached is not None and cached.source_lane == self.lane_id:
            _verify_artifact_digest(cached)
            self.upstream_artifacts[topic] = cached
            with self._run_state.lock:
                self._run_state.handoff_events_delivered += 1
            return ChoreographyWakeEvent(
                event_id=f"cache-{uuid.uuid4().hex[:12]}",
                run_id=self.run_id,
                topic=topic,
                artifact=cached,
                pheromone_kind="attract",
                target_lane=self.lane_id,
                reason=f"same_lane_artifact:{cached.artifact_id}",
                woke_at=time.time(),
                llm_tokens_used=0,
            )

        event = self.bus.wait_for_lane_wakeup(
            self.lane_id,
            topic=topic,
            run_id=self.run_id,
            timeout_s=timeout_s,
        )
        if event is not None:
            if event.artifact is not None:
                _verify_artifact_digest(event.artifact)
                self.upstream_artifacts[topic] = event.artifact
            with self._run_state.lock:
                self._run_state.handoff_events_delivered += 1
            return event
        return None

    def resolve_shared_element(
        self,
        query: str = "",
        *,
        role_tag: str = "",
        attrs: str = "",
        visible_text: str = "",
        app_family: str | None = None,
        min_decayed_confidence: float = 0.50,
        now: float | None = None,
    ) -> SharedElementAnchor | None:
        """Resolve a cross-app shared element anchor and increment reuse count."""
        effective_query = query or (self._node.element_query or "")
        effective_role_tag = role_tag or self._node.element_role_tag
        effective_attrs = attrs or self._node.element_attrs
        effective_visible_text = visible_text or self._node.element_visible_text
        effective_family = (
            app_family
            if app_family is not None
            else (self._node.surface.app_family or None)
        )

        anchors = self.element_store.lookup_shared_anchor(
            query=effective_query or None,
            role_tag=effective_role_tag,
            attrs=effective_attrs,
            visible_text=effective_visible_text,
            app_family=effective_family,
            requesting_app_origin=self._node.surface.app_origin,
            min_decayed_confidence=min_decayed_confidence,
            now=now,
            limit=1,
        )
        if not anchors:
            return None
        anchor = anchors[0]
        new_count = self.element_store.record_shared_reuse(
            anchor.record.app_origin,
            anchor.record.route_pattern,
            anchor.record.element_key,
            now=now,
        )
        with self._run_state.lock:
            self._run_state.semantic_element_reuses += 1
        return replace(anchor, shared_reuse_count=new_count)

    def register_verified_element(
        self,
        element_key: str,
        *,
        role_tag: str,
        attrs: str = "",
        visible_text: str = "",
        bbox: Any | None = None,
        viewport_hash: str = "vp-default",
        locator: Any | None = None,
        app_family: str | None = None,
        base_confidence: float = 1.0,
    ) -> ElementRecord:
        """Register or refresh a verified UI element with its semantic fingerprint."""
        effective_family = (
            app_family if app_family is not None else self._node.surface.app_family
        )
        fingerprint = compute_semantic_fingerprint(
            role_tag,
            attrs,
            visible_text,
            app_family=effective_family,
        )
        return self.element_store.upsert(
            self._node.surface.app_origin,
            self._node.surface.route_pattern,
            element_key,
            role_tag=role_tag,
            attrs=attrs,
            visible_text=visible_text,
            bbox=bbox,
            viewport_hash=viewport_hash,
            locator=locator,
            app_family=effective_family,
            semantic_fingerprint=fingerprint,
            base_confidence=base_confidence,
        )

    @contextmanager
    def clipboard_guard(
        self,
        ttl_sec: float = 5.0,
        wait_timeout_sec: float = 5.0,
    ) -> Iterator[ClipboardLease]:
        """Acquire exclusive clipboard lease re-entrantly with collision checking."""
        if self.clipboard_lease is not None:
            yield self.clipboard_lease
            return

        lease = self._pool_scheduler.acquire_clipboard_lease(
            self.node_id,
            self.surface_lease.surface_id,
            lease_ttl_sec=ttl_sec,
            wait_timeout_sec=wait_timeout_sec,
        )
        with self._run_state.lock:
            self._run_state.active_clipboard_holders += 1
            if self._run_state.active_clipboard_holders > 1:
                self._run_state.clipboard_collision_count += 1
                self._run_state.active_clipboard_holders = max(
                    0, self._run_state.active_clipboard_holders - 1
                )
                collision = True
            else:
                collision = False
        if collision:
            self._pool_scheduler.release_clipboard_lease(lease)
            raise ChoreographyCollisionError(
                "Concurrent clipboard ownership detected",
                code="clipboard_collision",
                details={
                    "node_id": self.node_id,
                    "surface_id": self.surface_lease.surface_id,
                },
            )
        try:
            yield lease
        finally:
            with self._run_state.lock:
                self._run_state.active_clipboard_holders = max(
                    0, self._run_state.active_clipboard_holders - 1
                )
            self._pool_scheduler.release_clipboard_lease(lease)


class SwarmChoreographer:
    """Event-driven parallel DAG choreographer across isolated desktop/browser surfaces."""

    def __init__(
        self,
        pool_scheduler: PoolScheduler,
        element_store: ElementStore,
        bus_bridge: StigmergicBusBridge,
        *,
        max_workers: int | None = None,
        isolate_lane_failures: bool = True,
        honesty_label: str = "unit_verified",
        frame_provider: Callable[[ChoreographyContext], bytes | None] | None = None,
        jev_ask_pack: Callable[..., Any] | None = None,
    ) -> None:
        if max_workers is not None and (
            isinstance(max_workers, bool)
            or not isinstance(max_workers, int)
            or max_workers < 1
        ):
            raise ValueError(
                f"max_workers must be None or >= 1, got {max_workers!r}"
            )
        if frame_provider is not None and not callable(frame_provider):
            raise TypeError("frame_provider must be callable or None")
        if jev_ask_pack is not None and not callable(jev_ask_pack):
            raise TypeError("jev_ask_pack must be callable or None")
        self._pool_scheduler = pool_scheduler
        self._element_store = element_store
        self._bus_bridge = bus_bridge
        self._max_workers: int | None = (
            int(max_workers) if max_workers is not None else None
        )
        self._isolate_lane_failures = bool(isolate_lane_failures)
        self._honesty_label = str(honesty_label)
        self._frame_provider = frame_provider
        self._jev_ask_pack = jev_ask_pack

    @staticmethod
    def _extract_noul_score(answer: Any, question_id: str = "visual_ok") -> float | None:
        if isinstance(answer, bool):
            return 1.0 if answer else 0.0
        if isinstance(answer, (int, float)):
            return float(answer)
        if isinstance(answer, Mapping):
            raw = answer.get(question_id)
            if raw is None and len(answer) == 1:
                raw = next(iter(answer.values()))
            if isinstance(raw, bool):
                return 1.0 if raw else 0.0
            if isinstance(raw, (int, float)):
                return float(raw)
            if isinstance(raw, Mapping):
                for key in ("noul", "score", "probability", "value"):
                    val = raw.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        return float(val)
        return None

    def _fail_visual_assertion(
        self,
        run_state: _RunState,
        receipt: VisualAssertionReceipt,
        detect_start_mono: float,
    ) -> VisualAssertionError:
        """Trip run abort_event immediately and raise VisualAssertionError."""
        run_state.abort_event.set()
        abort_ms = (time.monotonic() - detect_start_mono) * 1000.0
        with run_state.lock:
            run_state.visual_assertion_failed = True
        final_receipt = replace(
            receipt,
            passed=False,
            abort_latency_ms=abort_ms,
        )
        with run_state.lock:
            run_state.visual_assertion_receipts.append(final_receipt)
        _emit_cul_decision_effect(
            action="visual_assertion",
            consumer_id="fractalpus.cul.swarm_choreographer._execute_node",
            activation_mechanism="visual_assertion_fail_fast",
            before=f"{receipt.node_id}:{receipt.phase}:checking",
            after=f"{receipt.node_id}:{receipt.phase}:failed",
            receipt_id=f"{receipt.node_id}:{receipt.phase}",
            effective=False,
            detail={
                "check_mode": receipt.check_mode,
                "failure_reason": receipt.failure_reason,
            },
        )
        return VisualAssertionError(
            f"Visual {receipt.phase}-assertion failed for node {receipt.node_id!r}: "
            f"{receipt.failure_reason}",
            details={
                "node_id": receipt.node_id,
                "lane_id": receipt.lane_id,
                "phase": receipt.phase,
                "check_mode": receipt.check_mode,
                "failure_reason": receipt.failure_reason,
                "observed_dhash": receipt.observed_dhash,
                "expected_dhash": receipt.expected_dhash,
                "dhash_distance": receipt.dhash_distance,
                "matched_forbidden_dhash": receipt.matched_forbidden_dhash,
                "abort_latency_ms": abort_ms,
                "jev_call_id": receipt.jev_call_id,
                "jev_status": receipt.jev_status,
            },
        )

    def _evaluate_visual_assertion(
        self,
        *,
        run_state: _RunState,
        node: ChoreographyNode,
        ctx: ChoreographyContext,
        spec: VisualAssertionSpec,
        phase: str,
    ) -> VisualAssertionReceipt:
        """Evaluate a visual pre- or post-condition assertion fail-fast."""
        start_mono = time.monotonic()
        capture_fn = spec.capture_frame or self._frame_provider
        frame_bytes = capture_fn(ctx) if capture_fn is not None else None

        if not frame_bytes:
            elapsed = (time.monotonic() - start_mono) * 1000.0
            receipt = VisualAssertionReceipt(
                node_id=node.node_id,
                lane_id=node.lane_id,
                phase=phase,
                passed=not spec.require_frame,
                check_mode="skipped_no_frame",
                failure_reason="missing_frame" if spec.require_frame else None,
                duration_ms=elapsed,
                label=spec.label,
            )
            if spec.require_frame:
                raise self._fail_visual_assertion(run_state, receipt, start_mono)
            with run_state.lock:
                run_state.visual_assertion_receipts.append(receipt)
            _emit_cul_decision_effect(
                action="visual_assertion",
                consumer_id="fractalpus.cul.swarm_choreographer._execute_node",
                activation_mechanism="visual_assertion_evaluation",
                before=f"{receipt.node_id}:{receipt.phase}:checking",
                after=f"{receipt.node_id}:{receipt.phase}:passed:{receipt.check_mode}",
                receipt_id=f"{receipt.node_id}:{receipt.phase}",
                effective=True,
                detail={"check_mode": receipt.check_mode},
            )
            return receipt

        frame_sha256 = hashlib.sha256(frame_bytes).hexdigest()
        try:
            observed_dhash = compute_dhash_64(frame_bytes)
        except (ValueError, OSError) as exc:
            elapsed = (time.monotonic() - start_mono) * 1000.0
            receipt = VisualAssertionReceipt(
                node_id=node.node_id,
                lane_id=node.lane_id,
                phase=phase,
                passed=False,
                check_mode="local_dhash",
                failure_reason=f"invalid_frame_png:{type(exc).__name__}",
                frame_sha256=frame_sha256,
                duration_ms=elapsed,
                label=spec.label,
            )
            raise self._fail_visual_assertion(run_state, receipt, start_mono) from exc

        # 1. Forbidden modal/dialog signature check ($0 local)
        for forbidden_sig in spec.forbidden_dhashes:
            dist = dhash_hamming_distance(observed_dhash, forbidden_sig)
            if dist <= spec.forbidden_max_distance:
                elapsed = (time.monotonic() - start_mono) * 1000.0
                receipt = VisualAssertionReceipt(
                    node_id=node.node_id,
                    lane_id=node.lane_id,
                    phase=phase,
                    passed=False,
                    check_mode="forbidden_signature",
                    failure_reason=(
                        f"forbidden_signature_matched:distance={dist}"
                        f"<={spec.forbidden_max_distance}"
                    ),
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    expected_dhash=spec.expected_dhash,
                    dhash_distance=dist,
                    matched_forbidden_dhash=forbidden_sig,
                    duration_ms=elapsed,
                    label=spec.label,
                )
                raise self._fail_visual_assertion(run_state, receipt, start_mono)

        # 2. Expected dHash distance bounds ($0 local)
        expected_distance: int | None = None
        if spec.expected_dhash is not None:
            expected_distance = dhash_hamming_distance(
                observed_dhash, spec.expected_dhash
            )
            if (
                spec.max_dhash_distance is not None
                and expected_distance > spec.max_dhash_distance
            ):
                elapsed = (time.monotonic() - start_mono) * 1000.0
                receipt = VisualAssertionReceipt(
                    node_id=node.node_id,
                    lane_id=node.lane_id,
                    phase=phase,
                    passed=False,
                    check_mode="local_dhash",
                    failure_reason=(
                        f"dhash_distance_exceeded:{expected_distance}"
                        f">{spec.max_dhash_distance}"
                    ),
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    expected_dhash=spec.expected_dhash,
                    dhash_distance=expected_distance,
                    duration_ms=elapsed,
                    label=spec.label,
                )
                raise self._fail_visual_assertion(run_state, receipt, start_mono)
            if (
                spec.min_dhash_distance is not None
                and expected_distance < spec.min_dhash_distance
            ):
                elapsed = (time.monotonic() - start_mono) * 1000.0
                receipt = VisualAssertionReceipt(
                    node_id=node.node_id,
                    lane_id=node.lane_id,
                    phase=phase,
                    passed=False,
                    check_mode="local_dhash",
                    failure_reason=(
                        f"dhash_distance_below_min:{expected_distance}"
                        f"<{spec.min_dhash_distance}"
                    ),
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    expected_dhash=spec.expected_dhash,
                    dhash_distance=expected_distance,
                    duration_ms=elapsed,
                    label=spec.label,
                )
                raise self._fail_visual_assertion(run_state, receipt, start_mono)

        # 3. Optional hosted Jev noul check (redact #000000 before egress)
        if spec.jev_noul_prompt:
            redacted_bytes, redacted_count = redact_png_regions(
                frame_bytes,
                spec.sensitive_regions,
                fill_rgb=(0, 0, 0),
            )
            ask_pack_fn = self._jev_ask_pack
            if ask_pack_fn is None:
                from fractalpus.jev_adapter import ask_pack as _default_ask_pack

                ask_pack_fn = _default_ask_pack

            try:
                decision = ask_pack_fn(
                    {
                        "task": "swarm_choreographer_visual_assertion",
                        "node_id": node.node_id,
                        "lane_id": node.lane_id,
                        "phase": phase,
                    },
                    [
                        {
                            "id": "visual_ok",
                            "type": "noul",
                            "instructions": spec.jev_noul_prompt,
                        }
                    ],
                    model=spec.jev_model,
                    assets={"frame.png": redacted_bytes},
                    enable_images=True,
                    capture_provenance=spec.capture_provenance,
                    caller_scope="fractalpus.cul.swarm_choreographer.visual_assert",
                )
                jev_status = str(getattr(decision, "status", "unknown"))
                jev_call_id = getattr(decision, "call_id", None)
                input_tokens = getattr(decision, "input_tokens", None)
                output_tokens = getattr(decision, "output_tokens", 0)
                est_cost = estimate_hosted_jev_cost_usd(input_tokens, output_tokens)
                if jev_status == "ok":
                    score = self._extract_noul_score(
                        getattr(decision, "answer", None),
                        "visual_ok",
                    )
                    if score is None or score < spec.jev_noul_min_score:
                        elapsed = (time.monotonic() - start_mono) * 1000.0
                        receipt = VisualAssertionReceipt(
                            node_id=node.node_id,
                            lane_id=node.lane_id,
                            phase=phase,
                            passed=False,
                            check_mode="jev_noul",
                            failure_reason=(
                                f"jev_noul_below_threshold:{score}"
                                f"<{spec.jev_noul_min_score}"
                            ),
                            frame_sha256=frame_sha256,
                            observed_dhash=observed_dhash,
                            expected_dhash=spec.expected_dhash,
                            dhash_distance=expected_distance,
                            redacted_region_count=redacted_count,
                            jev_call_id=jev_call_id,
                            jev_status=jev_status,
                            jev_noul_score=score,
                            estimated_cost_usd=est_cost,
                            duration_ms=elapsed,
                            label=spec.label,
                        )
                        raise self._fail_visual_assertion(
                            run_state, receipt, start_mono
                        )
                    elapsed = (time.monotonic() - start_mono) * 1000.0
                    receipt = VisualAssertionReceipt(
                        node_id=node.node_id,
                        lane_id=node.lane_id,
                        phase=phase,
                        passed=True,
                        check_mode="jev_noul",
                        frame_sha256=frame_sha256,
                        observed_dhash=observed_dhash,
                        expected_dhash=spec.expected_dhash,
                        dhash_distance=expected_distance,
                        redacted_region_count=redacted_count,
                        jev_call_id=jev_call_id,
                        jev_status=jev_status,
                        jev_noul_score=score,
                        estimated_cost_usd=est_cost,
                        duration_ms=elapsed,
                        label=spec.label,
                    )
                    with run_state.lock:
                        run_state.visual_assertion_receipts.append(receipt)
                    _emit_cul_decision_effect(
                        action="visual_assertion",
                        consumer_id="fractalpus.cul.swarm_choreographer._execute_node",
                        activation_mechanism="visual_assertion_evaluation",
                        before=f"{receipt.node_id}:{receipt.phase}:checking",
                        after=f"{receipt.node_id}:{receipt.phase}:passed:{receipt.check_mode}",
                        receipt_id=f"{receipt.node_id}:{receipt.phase}",
                        effective=True,
                        detail={
                            "check_mode": receipt.check_mode,
                            "jev_status": receipt.jev_status,
                        },
                    )
                    return receipt

                # Unkeyed / non-ok status -> deterministic fallback
                elapsed = (time.monotonic() - start_mono) * 1000.0
                passed_fallback = not spec.jev_fail_closed
                receipt = VisualAssertionReceipt(
                    node_id=node.node_id,
                    lane_id=node.lane_id,
                    phase=phase,
                    passed=passed_fallback,
                    check_mode="jev_fallback",
                    failure_reason=(
                        f"jev_unavailable:{jev_status}"
                        if not passed_fallback
                        else None
                    ),
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    expected_dhash=spec.expected_dhash,
                    dhash_distance=expected_distance,
                    redacted_region_count=redacted_count,
                    jev_call_id=jev_call_id,
                    jev_status=jev_status,
                    estimated_cost_usd=est_cost,
                    duration_ms=elapsed,
                    label=spec.label,
                )
                if not passed_fallback:
                    raise self._fail_visual_assertion(run_state, receipt, start_mono)
                with run_state.lock:
                    run_state.visual_assertion_receipts.append(receipt)
                _emit_cul_decision_effect(
                    action="visual_assertion",
                    consumer_id="fractalpus.cul.swarm_choreographer._execute_node",
                    activation_mechanism="visual_assertion_evaluation",
                    before=f"{receipt.node_id}:{receipt.phase}:checking",
                    after=f"{receipt.node_id}:{receipt.phase}:passed:{receipt.check_mode}",
                    receipt_id=f"{receipt.node_id}:{receipt.phase}",
                    effective=True,
                    detail={
                        "check_mode": receipt.check_mode,
                        "jev_status": receipt.jev_status,
                    },
                )
                return receipt
            except VisualAssertionError:
                raise
            except Exception as exc:
                elapsed = (time.monotonic() - start_mono) * 1000.0
                passed_fallback = not spec.jev_fail_closed
                receipt = VisualAssertionReceipt(
                    node_id=node.node_id,
                    lane_id=node.lane_id,
                    phase=phase,
                    passed=passed_fallback,
                    check_mode="jev_fallback",
                    failure_reason=(
                        f"jev_error:{type(exc).__name__}"
                        if not passed_fallback
                        else None
                    ),
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    expected_dhash=spec.expected_dhash,
                    dhash_distance=expected_distance,
                    redacted_region_count=redacted_count,
                    jev_status="unavailable",
                    duration_ms=elapsed,
                    label=spec.label,
                )
                if not passed_fallback:
                    raise self._fail_visual_assertion(
                        run_state, receipt, start_mono
                    ) from exc
                with run_state.lock:
                    run_state.visual_assertion_receipts.append(receipt)
                _emit_cul_decision_effect(
                    action="visual_assertion",
                    consumer_id="fractalpus.cul.swarm_choreographer._execute_node",
                    activation_mechanism="visual_assertion_evaluation",
                    before=f"{receipt.node_id}:{receipt.phase}:checking",
                    after=f"{receipt.node_id}:{receipt.phase}:passed:{receipt.check_mode}",
                    receipt_id=f"{receipt.node_id}:{receipt.phase}",
                    effective=True,
                    crash_count=1,
                    detail={
                        "check_mode": receipt.check_mode,
                        "jev_status": receipt.jev_status,
                    },
                )
                return receipt

        elapsed = (time.monotonic() - start_mono) * 1000.0
        receipt = VisualAssertionReceipt(
            node_id=node.node_id,
            lane_id=node.lane_id,
            phase=phase,
            passed=True,
            check_mode="local_dhash",
            frame_sha256=frame_sha256,
            observed_dhash=observed_dhash,
            expected_dhash=spec.expected_dhash,
            dhash_distance=expected_distance,
            duration_ms=elapsed,
            label=spec.label,
        )
        with run_state.lock:
            run_state.visual_assertion_receipts.append(receipt)
        _emit_cul_decision_effect(
            action="visual_assertion",
            consumer_id="fractalpus.cul.swarm_choreographer._execute_node",
            activation_mechanism="visual_assertion_evaluation",
            before=f"{receipt.node_id}:{receipt.phase}:checking",
            after=f"{receipt.node_id}:{receipt.phase}:passed:{receipt.check_mode}",
            receipt_id=f"{receipt.node_id}:{receipt.phase}",
            effective=True,
            detail={"check_mode": receipt.check_mode},
        )
        return receipt

    def _unwind_checkpoint(
        self,
        run_state: _RunState,
        checkpoint_id: str,
        exc: BaseException | None,
        *,
        mark_prior_result_rolled_back: bool,
    ) -> bool:
        with run_state.lock:
            snapshot = run_state.checkpoints_by_id.get(checkpoint_id)
            node = run_state.node_by_checkpoint.get(checkpoint_id)
            if snapshot is None or node is None:
                return False
            if snapshot.status in ("ROLLED_BACK", "ROLLBACK_FAILED", "COMMITTED"):
                return snapshot.status == "ROLLED_BACK"
            state_copy = dict(run_state.checkpoint_state_maps.get(checkpoint_id, {}))
            snapshot_for_hook = replace(snapshot, state_snapshot=state_copy)

        rb_start = time.monotonic()
        rollback_failed = False
        rollback_error_type: str | None = None
        if node.rollback is not None:
            try:
                node.rollback(snapshot_for_hook, exc)
            except Exception as rb_exc:
                rollback_failed = True
                rollback_error_type = type(rb_exc).__name__

        new_status = "ROLLBACK_FAILED" if rollback_failed else "ROLLED_BACK"
        now = time.time()
        rb_duration_ms = (time.monotonic() - rb_start) * 1000.0
        rb_receipt = RollbackReceipt(
            node_id=node.node_id,
            lane_id=node.lane_id,
            checkpoint_id=checkpoint_id,
            status=new_status,
            rollback_registered=node.rollback is not None,
            reason=f"{type(exc).__name__}: {exc}" if exc is not None else "rollback",
            error_type=rollback_error_type,
            duration_ms=rb_duration_ms,
            completed_at=now,
        )
        with run_state.lock:
            updated_cp = replace(
                run_state.checkpoints_by_id[checkpoint_id],
                state_snapshot=state_copy,
                status=new_status,
            )
            run_state.checkpoints_by_id[checkpoint_id] = updated_cp
            run_state.rollback_receipts.append(rb_receipt)
            if checkpoint_id in run_state.uncommitted_order:
                run_state.uncommitted_order.remove(checkpoint_id)
            lane_stack = run_state.lane_uncommitted.get(node.lane_id)
            if lane_stack and checkpoint_id in lane_stack:
                lane_stack.remove(checkpoint_id)
            if node.node_id not in run_state.rolled_back_node_ids:
                run_state.rolled_back_node_ids.append(node.node_id)

            if mark_prior_result_rolled_back:
                existing_res = run_state.node_results.get(node.node_id)
                if existing_res is not None and existing_res.status == "COMPLETED":
                    run_state.node_results[node.node_id] = replace(
                        existing_res,
                        status="ROLLED_BACK",
                        rolled_back=True,
                    )

            vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
            if vd_entry is not None:
                target_vd_status = "FAILED" if rollback_failed else "ROLLED_BACK"
                if vd_entry.status != target_vd_status:
                    updated_vd = replace(
                        vd_entry,
                        status=target_vd_status,
                        updated_at=now,
                    )
                    run_state.watchable_vd_by_node[node.node_id] = updated_vd
                    run_state.watchable_vd_events.append(updated_vd)
        return not rollback_failed

    def _unwind_lane_lifo(
        self,
        run_state: _RunState,
        lane_id: str,
        exc: BaseException | None,
        *,
        exclude_checkpoint_id: str | None = None,
    ) -> None:
        while True:
            with run_state.lock:
                stack = run_state.lane_uncommitted.get(lane_id, [])
                if not stack:
                    return
                cp_id = stack.pop()
                if cp_id in run_state.uncommitted_order:
                    run_state.uncommitted_order.remove(cp_id)
            is_prior = cp_id != exclude_checkpoint_id
            self._unwind_checkpoint(
                run_state,
                cp_id,
                exc,
                mark_prior_result_rolled_back=is_prior,
            )

    def _unwind_all_lifo(
        self,
        run_state: _RunState,
        exc: BaseException | None,
        *,
        only_completed_results: bool = True,
    ) -> None:
        while True:
            with run_state.lock:
                if not run_state.uncommitted_order:
                    return
                cp_id = run_state.uncommitted_order.pop()
                node = run_state.node_by_checkpoint.get(cp_id)
                if node is not None:
                    lane_stack = run_state.lane_uncommitted.get(node.lane_id)
                    if lane_stack and cp_id in lane_stack:
                        lane_stack.remove(cp_id)
                mark_prior = True
                if only_completed_results and node is not None:
                    res = run_state.node_results.get(node.node_id)
                    mark_prior = res is not None and res.status == "COMPLETED"
            self._unwind_checkpoint(
                run_state,
                cp_id,
                exc,
                mark_prior_result_rolled_back=mark_prior,
            )

    def _execute_node(
        self,
        node: ChoreographyNode,
        run_state: _RunState,
        *,
        atomic_all_or_nothing: bool,
    ) -> NodeExecutionResult:
        start_mono = time.monotonic()
        surface_lease: SurfaceSlotLease | None = None
        clipboard_lease: ClipboardLease | None = None
        surface_key_registered = False
        clipboard_holder_registered = False
        desktop_counted = False
        browser_counted = False
        checkpoint_id = ""
        fencing_token = 0
        published_artifact_id: str | None = None
        surface_key = _normalize_surface_key(
            node.surface.surface_kind,
            node.surface.surface_id,
        )

        try:
            if run_state.abort_event.is_set():
                _emit_cul_decision_effect(
                    action="node_execute",
                    consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                    activation_mechanism="choreography_node_execution",
                    before=f"{node.node_id}:pending",
                    after=f"{node.node_id}:SKIPPED_UPSTREAM_FAILED",
                    receipt_id=f"{run_state.run_id}:{node.node_id}",
                    effective=False,
                    detail={"node_id": node.node_id, "status": "SKIPPED_UPSTREAM_FAILED"},
                )
                return NodeExecutionResult(
                    node_id=node.node_id,
                    lane_id=node.lane_id,
                    surface_kind=node.surface.surface_kind,
                    surface_id=node.surface.surface_id,
                    status="SKIPPED_UPSTREAM_FAILED",
                    duration_ms=(time.monotonic() - start_mono) * 1000.0,
                )

            surface_lease = self._pool_scheduler.acquire_surface_lease(
                node.node_id,
                node.surface.app_origin,
                node.surface.surface_kind,
                node.surface.surface_id,
                lease_ttl_sec=node.lease_ttl_sec,
                wait_timeout_sec=node.timeout_s,
                allow_foreground_steal=node.surface.allow_foreground_steal,
                watchable_vd_id=node.surface.watchable_vd_id,
                tab_group_id=node.surface.tab_group_id,
            )
            fencing_token = surface_lease.fencing_token

            with run_state.lock:
                if not surface_lease.focus_isolated:
                    run_state.focus_collision_count += 1
                if surface_key in run_state.active_surface_keys:
                    run_state.focus_collision_count += 1
                    collision = True
                else:
                    collision = False
                    run_state.active_surface_keys.add(surface_key)
                    surface_key_registered = True
                    run_state.active_slots += 1
                    if run_state.active_slots > run_state.peak_concurrent_slots:
                        run_state.peak_concurrent_slots = run_state.active_slots
                    if node.surface.surface_kind in (
                        SURFACE_DESKTOP_HDESK,
                        SURFACE_DESKTOP_WATCHABLE_VD,
                    ):
                        run_state.active_desktops += 1
                        desktop_counted = True
                        if (
                            run_state.active_desktops
                            > run_state.peak_concurrent_desktops
                        ):
                            run_state.peak_concurrent_desktops = (
                                run_state.active_desktops
                            )
                    elif node.surface.surface_kind == SURFACE_BROWSER_TAB_GROUP:
                        run_state.active_browser_groups += 1
                        browser_counted = True
                        if (
                            run_state.active_browser_groups
                            > run_state.peak_concurrent_browser_groups
                        ):
                            run_state.peak_concurrent_browser_groups = (
                                run_state.active_browser_groups
                            )
            if collision:
                raise ChoreographyCollisionError(
                    f"Concurrent active lease on surface {surface_key!r}",
                    code="surface_collision",
                    details={"node_id": node.node_id, "surface_key": surface_key},
                )

            if node.surface.needs_clipboard:
                clipboard_lease = self._pool_scheduler.acquire_clipboard_lease(
                    node.node_id,
                    surface_lease.surface_id,
                    lease_ttl_sec=min(node.lease_ttl_sec, 30.0),
                    wait_timeout_sec=node.timeout_s,
                )
                with run_state.lock:
                    run_state.active_clipboard_holders += 1
                    if run_state.active_clipboard_holders > 1:
                        run_state.clipboard_collision_count += 1
                        run_state.active_clipboard_holders = max(
                            0, run_state.active_clipboard_holders - 1
                        )
                        clip_collision = True
                    else:
                        clip_collision = False
                        clipboard_holder_registered = True
                if clip_collision:
                    raise ChoreographyCollisionError(
                        "Concurrent clipboard lease holder detected",
                        code="clipboard_collision",
                        details={
                            "node_id": node.node_id,
                            "surface_id": surface_lease.surface_id,
                        },
                    )

            if node.surface.surface_kind == SURFACE_DESKTOP_WATCHABLE_VD:
                vd_id = (
                    surface_lease.watchable_vd_id
                    or node.surface.watchable_vd_id
                    or surface_lease.surface_id
                )
                telemetry = WatchableVDTelemetry(
                    vd_id=vd_id,
                    lane_id=node.lane_id,
                    node_id=node.node_id,
                    surface_id=surface_lease.surface_id,
                    status="ACTIVE",
                    focus_stolen=not surface_lease.focus_isolated,
                    fencing_token=fencing_token,
                    updated_at=time.time(),
                )
                with run_state.lock:
                    run_state.watchable_vd_by_node[node.node_id] = telemetry
                    run_state.watchable_vd_events.append(telemetry)

            deadline = start_mono + node.timeout_s
            upstream_artifacts: dict[str, ChoreographyArtifact] = {}
            for topic in node.consumes_topics:
                if topic in upstream_artifacts:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise ChoreographyTimeoutError(
                        f"Node {node.node_id!r} timed out waiting for topic {topic!r}",
                        code="choreography_timeout",
                        details={"node_id": node.node_id, "topic": topic},
                    )
                event = self._bus_bridge.wait_for_lane_wakeup(
                    node.lane_id,
                    topic=topic,
                    run_id=run_state.run_id,
                    timeout_s=0.0,
                )
                if event is None:
                    with run_state.lock:
                        cached = run_state.same_lane_artifacts.get(
                            (node.lane_id, topic)
                        )
                    if cached is not None and cached.source_lane == node.lane_id:
                        _verify_artifact_digest(cached)
                        upstream_artifacts[topic] = cached
                        with run_state.lock:
                            run_state.handoff_events_delivered += 1
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise ChoreographyTimeoutError(
                            f"Node {node.node_id!r} timed out waiting for topic {topic!r}",
                            code="choreography_timeout",
                            details={"node_id": node.node_id, "topic": topic},
                        )
                    event = self._bus_bridge.wait_for_lane_wakeup(
                        node.lane_id,
                        topic=topic,
                        run_id=run_state.run_id,
                        timeout_s=remaining,
                    )
                if event is None:
                    raise ChoreographyTimeoutError(
                        f"Node {node.node_id!r} timed out waiting for topic {topic!r}",
                        code="choreography_timeout",
                        details={"node_id": node.node_id, "topic": topic},
                    )
                if event.pheromone_kind == "repel":
                    raise ChoreographyError(
                        f"Hazard received on topic {topic!r}: {event.reason}",
                        code="CHOREOGRAPHY_HAZARD",
                        details={
                            "node_id": node.node_id,
                            "topic": topic,
                            "reason": event.reason,
                        },
                    )
                if event.artifact is not None:
                    _verify_artifact_digest(event.artifact)
                    upstream_artifacts[topic] = event.artifact
                with run_state.lock:
                    run_state.handoff_events_delivered += 1

            checkpoint_id = f"cp-{uuid.uuid4().hex[:12]}"
            checkpoint = CheckpointSnapshot(
                checkpoint_id=checkpoint_id,
                run_id=run_state.run_id,
                node_id=node.node_id,
                lane_id=node.lane_id,
                surface_kind=node.surface.surface_kind,
                surface_id=surface_lease.surface_id,
                fencing_token=fencing_token,
                captured_at=time.time(),
                state_snapshot={},
                rollback_registered=node.rollback is not None,
                status="CAPTURED",
            )
            with run_state.lock:
                run_state.checkpoints_by_id[checkpoint_id] = checkpoint
                run_state.checkpoint_state_maps[checkpoint_id] = {}
                run_state.node_by_checkpoint[checkpoint_id] = node
                run_state.checkpoint_id_by_node[node.node_id] = checkpoint_id
                run_state.uncommitted_order.append(checkpoint_id)
                run_state.lane_uncommitted.setdefault(node.lane_id, []).append(
                    checkpoint_id
                )

            ctx = ChoreographyContext(
                run_id=run_state.run_id,
                node=node,
                surface_lease=surface_lease,
                clipboard_lease=clipboard_lease,
                bus=self._bus_bridge,
                element_store=self._element_store,
                pool_scheduler=self._pool_scheduler,
                upstream_artifacts=upstream_artifacts,
                checkpoint=checkpoint,
                run_state=run_state,
            )

            if node.pre_visual_assertion is not None:
                self._evaluate_visual_assertion(
                    run_state=run_state,
                    node=node,
                    ctx=ctx,
                    spec=node.pre_visual_assertion,
                    phase="pre",
                )

            remaining_action = deadline - time.monotonic()
            if remaining_action <= 0.0:
                raise ChoreographyTimeoutError(
                    f"Node {node.node_id!r} exceeded timeout_s={node.timeout_s}",
                    code="choreography_timeout",
                    details={"node_id": node.node_id},
                )

            done_event = threading.Event()
            output_box: list[Any] = []
            exc_box: list[BaseException] = []

            def _run_action() -> None:
                try:
                    output_box.append(node.action(ctx))
                except BaseException as action_exc:
                    exc_box.append(action_exc)
                finally:
                    done_event.set()

            action_thread = threading.Thread(
                target=_run_action,
                name=f"choreo-{node.node_id}",
                daemon=True,
            )
            action_thread.start()
            if not done_event.wait(timeout=remaining_action):
                raise ChoreographyTimeoutError(
                    f"Node {node.node_id!r} exceeded timeout_s={node.timeout_s}",
                    code="choreography_timeout",
                    details={"node_id": node.node_id, "timeout_s": node.timeout_s},
                )
            if exc_box:
                raise exc_box[0]

            if node.post_visual_assertion is not None:
                self._evaluate_visual_assertion(
                    run_state=run_state,
                    node=node,
                    ctx=ctx,
                    spec=node.post_visual_assertion,
                    phase="post",
                )

            output = output_box[0] if output_box else None
            if (
                node.produces_topic
                and isinstance(output, Mapping)
                and node.produces_topic not in ctx._published_topics
            ):
                auto_art = ctx.publish_artifact(
                    node.produces_topic,
                    output,
                    target_lanes=node.target_lanes,
                    verified=True,
                )
                published_artifact_id = auto_art.artifact_id
            else:
                published_artifact_id = ctx._last_published_artifact_id

            with run_state.lock:
                vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
                if vd_entry is not None and vd_entry.status != "COMPLETED":
                    updated_vd = replace(
                        vd_entry,
                        status="COMPLETED",
                        updated_at=time.time(),
                    )
                    run_state.watchable_vd_by_node[node.node_id] = updated_vd
                    run_state.watchable_vd_events.append(updated_vd)

            _emit_cul_decision_effect(
                action="node_execute",
                consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                activation_mechanism="choreography_node_execution",
                before=f"{node.node_id}:pending",
                after=f"{node.node_id}:COMPLETED",
                receipt_id=f"{run_state.run_id}:{node.node_id}",
                effective=True,
                detail={
                    "node_id": node.node_id,
                    "lane_id": node.lane_id,
                    "status": "COMPLETED",
                },
            )
            return NodeExecutionResult(
                node_id=node.node_id,
                lane_id=node.lane_id,
                surface_kind=node.surface.surface_kind,
                surface_id=surface_lease.surface_id,
                status="COMPLETED",
                output=output,
                fencing_token=fencing_token,
                checkpoint_id=checkpoint_id,
                rolled_back=False,
                duration_ms=(time.monotonic() - start_mono) * 1000.0,
                published_artifact_id=published_artifact_id,
            )
        except KillSwitchError as exc:
            with run_state.lock:
                if run_state.kill_switch_exc is None:
                    run_state.kill_switch_exc = exc
                run_state.abort_event.set()
            if checkpoint_id:
                self._unwind_checkpoint(
                    run_state,
                    checkpoint_id,
                    exc,
                    mark_prior_result_rolled_back=False,
                )
            _emit_cul_decision_effect(
                action="node_execute",
                consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                activation_mechanism="choreography_node_execution",
                before=f"{node.node_id}:running",
                after=f"{node.node_id}:FAILED:KillSwitchError",
                receipt_id=f"{run_state.run_id}:{node.node_id}",
                effective=False,
                crash_count=1,
                detail={
                    "node_id": node.node_id,
                    "lane_id": node.lane_id,
                    "status": "FAILED",
                    "error_type": type(exc).__name__,
                },
            )
            return NodeExecutionResult(
                node_id=node.node_id,
                lane_id=node.lane_id,
                surface_kind=node.surface.surface_kind,
                surface_id=(
                    surface_lease.surface_id
                    if surface_lease is not None
                    else node.surface.surface_id
                ),
                status="FAILED",
                error_type=type(exc).__name__,
                error_message=str(exc),
                fencing_token=fencing_token,
                checkpoint_id=checkpoint_id,
                rolled_back=bool(checkpoint_id),
                duration_ms=(time.monotonic() - start_mono) * 1000.0,
            )
        except VisualAssertionError as exc:
            run_state.abort_event.set()
            with run_state.lock:
                run_state.visual_assertion_failed = True
            self._unwind_all_lifo(
                run_state,
                exc,
                only_completed_results=False,
            )
            with run_state.lock:
                cp_after = (
                    run_state.checkpoints_by_id.get(checkpoint_id)
                    if checkpoint_id
                    else None
                )
                rolled_back_self = bool(
                    cp_after is not None and cp_after.status == "ROLLED_BACK"
                )
                vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
                if vd_entry is not None:
                    target_vd_status = "ROLLED_BACK" if rolled_back_self else "FAILED"
                    if vd_entry.status != target_vd_status:
                        updated_vd = replace(
                            vd_entry,
                            status=target_vd_status,
                            updated_at=time.time(),
                        )
                        run_state.watchable_vd_by_node[node.node_id] = updated_vd
                        run_state.watchable_vd_events.append(updated_vd)

            hazard_topic = node.produces_topic or f"node.{node.node_id}"
            safe_reason = f"visual_assertion_failed:{node.node_id}"
            try:
                self._bus_bridge.deposit_choreography_hazard(
                    run_state.run_id,
                    hazard_topic,
                    source_lane=node.lane_id,
                    reason=safe_reason,
                    target_lanes=node.target_lanes,
                )
            except (OSError, TimeoutError):
                pass

            node_status = "ROLLED_BACK" if rolled_back_self else "FAILED"
            _emit_cul_decision_effect(
                action="node_execute",
                consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                activation_mechanism="choreography_node_execution",
                before=f"{node.node_id}:running",
                after=f"{node.node_id}:{node_status}:VisualAssertionError",
                receipt_id=f"{run_state.run_id}:{node.node_id}",
                effective=False,
                crash_count=1,
                detail={
                    "node_id": node.node_id,
                    "lane_id": node.lane_id,
                    "status": node_status,
                    "error_type": type(exc).__name__,
                },
            )
            return NodeExecutionResult(
                node_id=node.node_id,
                lane_id=node.lane_id,
                surface_kind=node.surface.surface_kind,
                surface_id=(
                    surface_lease.surface_id
                    if surface_lease is not None
                    else node.surface.surface_id
                ),
                status=node_status,
                error_type=type(exc).__name__,
                error_message=str(exc),
                fencing_token=fencing_token,
                checkpoint_id=checkpoint_id,
                rolled_back=rolled_back_self,
                duration_ms=(time.monotonic() - start_mono) * 1000.0,
            )
        except BaseException as exc:
            is_timeout = isinstance(exc, ChoreographyTimeoutError)
            node_status = "TIMED_OUT" if is_timeout else "FAILED"
            if atomic_all_or_nothing or not self._isolate_lane_failures:
                run_state.abort_event.set()

            rolled_back_self = False
            if checkpoint_id:
                self._unwind_lane_lifo(
                    run_state,
                    node.lane_id,
                    exc,
                    exclude_checkpoint_id=checkpoint_id,
                )
                with run_state.lock:
                    cp_after = run_state.checkpoints_by_id.get(checkpoint_id)
                    rolled_back_self = bool(
                        cp_after is not None and cp_after.status == "ROLLED_BACK"
                    )
            else:
                self._unwind_lane_lifo(run_state, node.lane_id, exc)

            with run_state.lock:
                vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
                if vd_entry is not None:
                    target_vd_status = "ROLLED_BACK" if rolled_back_self else "FAILED"
                    if vd_entry.status != target_vd_status:
                        updated_vd = replace(
                            vd_entry,
                            status=target_vd_status,
                            updated_at=time.time(),
                        )
                        run_state.watchable_vd_by_node[node.node_id] = updated_vd
                        run_state.watchable_vd_events.append(updated_vd)

            hazard_topic = node.produces_topic or f"node.{node.node_id}"
            safe_reason = f"node_failed:{node.node_id}:{type(exc).__name__}"
            try:
                self._bus_bridge.deposit_choreography_hazard(
                    run_state.run_id,
                    hazard_topic,
                    source_lane=node.lane_id,
                    reason=safe_reason,
                    target_lanes=node.target_lanes,
                )
            except (OSError, TimeoutError):
                pass

            _emit_cul_decision_effect(
                action="node_execute",
                consumer_id="fractalpus.cul.swarm_choreographer.execute_graph",
                activation_mechanism="choreography_node_execution",
                before=f"{node.node_id}:running",
                after=f"{node.node_id}:{node_status}:{type(exc).__name__}",
                receipt_id=f"{run_state.run_id}:{node.node_id}",
                effective=False,
                crash_count=1,
                detail={
                    "node_id": node.node_id,
                    "lane_id": node.lane_id,
                    "status": node_status,
                    "error_type": type(exc).__name__,
                },
            )
            return NodeExecutionResult(
                node_id=node.node_id,
                lane_id=node.lane_id,
                surface_kind=node.surface.surface_kind,
                surface_id=(
                    surface_lease.surface_id
                    if surface_lease is not None
                    else node.surface.surface_id
                ),
                status=node_status,
                error_type=type(exc).__name__,
                error_message=str(exc),
                fencing_token=fencing_token,
                checkpoint_id=checkpoint_id,
                rolled_back=rolled_back_self,
                duration_ms=(time.monotonic() - start_mono) * 1000.0,
            )
        finally:
            if clipboard_holder_registered:
                with run_state.lock:
                    run_state.active_clipboard_holders = max(
                        0, run_state.active_clipboard_holders - 1
                    )
            if clipboard_lease is not None:
                self._pool_scheduler.release_clipboard_lease(clipboard_lease)

            if surface_key_registered:
                with run_state.lock:
                    run_state.active_surface_keys.discard(surface_key)
                    run_state.active_slots = max(0, run_state.active_slots - 1)
                    if desktop_counted:
                        run_state.active_desktops = max(
                            0, run_state.active_desktops - 1
                        )
                    if browser_counted:
                        run_state.active_browser_groups = max(
                            0, run_state.active_browser_groups - 1
                        )
            if surface_lease is not None:
                self._pool_scheduler.release_surface_lease(surface_lease)

    def execute_graph(
        self,
        graph: ChoreographyGraph,
        *,
        run_id: str | None = None,
        allow_irreversible: bool = False,
        atomic_all_or_nothing: bool = False,
    ) -> ChoreographyRunReport:
        """Validate and execute *graph* with event-driven parallel DAG scheduling."""
        topo_order = graph.validate(allow_irreversible=allow_irreversible)
        actual_run_id = run_id or f"choreo-{uuid.uuid4().hex[:12]}"
        nodes = graph.nodes

        before_stats = self._pool_scheduler.stats()
        run_state = _RunState(run_id=actual_run_id)

        dependents_map: dict[str, list[str]] = {nid: [] for nid in nodes}
        pending_deps: dict[str, set[str]] = {}
        for nid, node in nodes.items():
            deps = set(node.depends_on)
            pending_deps[nid] = deps
            for dep in deps:
                dependents_map[dep].append(nid)

        topics_by_lane: dict[str, set[str]] = {}
        for node in nodes.values():
            for topic in node.consumes_topics:
                topics_by_lane.setdefault(node.lane_id, set()).add(topic)

        subscription_ids: list[str] = []
        failed_node_ids: list[str] = []

        try:
            # Pre-subscribe all consuming lanes before dispatching any producer.
            for lane_id in sorted(topics_by_lane):
                sub_id = self._bus_bridge.subscribe_lane(
                    lane_id,
                    sorted(topics_by_lane[lane_id]),
                    run_id=actual_run_id,
                )
                subscription_ids.append(sub_id)

            worker_count = (
                max(1, len(nodes))
                if self._max_workers is None
                else max(1, min(self._max_workers, len(nodes) or 1))
            )
            in_flight: dict[Future[NodeExecutionResult], str] = {}
            scheduled: set[str] = set()
            skipped: set[str] = set()

            with ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="swarm-choreo",
            ) as executor:

                def _schedule_ready() -> None:
                    if run_state.abort_event.is_set():
                        return
                    for nid in topo_order:
                        if nid in scheduled or nid in skipped:
                            continue
                        if not pending_deps[nid]:
                            scheduled.add(nid)
                            fut = executor.submit(
                                self._execute_node,
                                nodes[nid],
                                run_state,
                                atomic_all_or_nothing=atomic_all_or_nothing,
                            )
                            in_flight[fut] = nid

                _schedule_ready()

                while in_flight:
                    done, _ = wait(
                        list(in_flight.keys()),
                        return_when=FIRST_COMPLETED,
                    )
                    for fut in done:
                        nid = in_flight.pop(fut)
                        result = fut.result()
                        with run_state.lock:
                            run_state.node_results[nid] = result

                        if result.status == "COMPLETED":
                            for child in dependents_map[nid]:
                                pending_deps[child].discard(nid)
                        else:
                            failed_node_ids.append(nid)
                            transitive = _compute_transitive_dependents(
                                nid,
                                dependents_map,
                            )
                            for dep_nid in sorted(transitive):
                                if dep_nid in scheduled or dep_nid in skipped:
                                    continue
                                skipped.add(dep_nid)
                                dep_node = nodes[dep_nid]
                                with run_state.lock:
                                    run_state.node_results[dep_nid] = (
                                        NodeExecutionResult(
                                            node_id=dep_nid,
                                            lane_id=dep_node.lane_id,
                                            surface_kind=dep_node.surface.surface_kind,
                                            surface_id=dep_node.surface.surface_id,
                                            status="SKIPPED_UPSTREAM_FAILED",
                                        )
                                    )
                    _schedule_ready()

            # Mark any remaining unscheduled nodes (e.g. aborted run) as skipped.
            for nid in topo_order:
                if nid not in run_state.node_results:
                    node = nodes[nid]
                    with run_state.lock:
                        run_state.node_results[nid] = NodeExecutionResult(
                            node_id=nid,
                            lane_id=node.lane_id,
                            surface_kind=node.surface.surface_kind,
                            surface_id=node.surface.surface_id,
                            status="SKIPPED_UPSTREAM_FAILED",
                        )

            # KillSwitch takes highest precedence: unwind all and re-raise.
            if run_state.kill_switch_exc is not None:
                self._unwind_all_lifo(
                    run_state,
                    run_state.kill_switch_exc,
                    only_completed_results=True,
                )
                _emit_cul_decision_effect(
                    action="graph_execute",
                    consumer_id="fractalpus.cul.swarm_choreographer",
                    activation_mechanism="choreography_graph_execution",
                    before=f"{actual_run_id}:running",
                    after=f"{actual_run_id}:ABORTED:KillSwitchError",
                    receipt_id=actual_run_id,
                    effective=False,
                    detail={
                        "run_status": "KILL_SWITCH",
                        "error_type": type(run_state.kill_switch_exc).__name__,
                        "node_count": len(nodes),
                    },
                )
                raise run_state.kill_switch_exc

            if failed_node_ids and (
                atomic_all_or_nothing or run_state.visual_assertion_failed
            ):
                first_exc = ChoreographyError(
                    f"Atomic choreography aborted due to failures: {sorted(failed_node_ids)}",
                    code="atomic_rollback",
                    details={"failed_nodes": sorted(failed_node_ids)},
                )
                self._unwind_all_lifo(
                    run_state,
                    first_exc,
                    only_completed_results=True,
                )
            else:
                with run_state.lock:
                    for cp_id in list(run_state.uncommitted_order):
                        cp = run_state.checkpoints_by_id[cp_id]
                        if cp.status == "CAPTURED":
                            run_state.checkpoints_by_id[cp_id] = replace(
                                cp,
                                status="COMMITTED",
                            )
                    run_state.uncommitted_order.clear()
                    run_state.lane_uncommitted.clear()

            after_stats = self._pool_scheduler.stats()
            scheduler_focus_delta = max(
                0,
                int(after_stats.get("focus_collision_rejections", 0))
                - int(before_stats.get("focus_collision_rejections", 0)),
            )
            scheduler_clipboard_delta = max(
                0,
                int(after_stats.get("clipboard_collision_rejections", 0))
                - int(before_stats.get("clipboard_collision_rejections", 0)),
            )

            with run_state.lock:
                final_results = dict(run_state.node_results)
                checkpoints = tuple(run_state.checkpoints_by_id.values())
                rolled_back_nodes = tuple(run_state.rolled_back_node_ids)
                vd_telemetry = tuple(run_state.watchable_vd_events)
                focus_collisions = (
                    run_state.focus_collision_count + scheduler_focus_delta
                )
                clipboard_collisions = (
                    run_state.clipboard_collision_count + scheduler_clipboard_delta
                )
                completed_nodes = sorted(
                    nid
                    for nid, res in final_results.items()
                    if res.status == "COMPLETED"
                )
                if not failed_node_ids:
                    run_status = "COMMITTED"
                    isolated_siblings: tuple[str, ...] = ()
                elif atomic_all_or_nothing or run_state.visual_assertion_failed or (
                    rolled_back_nodes and not completed_nodes
                ):
                    run_status = "ROLLED_BACK"
                    isolated_siblings = ()
                elif rolled_back_nodes and completed_nodes:
                    run_status = "PARTIAL_ROLLBACK"
                    isolated_siblings = tuple(completed_nodes)
                else:
                    run_status = "FAILED"
                    isolated_siblings = tuple(completed_nodes)

                _emit_cul_decision_effect(
                    action="graph_execute",
                    consumer_id="fractalpus.cul.swarm_choreographer",
                    activation_mechanism="choreography_graph_execution",
                    before=f"{actual_run_id}:running",
                    after=f"{actual_run_id}:{run_status}",
                    receipt_id=actual_run_id,
                    effective=(run_status == "COMMITTED"),
                    detail={
                        "run_status": run_status,
                        "node_count": len(nodes),
                        "completed_count": len(completed_nodes),
                        "failed_count": len(failed_node_ids),
                    },
                )
                return ChoreographyRunReport(
                    run_id=actual_run_id,
                    status=run_status,
                    node_results=final_results,
                    checkpoints=checkpoints,
                    rolled_back_nodes=rolled_back_nodes,
                    isolated_sibling_nodes=isolated_siblings,
                    watchable_vd_telemetry=vd_telemetry,
                    focus_collision_count=focus_collisions,
                    clipboard_collision_count=clipboard_collisions,
                    peak_concurrent_slots=run_state.peak_concurrent_slots,
                    peak_concurrent_desktops=run_state.peak_concurrent_desktops,
                    peak_concurrent_browser_groups=run_state.peak_concurrent_browser_groups,
                    semantic_element_reuses=run_state.semantic_element_reuses,
                    handoff_events_delivered=run_state.handoff_events_delivered,
                    honesty_label=self._honesty_label,
                    visual_assertion_receipts=tuple(
                        run_state.visual_assertion_receipts
                    ),
                    rollback_receipts=tuple(run_state.rollback_receipts),
                )
        finally:
            for sub_id in subscription_ids:
                self._bus_bridge.unsubscribe_lane(sub_id)
