"""DAG graph validation, wave planning, rendering, and sub-playbook composition."""

from __future__ import annotations

import hmac
import math
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass
from typing import Any

from fractalpus.budget.ledger import estimate_hosted_jev_cost_usd
from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    _canonical_json,
    _sha256_hex,
    _utc_now_iso,
)
from fractalpus.smartscripts.dag import (
    DagNode,
    DagPlan,
    DagValidationError,
    canonical_hash,
    lift_plan,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    CompiledPlaybook,
    PlaybookIntegrityError,
    PlaybookRegistry,
    SubPlaybookAnchor,
)
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _MISSING,
    _normalize_sha256,
    _resolve_dotted_path,
    _runner_accepts_child_invoker,
    detect_call_graph_cycles,
)
from fractalpus.smartscripts_cells.pipeline_graph_validator import (
    PipelineStageSpec,
    simulate_pipeline_dry_run,
)

try:
    from smartscript_depot.core.dag import DagManifest as _DepotDagManifest
    from smartscript_depot.core.dag import DagNode as _DepotDagNode
    from smartscript_depot.core.dag import (
        DagValidationError as _DepotDagValidationError,
    )
    from smartscript_depot.core.dag import topological_sort_steps as _depot_topo_sort

    HAS_SMARTSCRIPT_DEPOT: bool = True
except ImportError:
    _DepotDagManifest = None  # type: ignore[assignment,misc]
    _DepotDagNode = None  # type: ignore[assignment,misc]
    _DepotDagValidationError = ValueError  # type: ignore[assignment,misc]
    _depot_topo_sort = None  # type: ignore[assignment]
    HAS_SMARTSCRIPT_DEPOT = False

try:
    from smartscript_depot.frontier.visualize import (
        render_ascii_tree as _depot_render_ascii_tree,
    )
    from smartscript_depot.frontier.visualize import (
        render_mermaid as _depot_render_mermaid,
    )

    HAS_SMARTSCRIPT_DEPOT_VISUALIZE: bool = True
except ImportError:
    _depot_render_ascii_tree = None  # type: ignore[assignment]
    _depot_render_mermaid = None  # type: ignore[assignment]
    HAS_SMARTSCRIPT_DEPOT_VISUALIZE = False

_TEMPLATE_TOKEN_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_FULL_TOKEN_RE = re.compile(r"^\{\{\s*([^{}]+?)\s*\}\}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _validate_finite_non_negative_number(
    value: Any,
    name: str,
    *,
    allow_none: bool = False,
) -> float | None:
    """Validate that *value* is a finite, non-negative int/float (rejecting bools)."""
    if value is None:
        if allow_none:
            return None
        raise DagValidationError(f"{name} must be a finite non-negative number, got None")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DagValidationError(f"{name} must be a finite non-negative number, got {type(value).__name__}")
    num = float(value)
    if not math.isfinite(num) or num < 0.0:
        raise DagValidationError(f"{name} must be finite and non-negative, got {value!r}")
    return num


def _validate_non_negative_int(
    value: Any,
    name: str,
    *,
    allow_none: bool = False,
) -> int | None:
    """Validate that *value* is a non-negative int (rejecting bools and floats)."""
    if value is None:
        if allow_none:
            return None
        raise DagValidationError(f"{name} must be a non-negative int, got None")
    if isinstance(value, bool) or not isinstance(value, int):
        raise DagValidationError(f"{name} must be a non-negative int, got {type(value).__name__}")
    if value < 0:
        raise DagValidationError(f"{name} must be non-negative, got {value!r}")
    return value


def _validate_dag_plan_nodes(plan: DagPlan) -> dict[str, DagNode]:
    """Fail-closed validation for DAG plan node structure, IDs, kinds, specs, and deps."""
    if not hasattr(plan, "nodes") or not isinstance(plan.nodes, Sequence) or isinstance(plan.nodes, (str, bytes)):
        raise DagValidationError("DAG plan must contain a sequence of nodes")
    node_map: dict[str, DagNode] = {}
    for idx, node in enumerate(plan.nodes):
        if not hasattr(node, "id") or not hasattr(node, "kind") or not hasattr(node, "spec") or not hasattr(node, "depends_on"):
            raise DagValidationError(f"DAG node at index {idx} is malformed")
        if not isinstance(node.id, str) or not node.id.strip():
            raise DagValidationError(f"DAG node at index {idx} has invalid or empty id: {node.id!r}")
        if node.id in node_map:
            raise DagValidationError(f"Duplicate node id detected in DAG plan: {node.id!r}")
        if not isinstance(node.kind, str) or not node.kind.strip():
            raise DagValidationError(f"DAG node {node.id!r} has invalid or empty kind: {node.kind!r}")
        if not isinstance(node.spec, Mapping):
            raise DagValidationError(f"DAG node {node.id!r} spec must be a mapping, got {type(node.spec).__name__}")
        for key in ("timeout_s", "timeout"):
            if key in node.spec and node.spec[key] is not None:
                _validate_finite_non_negative_number(node.spec[key], f"node[{node.id!r}].spec.{key}")
        for key in ("max_retries", "retries"):
            if key in node.spec and node.spec[key] is not None:
                _validate_non_negative_int(node.spec[key], f"node[{node.id!r}].spec.{key}")
        if not isinstance(node.depends_on, Sequence) or isinstance(node.depends_on, (str, bytes)):
            raise DagValidationError(f"DAG node {node.id!r} depends_on must be a sequence")
        for dep in node.depends_on:
            if not isinstance(dep, str) or not dep.strip():
                raise DagValidationError(f"DAG node {node.id!r} has invalid dependency id: {dep!r}")
            if dep == node.id:
                raise DagValidationError(f"DAG node {node.id!r} cannot depend on itself")
        node_map[node.id] = node
    return node_map


def _plan_to_depot_manifest(plan: DagPlan | Mapping[str, Any]) -> Any:
    """Convert a Fractalpus ``DagPlan`` or raw dict into a ``smartscript_depot.DagManifest``."""
    if not isinstance(plan, (DagPlan, Mapping)):
        raise DagValidationError(f"DAG plan must be a DagPlan or mapping, got {type(plan).__name__}")
    dag_plan = lift_plan(plan) if isinstance(plan, Mapping) else plan
    _validate_dag_plan_nodes(dag_plan)
    depot_steps = [
        _DepotDagNode(
            id=n.id,
            kind=n.kind,
            ref=str(n.spec.get("ref") or n.spec.get("target_id") or ""),
            params=dict(n.spec),
            depends_on=list(n.depends_on),
        )
        for n in dag_plan.nodes
    ]
    return _DepotDagManifest(
        schema_version=str(getattr(dag_plan, "schema_version", "smartscript.v2")),
        id=str(dag_plan.plan_id),
        name=str(dag_plan.plan_id),
        steps=depot_steps,
    )


def validate_and_simulate_pipeline(
    stages: Sequence[PipelineStageSpec],
    *,
    initial_inputs: Mapping[str, str] | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate a pipeline stage graph and return a side-effect-free dry-run simulation."""
    return simulate_pipeline_dry_run(stages, initial_inputs=initial_inputs)


def compute_execution_waves(plan: DagPlan) -> list[tuple[DagNode, ...]]:
    """Group DAG nodes into dependency-resolved parallel execution waves.

    Delegates missing-dep and cycle validation to ``smartscript_depot.core.dag.topological_sort_steps``
    when available, then layers nodes into deterministic parallel waves.
    """
    node_map = _validate_dag_plan_nodes(plan)
    if not node_map:
        return []

    if HAS_SMARTSCRIPT_DEPOT and _depot_topo_sort is not None and _DepotDagNode is not None:
        depot_nodes = [
            _DepotDagNode(id=n.id, kind=n.kind, params=dict(n.spec), depends_on=list(n.depends_on))
            for n in plan.nodes
        ]
        try:
            _depot_topo_sort(depot_nodes)
        except _DepotDagValidationError as exc:
            raise DagValidationError(str(exc)) from exc

    remaining: dict[str, set[str]] = {}
    for node in plan.nodes:
        deps = set(node.depends_on)
        missing = deps - node_map.keys()
        if missing:
            raise DagValidationError(f"Node {node.id!r} references missing dependencies: {sorted(missing)}")
        remaining[node.id] = deps

    order_index = {node.id: idx for idx, node in enumerate(plan.nodes)}
    waves: list[tuple[DagNode, ...]] = []
    while remaining:
        ready = sorted((nid for nid, deps in remaining.items() if not deps), key=lambda nid: order_index[nid])
        if not ready:
            raise DagValidationError(f"Unresolved dependency cycle detected among nodes: {sorted(remaining)}")
        waves.append(tuple(node_map[nid] for nid in ready))
        ready_set = set(ready)
        for nid in ready:
            del remaining[nid]
        for deps in remaining.values():
            deps.difference_update(ready_set)
    return waves


def render_dag_ascii(plan: DagPlan | Mapping[str, Any]) -> str:
    """Render a DAG plan as a Unicode tree via ``smartscript_depot.frontier.visualize``."""
    if HAS_SMARTSCRIPT_DEPOT_VISUALIZE and _depot_render_ascii_tree is not None:
        return _depot_render_ascii_tree(_plan_to_depot_manifest(plan))
    dag_plan = lift_plan(plan) if isinstance(plan, Mapping) else plan
    lines = [str(dag_plan.plan_id)]
    for node in dag_plan.nodes:
        dep_str = f" <- {','.join(node.depends_on)}" if node.depends_on else ""
        lines.append(f"  - [{node.kind}] {node.id}{dep_str}")
    return "\n".join(lines)


def render_dag_mermaid(plan: DagPlan | Mapping[str, Any]) -> str:
    """Render a DAG plan as Mermaid ``flowchart LR`` via ``smartscript_depot.frontier.visualize``."""
    if HAS_SMARTSCRIPT_DEPOT_VISUALIZE and _depot_render_mermaid is not None:
        return _depot_render_mermaid(_plan_to_depot_manifest(plan))
    dag_plan = lift_plan(plan) if isinstance(plan, Mapping) else plan
    lines = ["flowchart LR"]
    for node in dag_plan.nodes:
        lines.append(f'    {node.id}["{node.id} ({node.kind})"]')
        for dep in node.depends_on:
            lines.append(f"    {dep} --> {node.id}")
    return "\n".join(lines)


def _validate_typed_specs(
    specs: Sequence[InputParamSpec], values: Mapping[str, Any], *, apply_defaults: bool,
    keep_extra: bool, strict_allowed: bool, validate_defaults: bool = True, on_error: Callable[..., Any],
) -> tuple[bool, dict[str, Any], str]:
    from fractalpus.strangler_cells.dag_executor_runtime_helpers import (
        validate_typed_specs as _impl,
    )

    return _impl(
        specs, values, apply_defaults=apply_defaults, keep_extra=keep_extra,
        strict_allowed=strict_allowed, validate_defaults=validate_defaults, on_error=on_error,
    )


# ---------------------------------------------------------------------------
# Sub-playbook composition, typed I/O contracts, and cycle guards
# ---------------------------------------------------------------------------


class SubPlaybookError(CerebellumError):
    """Base exception for sub-playbook composition errors."""


class SubPlaybookCycleError(SubPlaybookError):
    def __init__(self, call_chain: Sequence[str], message: str | None = None) -> None:
        self.call_chain: tuple[str, ...] = tuple(str(node) for node in call_chain)
        super().__init__(message or f"sub-playbook cycle detected: {' -> '.join(self.call_chain)}")


class SubPlaybookContractError(SubPlaybookError):
    def __init__(self, *, field_name: str, direction: str, detail: str, message: str | None = None) -> None:
        if direction not in ("input", "output"):
            raise ValueError(f"direction must be 'input' or 'output', got {direction!r}")
        self.field_name, self.direction, self.detail = str(field_name), direction, str(detail)
        super().__init__(message or f"sub-playbook {direction} contract error for '{self.field_name}': {self.detail}")


class SubPlaybookDepthError(SubPlaybookError):
    def __init__(self, depth: int, max_depth: int, call_chain: Sequence[str] = ()) -> None:
        self.depth, self.max_depth = int(depth), int(max_depth)
        self.call_chain: tuple[str, ...] = tuple(str(node) for node in call_chain)
        chain_str = f" ({' -> '.join(self.call_chain)})" if self.call_chain else ""
        super().__init__(f"sub-playbook recursion depth {self.depth} exceeds explicit max_depth {self.max_depth}{chain_str}")


@dataclass(frozen=True)
class SubPlaybookContract:
    playbook_id: str
    version: int = 1
    sha256: str = ""
    inputs: tuple[InputParamSpec, ...] = ()
    outputs: tuple[InputParamSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": self.playbook_id, "version": self.version, "sha256": self.sha256,
            "inputs": [s.to_dict() for s in self.inputs], "outputs": [s.to_dict() for s in self.outputs],
        }


@dataclass(frozen=True)
class SubPlaybookReceipt:
    playbook_id: str
    version: int
    sha256: str
    status: str
    cache_hit: bool
    cache_key: str
    call_chain: tuple[str, ...]
    depth: int
    bound_inputs: dict[str, Any]
    outputs: dict[str, Any]
    latency_ms: float
    tokens_used: int
    estimated_cost_usd: float
    child_receipts: tuple[SubPlaybookReceipt, ...] = ()
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["call_chain"] = list(self.call_chain)
        d["child_receipts"] = [c.to_dict() for c in self.child_receipts]
        return d


def _bind_value(value: Any, parent_context: Mapping[str, Any], *, field_name: str, strict: bool) -> Any:
    if isinstance(value, str):
        full_match = _FULL_TOKEN_RE.match(value.strip())
        if full_match and value == value.strip():
            resolved = _resolve_dotted_path(full_match.group(1).strip(), parent_context)
            if resolved is _MISSING:
                if strict:
                    raise SubPlaybookContractError(field_name=field_name, direction="input", detail=f"missing context variable '{full_match.group(1).strip()}'")
                return value
            return deepcopy(resolved)
        if "{{" not in value:
            return value

        def _replace(match: re.Match[str]) -> str:
            expr = match.group(1).strip()
            resolved = _resolve_dotted_path(expr, parent_context)
            if resolved is _MISSING:
                if strict:
                    raise SubPlaybookContractError(field_name=field_name, direction="input", detail=f"missing context variable '{expr}'")
                return match.group(0)
            return f"{resolved}"

        return _TEMPLATE_TOKEN_RE.sub(_replace, value)
    if isinstance(value, Mapping):
        return {str(k): _bind_value(v, parent_context, field_name=f"{field_name}.{k}", strict=strict) for k, v in value.items()}
    if isinstance(value, list):
        return [_bind_value(item, parent_context, field_name=f"{field_name}[{idx}]", strict=strict) for idx, item in enumerate(value)]
    return deepcopy(value)


def bind_parameters(bindings: Mapping[str, Any], parent_context: Mapping[str, Any], *, strict: bool = True) -> dict[str, Any]:
    return {str(k): _bind_value(v, parent_context, field_name=str(k), strict=strict) for k, v in bindings.items()}


def validate_contract_values(specs: Sequence[InputParamSpec], values: Mapping[str, Any], *, direction: str, apply_defaults: bool = False) -> dict[str, Any]:
    if direction not in ("input", "output"):
        raise ValueError(f"direction must be 'input' or 'output', got {direction!r}")

    def _raise_contract(field_name: str, detail: str, **_kw: Any) -> str:
        raise SubPlaybookContractError(field_name=field_name, direction=direction, detail=detail)

    _, validated, _ = _validate_typed_specs(specs, values, apply_defaults=apply_defaults, keep_extra=True, strict_allowed=False, on_error=_raise_contract)
    return validated


def compute_acyclic_depth(root_id: str, edges: Mapping[str, Sequence[str]]) -> int:
    memo: dict[str, int] = {}
    visiting: list[str] = []

    def _depth(node: str) -> int:
        if node in visiting:
            raise SubPlaybookCycleError(visiting[visiting.index(node):] + [node])
        if node in memo:
            return memo[node]
        visiting.append(node)
        neighbors = edges.get(node, ())
        result = 0 if not neighbors else 1 + max(_depth(n) for n in neighbors)
        visiting.pop()
        memo[node] = result
        return result

    return _depth(root_id)


def parse_immutable_ref(ref: str) -> tuple[str, str]:
    raw = str(ref or "").strip()
    if "@" not in raw:
        raise SubPlaybookError(f"malformed immutable playbook ref (missing '@'): {ref!r}")
    playbook_id, digest_part = raw.rsplit("@", 1)
    playbook_id, digest = playbook_id.strip(), _normalize_sha256(digest_part)
    if not playbook_id:
        raise SubPlaybookError(f"malformed immutable playbook ref (empty playbook_id): {ref!r}")
    if not _SHA256_HEX_RE.match(digest):
        raise SubPlaybookError(f"malformed immutable playbook ref (invalid sha256 hex): {ref!r}")
    return playbook_id, digest


def apply_output_namespace(receipt: SubPlaybookReceipt, namespace: str) -> dict[str, Any]:
    ns = str(namespace or "").strip()
    return {ns: deepcopy(receipt.outputs)} if ns else deepcopy(receipt.outputs)


class SubPlaybookCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, SubPlaybookReceipt] = {}
        self._hits = self._misses = 0

    @staticmethod
    def make_cache_key(target_playbook_id: str, target_sha256: str, bound_inputs: Mapping[str, Any]) -> str:
        payload = {"playbook_id": str(target_playbook_id), "sha256": _normalize_sha256(target_sha256), "inputs": dict(bound_inputs)}
        try:
            return canonical_hash(payload)
        except Exception:  # noqa: BLE001
            return _sha256_hex(_canonical_json(payload))

    def get(self, key: str) -> SubPlaybookReceipt | None:
        with self._lock:
            receipt = self._entries.get(key)
            if receipt is None:
                self._misses += 1
                return None
            self._hits += 1
            return receipt

    def put(self, key: str, receipt: SubPlaybookReceipt) -> None:
        with self._lock:
            self._entries[key] = receipt

    def invalidate(self, playbook_id: str | None = None) -> int:
        with self._lock:
            if playbook_id is None:
                n = len(self._entries)
                self._entries.clear()
                return n
            keys = [k for k, r in self._entries.items() if r.playbook_id == playbook_id]
            for k in keys:
                del self._entries[k]
            return len(keys)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"hits": self._hits, "misses": self._misses, "entries": len(self._entries)}


@dataclass
class _RegisteredEntry:
    playbook_id: str
    runner: Callable[..., Any]
    contract: SubPlaybookContract
    version: int
    sha256: str
    child_refs: tuple[str, ...]


class SubPlaybookComposer:
    def __init__(self, *, playbook_registry: PlaybookRegistry | None = None, cache: SubPlaybookCache | None = None) -> None:
        self._playbook_registry = playbook_registry
        self._cache = cache if cache is not None else SubPlaybookCache()
        self._entries: dict[str, _RegisteredEntry] = {}

    def register(
        self, playbook_id: str, runner: Callable[..., Any], *, contract: SubPlaybookContract | None = None,
        version: int = 1, sha256: str = "", child_refs: Sequence[str] = (),
    ) -> None:
        pid = str(playbook_id).strip()
        if not pid:
            raise SubPlaybookError("playbook_id must be non-empty")
        norm_sha = _normalize_sha256(sha256)
        resolved = contract if contract is not None else SubPlaybookContract(playbook_id=pid, version=version, sha256=norm_sha)
        self._entries[pid] = _RegisteredEntry(pid, runner, resolved, int(version), norm_sha, tuple(str(r) for r in child_refs))

    def register_compiled(
        self, playbook: CompiledPlaybook, runner: Callable[..., Any] | None = None, *, contract: SubPlaybookContract | None = None,
    ) -> None:
        if playbook.playbook_sha256:
            ok, reason = playbook.verify_seal()
            if not ok:
                raise PlaybookIntegrityError(f"compiled playbook '{playbook.playbook_id}' failed seal verification: {reason}")
            norm_sha = _normalize_sha256(playbook.playbook_sha256)
        else:
            norm_sha = _normalize_sha256(playbook.compute_sha256())
        resolved = contract or SubPlaybookContract(playbook.playbook_id, playbook.version, norm_sha, tuple(playbook.input_schema))
        default_runner = lambda bi: {"playbook_id": playbook.playbook_id, "workflow_name": playbook.workflow_name, "version": playbook.version, "inputs": dict(bi), "executed_at": _utc_now_iso()}
        self.register(playbook.playbook_id, runner or default_runner, contract=resolved, version=playbook.version, sha256=norm_sha)

    def _build_edges(self) -> dict[str, list[str]]:
        return {pid: list(entry.child_refs) for pid, entry in sorted(self._entries.items())}

    def validate_graph(self) -> dict[str, Any]:
        edges = self._build_edges()
        cycles = detect_call_graph_cycles(edges)
        if cycles:
            raise SubPlaybookCycleError(cycles[0])
        return {"acyclic": True, "depths": {pid: compute_acyclic_depth(pid, edges) for pid in sorted(edges)}, "edges": {k: list(v) for k, v in sorted(edges.items())}}

    def _resolve_target(self, anchor: SubPlaybookAnchor) -> _RegisteredEntry:
        pid = anchor.target_playbook_id
        if pid in self._entries:
            return self._entries[pid]
        if self._playbook_registry is not None:
            playbook = (
                self._playbook_registry(pid, anchor.target_version) if callable(self._playbook_registry)
                else (self._playbook_registry.get(pid) if isinstance(self._playbook_registry, Mapping) else None)
            )
            if playbook is not None:
                if playbook.playbook_sha256:
                    ok, reason = playbook.verify_seal()
                    if not ok:
                        raise PlaybookIntegrityError(f"playbook '{pid}' from registry failed seal verification: {reason}")
                    norm_sha = _normalize_sha256(playbook.playbook_sha256)
                else:
                    norm_sha = _normalize_sha256(playbook.compute_sha256())
                contract = SubPlaybookContract(playbook.playbook_id, playbook.version, norm_sha, tuple(playbook.input_schema))
                return _RegisteredEntry(
                    playbook.playbook_id,
                    lambda bi: {"playbook_id": playbook.playbook_id, "workflow_name": playbook.workflow_name, "version": playbook.version, "inputs": dict(bi)},
                    contract, playbook.version, norm_sha, (),
                )
        raise SubPlaybookError(f"sub-playbook '{pid}' is not registered")

    def invoke(
        self, anchor: SubPlaybookAnchor, parent_context: Mapping[str, Any], *,
        active_stack: tuple[str, ...] = (), use_cache: bool = True,
        max_depth: int | None = None, enforce_anchor_depth: bool = False,
    ) -> SubPlaybookReceipt:
        pid = anchor.target_playbook_id
        if pid in active_stack:
            raise SubPlaybookCycleError(active_stack + (pid,))
        eff_max = max_depth if max_depth is not None else (anchor.max_recursion_depth if enforce_anchor_depth else None)
        if eff_max is not None and len(active_stack) >= eff_max:
            raise SubPlaybookDepthError(depth=len(active_stack), max_depth=eff_max, call_chain=active_stack + (pid,))
        entry = self._resolve_target(anchor)
        if anchor.target_sha256 and not hmac.compare_digest(_normalize_sha256(anchor.target_sha256), _normalize_sha256(entry.sha256)):
            raise PlaybookIntegrityError(f"sub-playbook '{pid}' sha256 mismatch: expected {_normalize_sha256(anchor.target_sha256)}, got {_normalize_sha256(entry.sha256)}")
        if anchor.target_version is not None and entry.version != anchor.target_version:
            raise SubPlaybookError(f"sub-playbook '{pid}' version mismatch: expected {anchor.target_version}, got {entry.version}")
        bound_inputs = validate_contract_values(entry.contract.inputs, bind_parameters(anchor.input_bindings, parent_context, strict=True), direction="input", apply_defaults=True)
        new_stack = active_stack + (pid,)
        cache_key = SubPlaybookCache.make_cache_key(pid, entry.sha256, bound_inputs)
        if use_cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                c_cost = estimate_hosted_jev_cost_usd(0, 0, cache_hit=True)
                return SubPlaybookReceipt(
                    cached.playbook_id, cached.version, cached.sha256, cached.status, True, cache_key,
                    new_stack, len(active_stack), deepcopy(bound_inputs), deepcopy(cached.outputs),
                    0.0, 0, 0.0 if c_cost is None else c_cost, cached.child_receipts, cached.error,
                )
        child_receipts: list[SubPlaybookReceipt] = []

        def _child_invoker(child_anchor: SubPlaybookAnchor, child_context: Mapping[str, Any] | None = None) -> SubPlaybookReceipt:
            rec = self.invoke(child_anchor, child_context if child_context is not None else bound_inputs, active_stack=new_stack, use_cache=use_cache, max_depth=max_depth, enforce_anchor_depth=enforce_anchor_depth)
            child_receipts.append(rec)
            return rec

        t0 = time.perf_counter()
        raw_out = entry.runner(bound_inputs, _child_invoker) if _runner_accepts_child_invoker(entry.runner) else entry.runner(bound_inputs)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        if not isinstance(raw_out, Mapping):
            raise SubPlaybookContractError(field_name="outputs", direction="output", detail=f"runner must return a mapping, got '{type(raw_out).__name__}'")
        receipt = SubPlaybookReceipt(
            entry.playbook_id, entry.version, entry.sha256, "ok", False, cache_key, new_stack, len(active_stack),
            deepcopy(bound_inputs), validate_contract_values(entry.contract.outputs, raw_out, direction="output", apply_defaults=False),
            latency_ms, 0, sum(r.estimated_cost_usd for r in child_receipts), tuple(child_receipts), "",
        )
        if use_cache:
            self._cache.put(cache_key, receipt)
        return receipt
