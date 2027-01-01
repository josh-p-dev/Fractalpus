"""Pure-stdlib pipeline graph validator and dry-run simulator.

Validates DAG topology (empty/duplicate stage IDs, unknown upstream references,
self-loops, and N-node cycles via Kahn's algorithm with deterministic cycle
extraction) as well as port-level input/output satisfaction and type matching.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

ERR_EMPTY_STAGE_ID = "ERR_EMPTY_STAGE_ID"
ERR_DUPLICATE_STAGE_ID = "ERR_DUPLICATE_STAGE_ID"
ERR_UNKNOWN_UPSTREAM_REF = "ERR_UNKNOWN_UPSTREAM_REF"
ERR_SELF_LOOP = "ERR_SELF_LOOP"
ERR_CYCLE_DETECTED = "ERR_CYCLE_DETECTED"
ERR_MISSING_REQUIRED_INPUT = "ERR_MISSING_REQUIRED_INPUT"
ERR_INPUT_TYPE_MISMATCH = "ERR_INPUT_TYPE_MISMATCH"
ERR_INVALID_PIPELINE = "ERR_INVALID_PIPELINE"

__all__ = [
    "ERR_CYCLE_DETECTED",
    "ERR_DUPLICATE_STAGE_ID",
    "ERR_EMPTY_STAGE_ID",
    "ERR_INPUT_TYPE_MISMATCH",
    "ERR_INVALID_PIPELINE",
    "ERR_MISSING_REQUIRED_INPUT",
    "ERR_SELF_LOOP",
    "ERR_UNKNOWN_UPSTREAM_REF",
    "PipelineDiagnostic",
    "PipelineGraphValidationError",
    "PipelineStageSpec",
    "PipelineValidationReport",
    "simulate_pipeline_dry_run",
    "validate_pipeline_graph",
]


@dataclass(frozen=True)
class PipelineStageSpec:
    """Declarative specification for a single stage in a pipeline graph."""

    stage_id: str
    dependencies: tuple[str, ...] = ()
    required_inputs: Mapping[str, str] | tuple[str, ...] = ()
    provided_outputs: Mapping[str, str] | tuple[str, ...] = ()
    timeout_s: float | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PipelineDiagnostic:
    """Structured validation diagnostic emitted for a pipeline graph."""

    code: str
    message: str
    stage_id: str = ""
    details: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PipelineValidationReport:
    """Result of validating a pipeline graph."""

    valid: bool
    error_codes: tuple[str, ...]
    diagnostics: tuple[PipelineDiagnostic, ...]
    topological_order: tuple[str, ...]
    missing_inputs: dict[str, tuple[str, ...]]
    cycles: tuple[tuple[str, ...], ...]
    unknown_refs: dict[str, tuple[str, ...]]
    duplicate_stage_ids: tuple[str, ...]
    type_mismatches: tuple[dict[str, str], ...]
    timestamp: str


class PipelineGraphValidationError(ValueError):
    """Raised when dry-run simulation is attempted on an invalid pipeline graph."""

    def __init__(self, report: PipelineValidationReport, message: str | None = None) -> None:
        self.report = report
        if message is None:
            codes = ", ".join(report.error_codes) or ERR_INVALID_PIPELINE
            message = f"Pipeline graph validation failed: {codes}"
        super().__init__(message)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_ports(ports: Mapping[str, str] | Sequence[str] | None) -> dict[str, str]:
    """Normalize port declarations into ``{port_name: normalized_type}``."""
    if not ports:
        return {}
    if isinstance(ports, Mapping):
        return {str(k): (str(v).strip() if v is not None else "any") or "any" for k, v in ports.items()}
    return {str(name): "any" for name in ports}


def _is_concrete_type(port_type: str) -> bool:
    return bool(port_type) and port_type.strip().lower() != "any"


def _find_cycles_deterministic(
    cycle_nodes: set[str],
    deps_map: Mapping[str, tuple[str, ...]],
) -> tuple[tuple[str, ...], ...]:
    """Extract deterministic cycle paths within the subgraph of nodes remaining after Kahn."""
    # Build forward adjacency (dep -> stage) restricted to cycle_nodes.
    adj: dict[str, list[str]] = {nid: [] for nid in cycle_nodes}
    for sid in sorted(cycle_nodes):
        for dep in sorted(set(deps_map.get(sid, ()))):
            if dep in cycle_nodes and dep != sid:
                adj[dep].append(sid)
    for deps in adj.values():
        deps.sort()

    seen_canonical: set[tuple[str, ...]] = set()
    cycles: list[tuple[str, ...]] = []

    def _canonicalize(path: list[str]) -> tuple[str, ...]:
        min_idx = min(range(len(path)), key=lambda i: path[i])
        rotated = path[min_idx:] + path[:min_idx]
        return tuple(rotated)

    # 0=unvisited, 1=visiting, 2=visited
    state: dict[str, int] = {nid: 0 for nid in cycle_nodes}
    stack: list[str] = []
    stack_pos: dict[str, int] = {}

    def _dfs(node: str) -> None:
        state[node] = 1
        stack_pos[node] = len(stack)
        stack.append(node)
        for nxt in adj.get(node, ()):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 0:
                _dfs(nxt)
            elif nxt_state == 1:
                idx = stack_pos[nxt]
                raw_cycle = stack[idx:]
                canon = _canonicalize(raw_cycle)
                if canon not in seen_canonical:
                    seen_canonical.add(canon)
                    cycles.append(canon + (canon[0],))
        stack.pop()
        stack_pos.pop(node, None)
        state[node] = 2

    for start in sorted(cycle_nodes):
        if state[start] == 0:
            _dfs(start)

    cycles.sort()
    return tuple(cycles)


def _compute_upstream_ancestors(
    topo_order: Sequence[str],
    deps_map: Mapping[str, tuple[str, ...]],
) -> dict[str, set[str]]:
    """Compute transitive upstream ancestor stage IDs for each stage in topological order."""
    ancestors: dict[str, set[str]] = {}
    for sid in topo_order:
        anc: set[str] = set()
        for dep in deps_map.get(sid, ()):
            if dep in ancestors:
                anc.add(dep)
                anc.update(ancestors[dep])
        ancestors[sid] = anc
    return ancestors


def _resolve_port_bindings(
    stages_by_id: Mapping[str, PipelineStageSpec],
    topo_order: Sequence[str],
    deps_map: Mapping[str, tuple[str, ...]],
    initial_ports: Mapping[str, str],
) -> tuple[dict[str, tuple[str, ...]], tuple[dict[str, str], ...], dict[str, dict[str, str]]]:
    """Validate required inputs and type compatibility, returning bindings."""
    ancestors = _compute_upstream_ancestors(topo_order, deps_map)
    provided_by_stage: dict[str, dict[str, str]] = {
        sid: _normalize_ports(stage.provided_outputs) for sid, stage in stages_by_id.items()
    }
    topo_pos = {sid: idx for idx, sid in enumerate(topo_order)}

    missing_inputs: dict[str, tuple[str, ...]] = {}
    type_mismatches: list[dict[str, str]] = []
    stage_bindings: dict[str, dict[str, str]] = {}

    for sid in topo_order:
        stage = stages_by_id[sid]
        req_ports = _normalize_ports(stage.required_inputs)
        if not req_ports:
            stage_bindings[sid] = {}
            continue

        direct_deps = sorted(set(deps_map.get(sid, ())), key=lambda d: topo_pos.get(d, -1))
        trans_anc = sorted(ancestors.get(sid, set()) - set(direct_deps), key=lambda d: topo_pos.get(d, -1))
        # Prefer direct dependencies (latest in topo order), then transitive ancestors (latest), then initial_inputs.
        candidate_providers = list(reversed(direct_deps)) + list(reversed(trans_anc))

        missing: list[str] = []
        bindings: dict[str, str] = {}
        for port_name, req_type in sorted(req_ports.items()):
            provider_id: str | None = None
            provided_type: str | None = None

            for cand in candidate_providers:
                cand_outputs = provided_by_stage.get(cand, {})
                if port_name in cand_outputs:
                    provider_id = cand
                    provided_type = cand_outputs[port_name]
                    break

            if provider_id is None and port_name in initial_ports:
                provider_id = "initial"
                provided_type = initial_ports[port_name]

            if provider_id is None:
                missing.append(port_name)
                continue

            bindings[port_name] = provider_id
            if (
                provided_type is not None
                and _is_concrete_type(req_type)
                and _is_concrete_type(provided_type)
                and req_type.strip().lower() != provided_type.strip().lower()
            ):
                type_mismatches.append(
                    {
                        "stage_id": sid,
                        "input": port_name,
                        "provider": provider_id,
                        "expected_type": req_type,
                        "actual_type": provided_type,
                    }
                )

        if missing:
            missing_inputs[sid] = tuple(missing)
        stage_bindings[sid] = bindings

    return missing_inputs, tuple(type_mismatches), stage_bindings


def validate_pipeline_graph(
    stages: Sequence[PipelineStageSpec],
    *,
    initial_inputs: Mapping[str, str] | Sequence[str] | None = None,
) -> PipelineValidationReport:
    """Validate a pipeline DAG for structural integrity, input satisfaction, and port types."""
    diagnostics: list[PipelineDiagnostic] = []
    error_codes_seen: list[str] = []

    def _add_error(code: str, message: str, stage_id: str = "", details: Mapping[str, Any] | None = None) -> None:
        if code not in error_codes_seen:
            error_codes_seen.append(code)
        diagnostics.append(
            PipelineDiagnostic(
                code=code,
                message=message,
                stage_id=stage_id,
                details=dict(details) if details else {},
            )
        )

    stages_by_id: dict[str, PipelineStageSpec] = {}
    duplicate_ids: list[str] = []
    dup_seen: set[str] = set()

    for idx, stage in enumerate(stages):
        sid = stage.stage_id if isinstance(stage.stage_id, str) else ""
        if not sid.strip():
            _add_error(
                ERR_EMPTY_STAGE_ID,
                f"Stage at index {idx} has an empty stage_id.",
                stage_id="",
                details={"index": idx},
            )
            continue
        if sid in stages_by_id:
            if sid not in dup_seen:
                dup_seen.add(sid)
                duplicate_ids.append(sid)
            _add_error(
                ERR_DUPLICATE_STAGE_ID,
                f"Duplicate stage_id '{sid}' detected.",
                stage_id=sid,
                details={"index": idx},
            )
            continue
        stages_by_id[sid] = stage

    valid_ids = set(stages_by_id.keys())
    unknown_refs: dict[str, tuple[str, ...]] = {}
    deps_map: dict[str, tuple[str, ...]] = {}
    self_loop_ids: set[str] = set()

    for sid in sorted(valid_ids):
        stage = stages_by_id[sid]
        cleaned_deps: list[str] = []
        unknown_for_stage: list[str] = []
        for dep in stage.dependencies:
            if dep == sid:
                if sid not in self_loop_ids:
                    self_loop_ids.add(sid)
                    _add_error(
                        ERR_SELF_LOOP,
                        f"Stage '{sid}' cannot depend on itself.",
                        stage_id=sid,
                        details={"dependency": dep},
                    )
                continue
            if dep not in valid_ids:
                if dep not in unknown_for_stage:
                    unknown_for_stage.append(dep)
                _add_error(
                    ERR_UNKNOWN_UPSTREAM_REF,
                    f"Stage '{sid}' references unknown upstream stage '{dep}'.",
                    stage_id=sid,
                    details={"unknown_dependency": dep},
                )
                continue
            if dep not in cleaned_deps:
                cleaned_deps.append(dep)
        if unknown_for_stage:
            unknown_refs[sid] = tuple(sorted(unknown_for_stage))
        deps_map[sid] = tuple(cleaned_deps)

    # Kahn's algorithm for deterministic topological ordering and cycle detection.
    in_degree: dict[str, int] = {sid: len(deps_map[sid]) for sid in valid_ids}
    dependents: dict[str, list[str]] = {sid: [] for sid in valid_ids}
    for sid, deps in deps_map.items():
        for dep in deps:
            dependents[dep].append(sid)

    ready = deque(sorted(sid for sid, deg in in_degree.items() if deg == 0))
    topo_order: list[str] = []
    while ready:
        current = ready.popleft()
        topo_order.append(current)
        next_ready: list[str] = []
        for child in dependents[current]:
            in_degree[child] -= 1
            if in_degree[child] == 0:
                next_ready.append(child)
        if next_ready:
            merged = sorted(list(ready) + next_ready)
            ready = deque(merged)

    cycles: tuple[tuple[str, ...], ...] = ()
    remaining_cycle_nodes = valid_ids - set(topo_order)
    if remaining_cycle_nodes:
        cycles = _find_cycles_deterministic(remaining_cycle_nodes, deps_map)
        if not cycles:
            cycles = (tuple(sorted(remaining_cycle_nodes)),)
        for cyc in cycles:
            _add_error(
                ERR_CYCLE_DETECTED,
                f"Dependency cycle detected: {' -> '.join(cyc)}.",
                stage_id=cyc[0],
                details={"cycle": list(cyc)},
            )

    initial_ports = _normalize_ports(initial_inputs)
    missing_inputs, type_mismatches, _ = _resolve_port_bindings(
        stages_by_id,
        topo_order,
        deps_map,
        initial_ports,
    )

    for sid, missing in sorted(missing_inputs.items()):
        _add_error(
            ERR_MISSING_REQUIRED_INPUT,
            f"Stage '{sid}' is missing required input(s): {', '.join(missing)}.",
            stage_id=sid,
            details={"missing_inputs": list(missing)},
        )

    for mismatch in type_mismatches:
        _add_error(
            ERR_INPUT_TYPE_MISMATCH,
            (
                f"Stage '{mismatch['stage_id']}' input '{mismatch['input']}' expects "
                f"'{mismatch['expected_type']}', got '{mismatch['actual_type']}' "
                f"from '{mismatch['provider']}'."
            ),
            stage_id=mismatch["stage_id"],
            details=mismatch,
        )

    valid = len(error_codes_seen) == 0
    return PipelineValidationReport(
        valid=valid,
        error_codes=tuple(error_codes_seen),
        diagnostics=tuple(diagnostics),
        topological_order=tuple(topo_order),
        missing_inputs=missing_inputs,
        cycles=cycles,
        unknown_refs=unknown_refs,
        duplicate_stage_ids=tuple(sorted(duplicate_ids)),
        type_mismatches=type_mismatches,
        timestamp=_utc_now_iso(),
    )


def _compute_waves(
    topo_order: Sequence[str],
    deps_map: Mapping[str, tuple[str, ...]],
) -> tuple[tuple[str, ...], ...]:
    """Compute level-by-level parallelizable waves sorted deterministically by stage_id."""
    if not topo_order:
        return ()
    levels: dict[str, int] = {}
    max_level = 0
    for sid in topo_order:
        deps = deps_map.get(sid, ())
        lvl = 0 if not deps else 1 + max(levels[d] for d in deps)
        levels[sid] = lvl
        max_level = max(max_level, lvl)

    grouped: list[list[str]] = [[] for _ in range(max_level + 1)]
    for sid in topo_order:
        grouped[levels[sid]].append(sid)
    return tuple(tuple(sorted(wave)) for wave in grouped)


def simulate_pipeline_dry_run(
    stages: Sequence[PipelineStageSpec],
    *,
    initial_inputs: Mapping[str, str] | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Validate a pipeline graph and simulate its execution waves without side effects."""
    report = validate_pipeline_graph(stages, initial_inputs=initial_inputs)
    if not report.valid:
        raise PipelineGraphValidationError(report)

    stages_by_id = {stage.stage_id: stage for stage in stages}
    deps_map = {sid: tuple(dict.fromkeys(stage.dependencies)) for sid, stage in stages_by_id.items()}
    waves = _compute_waves(report.topological_order, deps_map)
    initial_ports = _normalize_ports(initial_inputs)
    _, _, stage_bindings = _resolve_port_bindings(
        stages_by_id,
        report.topological_order,
        deps_map,
        initial_ports,
    )

    return {
        "valid": True,
        "dry_run": True,
        "executed_side_effects": False,
        "topological_order": report.topological_order,
        "waves": waves,
        "wave_count": len(waves),
        "stage_count": len(report.topological_order),
        "stage_bindings": stage_bindings,
        "timestamp": _utc_now_iso(),
    }
