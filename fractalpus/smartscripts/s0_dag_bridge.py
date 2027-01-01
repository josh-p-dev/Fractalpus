"""Native Blood S0 DAG executor bridge and deterministic Python fallback.

Translates topological S0 DAG node graphs into ``native/smartscripts_runtime/``
calls via ``native_executor_bridge`` (stdin/stdout JSON protocol) with a
transparent, byte-equivalent pure-Python fallback when the native binary is
absent, disabled, or unavailable.

Contract guarantees:
- Fail-closed graph validation (duplicate IDs, missing deps, cycles) runs
  *before* any node executes — zero nodes run on invalid graphs.
- Native runtime present and valid: ``runtime_engine == "native_s0"``.
- Native runtime absent/disabled/unavailable: ``runtime_engine == "python_fallback"``.
- Adversarial failure halt: if any node fails (non-zero exit, exception, or
  native step error), every dependent downstream node is deterministically
  halted with ``status="halted"`` and an explicit ``halt_reason``, while the
  exact ``failed_node_id`` is recorded. Independent branches continue cleanly.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.native_executor_bridge import (
    NATIVE_BACKEND,
    SCHEMA_VERSION,
    execute_smartscript_v2_dag,
    resolve_smartscripts_runtime_binary,
)
from fractalpus.smartscripts.native_portal_bridge import check_bucket_a_step
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

RUNTIME_ENGINE_NATIVE = "native_s0"
RUNTIME_ENGINE_FALLBACK = "python_fallback"

_VAR_PATTERN = re.compile(r"\$\{([^{}]+)\}|\{\{([^{}]+)\}\}")
_NATIVE_COMPATIBLE_KINDS = frozenset(
    {"det", "pure_transform", "transform", "command", "native_command"}
)


class S0DagValidationError(ValueError):
    """Fail-closed validation error raised before any S0 DAG node executes."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}:{message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class S0DagNode:
    """Single node definition in an S0 topological DAG."""

    id: str
    kind: str = "pure_transform"
    depends_on: tuple[str, ...] = ()
    template: str = ""
    op: str = "identity"
    argv: tuple[str, ...] = ()
    path: str = ""
    spec: Mapping[str, Any] = field(default_factory=dict)
    handler: Callable[[Mapping[str, Any]], Any] | None = None

    def to_step_dict(self) -> dict[str, Any]:
        """Serialize this node into a ``smartscript.v2`` step mapping."""
        step: dict[str, Any] = {
            "id": self.id,
            "depends_on": list(self.depends_on),
        }
        kind = self.kind.strip().lower()
        if kind in {"command", "native_command"} or self.argv:
            step["kind"] = "command"
            step["argv"] = list(self.argv)
        else:
            step["kind"] = "pure_transform"
            step["op"] = self.op
            step["template"] = self.template
            if self.path:
                step["path"] = self.path
            for key in ("value", "input", "values", "args", "sep", "transform"):
                if key in self.spec:
                    step[key] = self.spec[key]
        return step


@dataclass(frozen=True)
class S0DagNodeReceipt:
    """Per-node execution receipt emitted by the S0 DAG bridge."""

    node_id: str
    status: str
    output: Any = None
    error: str = ""
    exit_code: int = 0
    halt_reason: str = ""
    runtime_engine: str = RUNTIME_ENGINE_FALLBACK
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "status": self.status,
            "output": self.output,
            "error": self.error,
            "exit_code": self.exit_code,
            "halt_reason": self.halt_reason,
            "runtime_engine": self.runtime_engine,
            "latency_ms": self.latency_ms,
        }


@dataclass(frozen=True)
class S0DagExecutionReceipt:
    """Overall execution receipt for an S0 DAG run."""

    workflow_id: str
    ok: bool
    runtime_engine: str
    execution_order: tuple[str, ...]
    node_receipts: tuple[S0DagNodeReceipt, ...]
    outputs: dict[str, Any]
    canonical_sha256: str
    failed_node_id: str | None = None
    halted_node_ids: tuple[str, ...] = ()
    error_code: str = ""
    error: str = ""
    fallback_reason: str | None = None
    binary_sha256: str | None = None
    wall_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "ok": self.ok,
            "runtime_engine": self.runtime_engine,
            "execution_order": list(self.execution_order),
            "node_receipts": [r.to_dict() for r in self.node_receipts],
            "outputs": dict(self.outputs),
            "canonical_sha256": self.canonical_sha256,
            "failed_node_id": self.failed_node_id,
            "halted_node_ids": list(self.halted_node_ids),
            "error_code": self.error_code,
            "error": self.error,
            "fallback_reason": self.fallback_reason,
            "binary_sha256": self.binary_sha256,
            "wall_ms": self.wall_ms,
        }


def resolve_s0_runtime_binary(native_bin: str | Path | None = None) -> Path | None:
    """Resolve the native Blood ``smartscripts_runtime`` binary if available."""
    return resolve_smartscripts_runtime_binary(native_bin=native_bin)


def _canonical_outputs_json(outputs: Mapping[str, Any]) -> str:
    return json.dumps(dict(outputs), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _outputs_sha256(outputs: Mapping[str, Any]) -> str:
    return hashlib.sha256(_canonical_outputs_json(outputs).encode("utf-8")).hexdigest()


def _coerce_node(raw: S0DagNode | Mapping[str, Any]) -> S0DagNode:
    if isinstance(raw, S0DagNode):
        return raw
    if not isinstance(raw, Mapping):
        raise S0DagValidationError("INVALID_STEP", f"expected S0DagNode or mapping, got {type(raw).__name__}")
    node_id = str(raw.get("id") or raw.get("step_id") or "").strip()
    kind = str(raw.get("kind") or raw.get("step_kind") or "pure_transform").strip().lower()
    raw_deps = raw.get("depends_on") or ()
    deps = tuple(str(d).strip() for d in raw_deps if str(d).strip())
    raw_argv = raw.get("argv") or raw.get("command_argv") or ()
    argv = tuple(str(a) for a in raw_argv) if isinstance(raw_argv, Sequence) and not isinstance(raw_argv, (str, bytes)) else ()
    raw_handler = raw.get("handler")
    handler = raw_handler if callable(raw_handler) else None
    spec = dict(raw.get("spec") or {}) if isinstance(raw.get("spec"), Mapping) else {}
    for k in ("value", "input", "values", "args", "sep", "transform"):
        if k in raw and k not in spec:
            spec[k] = raw[k]
    return S0DagNode(
        id=node_id,
        kind=kind,
        depends_on=deps,
        template=str(raw.get("template") or ""),
        op=str(raw.get("op") or raw.get("transform") or "identity").strip().lower(),
        argv=argv,
        path=str(raw.get("path") or ""),
        spec=spec,
        handler=handler,
    )


def topological_sort_s0_dag(
    nodes: Sequence[S0DagNode | Mapping[str, Any]],
) -> tuple[list[str], dict[str, S0DagNode]]:
    """Deterministic Kahn's topological sort preserving input order among ready nodes.

    Raises ``S0DagValidationError`` with code ``INVALID_STEP``, ``DUPLICATE_STEP_ID``,
    ``MISSING_DEPENDENCY``, or ``CYCLE_DETECTED`` before any node runs.
    """
    by_id: dict[str, S0DagNode] = {}
    order_index: dict[str, int] = {}

    for idx, raw in enumerate(nodes):
        node = _coerce_node(raw)
        if not node.id:
            raise S0DagValidationError("INVALID_STEP", f"step at index {idx} has empty id")
        if node.id in by_id:
            raise S0DagValidationError("DUPLICATE_STEP_ID", f"duplicate step id '{node.id}'")
        by_id[node.id] = node
        order_index[node.id] = idx

    in_degree: dict[str, int] = {nid: 0 for nid in by_id}
    dependents: dict[str, list[str]] = {nid: [] for nid in by_id}

    for nid, node in by_id.items():
        seen: set[str] = set()
        for dep in node.depends_on:
            if dep == nid:
                raise S0DagValidationError("CYCLE_DETECTED", f"self-cycle detected on step '{nid}'")
            if dep not in by_id:
                raise S0DagValidationError(
                    "MISSING_DEPENDENCY",
                    f"step '{nid}' depends on missing step '{dep}'",
                )
            if dep in seen:
                continue
            seen.add(dep)
            in_degree[nid] += 1
            dependents[dep].append(nid)

    ready = sorted((nid for nid, deg in in_degree.items() if deg == 0), key=lambda s: order_index[s])
    execution_order: list[str] = []
    while ready:
        current = ready.pop(0)
        execution_order.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
        ready.sort(key=lambda s: order_index[s])

    if len(execution_order) != len(by_id):
        raise S0DagValidationError("CYCLE_DETECTED", "cycle detected in workflow DAG")

    return execution_order, by_id


def _bind_template(
    value: str,
    inputs: Mapping[str, Any],
    step_outputs: Mapping[str, Any],
) -> str:
    def _replace(match: re.Match[str]) -> str:
        expr = (match.group(1) or match.group(2) or "").strip()
        if expr.startswith("steps.") and expr.endswith(".output"):
            sid = expr[len("steps.") : -len(".output")].strip()
            return str(step_outputs.get(sid, ""))
        if expr in inputs:
            return str(inputs[expr])
        return match.group(0)

    return _VAR_PATTERN.sub(_replace, value)


def _apply_pure_transform(
    node: S0DagNode,
    inputs: Mapping[str, Any],
    step_outputs: Mapping[str, Any],
) -> str:
    raw_value = node.template
    if not raw_value and node.spec.get("value") is not None:
        raw_value = str(node.spec["value"])
    elif not raw_value and node.spec.get("input") is not None:
        raw_value = str(node.spec["input"])
    bound = _bind_template(raw_value, inputs, step_outputs)
    if node.op == "upper":
        return bound.upper()
    if node.op == "lower":
        return bound.lower()
    if node.op == "strip":
        return bound.strip()
    if node.op == "concat":
        items = node.spec.get("values") or node.spec.get("args") or ()
        sep = str(node.spec.get("sep") or "")
        return sep.join(_bind_template(str(x), inputs, step_outputs) for x in items)
    return bound


def _execute_node_python(
    node: S0DagNode,
    inputs: Mapping[str, Any],
    step_outputs: Mapping[str, Any],
    *,
    dry_run: bool,
    timeout_s: float,
) -> S0DagNodeReceipt:
    t0 = time.perf_counter()
    if node.handler is not None:
        try:
            ctx = {"node_id": node.id, "inputs": dict(inputs), "outputs": dict(step_outputs)}
            out = node.handler(ctx)
            return S0DagNodeReceipt(
                node_id=node.id,
                status="ok",
                output=out,
                exit_code=0,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001
            return S0DagNodeReceipt(
                node_id=node.id,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                exit_code=1,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

    kind = node.kind.strip().lower()
    if kind in {"command", "native_command"}:
        bound_argv = [_bind_template(str(arg), inputs, step_outputs) for arg in node.argv]
        try:
            check_bucket_a_step(argv=bound_argv, path=node.path or None)
        except ValueError as exc:
            return S0DagNodeReceipt(
                node_id=node.id,
                status="failed",
                error=str(exc),
                exit_code=1,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        if dry_run:
            return S0DagNodeReceipt(
                node_id=node.id,
                status="ok",
                output=" ".join(bound_argv),
                exit_code=0,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        try:
            proc = subprocess.run(
                bound_argv,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                shell=False,
                timeout=timeout_s,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            return S0DagNodeReceipt(
                node_id=node.id,
                status="failed",
                error="timeout",
                exit_code=124,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        except OSError as exc:
            return S0DagNodeReceipt(
                node_id=node.id,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                exit_code=127,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        stdout = proc.stdout.strip()
        if proc.returncode != 0:
            return S0DagNodeReceipt(
                node_id=node.id,
                status="failed",
                output=stdout,
                error=proc.stderr.strip() or f"exit_code:{proc.returncode}",
                exit_code=proc.returncode,
                runtime_engine=RUNTIME_ENGINE_FALLBACK,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
        return S0DagNodeReceipt(
            node_id=node.id,
            status="ok",
            output=stdout,
            exit_code=0,
            runtime_engine=RUNTIME_ENGINE_FALLBACK,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )

    output = _apply_pure_transform(node, inputs, step_outputs)
    try:
        check_bucket_a_step(path=node.path or None, inputs={"output": output})
    except ValueError as exc:
        return S0DagNodeReceipt(
            node_id=node.id,
            status="failed",
            error=str(exc),
            exit_code=1,
            runtime_engine=RUNTIME_ENGINE_FALLBACK,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )
    return S0DagNodeReceipt(
        node_id=node.id,
        status="ok",
        output=output,
        exit_code=0,
        runtime_engine=RUNTIME_ENGINE_FALLBACK,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
    )


def dispatch_s0_node(
    node: S0DagNode | Mapping[str, Any],
    inputs: Mapping[str, Any] | None = None,
    step_outputs: Mapping[str, Any] | None = None,
    *,
    dry_run: bool = True,
    native_bin: str | Path | None = None,
    prefer_native: bool = True,
    timeout_s: float = 10.0,
) -> S0DagNodeReceipt:
    """Dispatch a single S0 node through native Blood runtime or Python fallback."""
    coerced = _coerce_node(node)
    if prefer_native and coerced.handler is None:
        receipt = execute_s0_dag(
            [coerced],
            inputs=inputs,
            workflow_id=f"node:{coerced.id}",
            dry_run=dry_run,
            prefer_native=True,
            native_bin=native_bin,
            timeout_s=timeout_s,
        )
        if receipt.node_receipts:
            return receipt.node_receipts[0]
    return _execute_node_python(
        coerced,
        dict(inputs or {}),
        dict(step_outputs or {}),
        dry_run=dry_run,
        timeout_s=timeout_s,
    )


def _dag_can_use_native(by_id: Mapping[str, S0DagNode]) -> bool:
    if not by_id:
        return False
    for node in by_id.values():
        if node.handler is not None:
            return False
        if node.kind.strip().lower() not in _NATIVE_COMPATIBLE_KINDS:
            return False
    return True


def _build_receipt_from_native(
    *,
    workflow_id: str,
    execution_order: list[str],
    by_id: Mapping[str, S0DagNode],
    native_res: Mapping[str, Any],
) -> S0DagExecutionReceipt:
    native_steps = native_res.get("steps") or []
    step_by_id: dict[str, Mapping[str, Any]] = {
        str(s.get("id", "")): s for s in native_steps if isinstance(s, Mapping)
    }
    avg_ms = float(native_res.get("native_elapsed_ms") or 0.0) / max(1, len(native_steps))
    receipts: list[S0DagNodeReceipt] = []
    outputs: dict[str, Any] = {}
    failed_ids: set[str] = set()
    halted_ids: list[str] = []
    halted_set: set[str] = set()
    first_failed_id: str | None = None
    first_error = str(native_res.get("error") or "")

    for nid in execution_order:
        node = by_id[nid]
        blocking = next((d for d in node.depends_on if d in failed_ids or d in halted_set), None)
        step = step_by_id.get(nid)
        if blocking is not None and (step is None or not step.get("ok")):
            halted_set.add(nid)
            halted_ids.append(nid)
            receipts.append(
                S0DagNodeReceipt(
                    node_id=nid,
                    status="halted",
                    exit_code=-1,
                    halt_reason=f"dependency_failed:{blocking}",
                    runtime_engine=RUNTIME_ENGINE_NATIVE,
                    latency_ms=0.0,
                )
            )
            continue
        if step is None:
            halted_set.add(nid)
            halted_ids.append(nid)
            receipts.append(
                S0DagNodeReceipt(
                    node_id=nid,
                    status="halted",
                    exit_code=-1,
                    halt_reason="not_executed_by_native",
                    runtime_engine=RUNTIME_ENGINE_NATIVE,
                    latency_ms=0.0,
                )
            )
            continue
        if step.get("ok") is True:
            out_val = step.get("output")
            outputs[nid] = out_val
            receipts.append(
                S0DagNodeReceipt(
                    node_id=nid,
                    status="ok",
                    output=out_val,
                    exit_code=int(step.get("exit_code") or 0),
                    runtime_engine=RUNTIME_ENGINE_NATIVE,
                    latency_ms=avg_ms,
                )
            )
        else:
            failed_ids.add(nid)
            if first_failed_id is None:
                first_failed_id = nid
            err_text = str(step.get("error") or first_error or "native_step_failed")
            if not first_error:
                first_error = err_text
            receipts.append(
                S0DagNodeReceipt(
                    node_id=nid,
                    status="failed",
                    output=step.get("output"),
                    error=err_text,
                    exit_code=int(step.get("exit_code") or 1),
                    runtime_engine=RUNTIME_ENGINE_NATIVE,
                    latency_ms=avg_ms,
                )
            )

    overall_ok = bool(native_res.get("ok")) and first_failed_id is None
    return S0DagExecutionReceipt(
        workflow_id=workflow_id,
        ok=overall_ok,
        runtime_engine=RUNTIME_ENGINE_NATIVE,
        execution_order=tuple(execution_order),
        node_receipts=tuple(receipts),
        outputs=outputs,
        canonical_sha256=_outputs_sha256(outputs),
        failed_node_id=first_failed_id,
        halted_node_ids=tuple(halted_ids),
        error_code=str(native_res.get("error_code") or ("" if overall_ok else "STEP_FAILED")),
        error="" if overall_ok else first_error,
        fallback_reason=None,
        binary_sha256=native_res.get("binary_sha256"),
        wall_ms=float(native_res.get("wall_ms") or 0.0),
    )


def execute_s0_dag(
    nodes: Sequence[S0DagNode | Mapping[str, Any]],
    inputs: Mapping[str, Any] | None = None,
    *,
    workflow_id: str = "s0_dag",
    dry_run: bool = True,
    prefer_native: bool = True,
    native_bin: str | Path | None = None,
    timeout_s: float = 10.0,
) -> S0DagExecutionReceipt:
    """Execute an S0 DAG via native Blood runtime with deterministic Python fallback.

    Validates topology (duplicates, missing dependencies, cycles) *before*
    executing any node. Raises ``S0DagValidationError`` on invalid graphs.
    """
    t0 = time.perf_counter()
    execution_order, by_id = topological_sort_s0_dag(nodes)
    raw_inputs = dict(inputs or {})
    fallback_reason: str | None = None

    if prefer_native and _dag_can_use_native(by_id):
        workflow = {
            "schema_version": SCHEMA_VERSION,
            "workflow_id": workflow_id,
            "dry_run": dry_run,
            "input_schema": [],
            "steps": [by_id[nid].to_step_dict() for nid in execution_order],
        }
        native_res = execute_smartscript_v2_dag(
            workflow,
            raw_inputs,
            dry_run=dry_run,
            prefer_native=True,
            native_bin=native_bin,
            timeout_s=timeout_s,
        )
        if native_res.get("used_native") is True:
            return _build_receipt_from_native(
                workflow_id=workflow_id,
                execution_order=execution_order,
                by_id=by_id,
                native_res=native_res,
            )
        fallback_reason = str(native_res.get("fallback_reason") or "native_unavailable")
    elif not prefer_native:
        fallback_reason = "prefer_native_disabled"
    else:
        fallback_reason = "python_handler_present" if any(n.handler is not None for n in by_id.values()) else "nodes_incompatible"

    receipts: list[S0DagNodeReceipt] = []
    outputs: dict[str, Any] = {}
    failed_ids: set[str] = set()
    halted_ids: list[str] = []
    halted_set: set[str] = set()
    first_failed_id: str | None = None
    first_error = ""

    for nid in execution_order:
        node = by_id[nid]
        blocking = next((d for d in node.depends_on if d in failed_ids or d in halted_set), None)
        if blocking is not None:
            halted_set.add(nid)
            halted_ids.append(nid)
            receipts.append(
                S0DagNodeReceipt(
                    node_id=nid,
                    status="halted",
                    exit_code=-1,
                    halt_reason=f"dependency_failed:{blocking}",
                    runtime_engine=RUNTIME_ENGINE_FALLBACK,
                    latency_ms=0.0,
                )
            )
            continue

        nr = _execute_node_python(node, raw_inputs, outputs, dry_run=dry_run, timeout_s=timeout_s)
        receipts.append(nr)
        if nr.status == "ok":
            outputs[nid] = nr.output
        else:
            failed_ids.add(nid)
            if first_failed_id is None:
                first_failed_id = nid
                first_error = nr.error

    overall_ok = first_failed_id is None
    return S0DagExecutionReceipt(
        workflow_id=workflow_id,
        ok=overall_ok,
        runtime_engine=RUNTIME_ENGINE_FALLBACK,
        execution_order=tuple(execution_order),
        node_receipts=tuple(receipts),
        outputs=outputs,
        canonical_sha256=_outputs_sha256(outputs),
        failed_node_id=first_failed_id,
        halted_node_ids=tuple(halted_ids),
        error_code="" if overall_ok else "STEP_FAILED",
        error="" if overall_ok else first_error,
        fallback_reason=fallback_reason,
        binary_sha256=None,
        wall_ms=(time.perf_counter() - t0) * 1000.0,
    )


def verify_s0_dag_parity(
    nodes: Sequence[S0DagNode | Mapping[str, Any]],
    inputs: Mapping[str, Any] | None = None,
    *,
    workflow_id: str = "s0_dag",
    dry_run: bool = True,
    native_bin: str | Path | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Run native and Python S0 DAG executors and verify canonical SHA-256 parity."""
    native_receipt = execute_s0_dag(
        nodes,
        inputs=inputs,
        workflow_id=workflow_id,
        dry_run=dry_run,
        prefer_native=True,
        native_bin=native_bin,
        timeout_s=timeout_s,
    )
    python_receipt = execute_s0_dag(
        nodes,
        inputs=inputs,
        workflow_id=workflow_id,
        dry_run=dry_run,
        prefer_native=False,
        timeout_s=timeout_s,
    )

    mismatches: list[str] = []
    if native_receipt.ok != python_receipt.ok:
        mismatches.append("ok")
    if native_receipt.execution_order != python_receipt.execution_order:
        mismatches.append("execution_order")
    if native_receipt.canonical_sha256 != python_receipt.canonical_sha256:
        mismatches.append("canonical_sha256")
    if native_receipt.outputs != python_receipt.outputs:
        mismatches.append("outputs")

    return {
        "schema_version": SCHEMA_VERSION,
        "parity_ok": not mismatches,
        "used_native": native_receipt.runtime_engine == RUNTIME_ENGINE_NATIVE,
        "native_runtime_engine": native_receipt.runtime_engine,
        "python_runtime_engine": python_receipt.runtime_engine,
        "native_sha256": native_receipt.canonical_sha256,
        "python_sha256": python_receipt.canonical_sha256,
        "fallback_reason": native_receipt.fallback_reason,
        "mismatches": mismatches,
        "native": native_receipt.to_dict(),
        "python": python_receipt.to_dict(),
    }


def build_s0_workflow_from_plan(
    plan: Any,
    *,
    callables: Mapping[str, Callable[..., Any]] | None = None,
) -> dict[str, Any] | None:
    """Translate a ``DagPlan`` into a ``smartscript.v2`` workflow mapping if S0-compatible."""
    nodes = getattr(plan, "nodes", None)
    if not nodes:
        return None
    registered = callables or {}
    steps: list[dict[str, Any]] = []
    for node in nodes:
        if node.kind not in _NATIVE_COMPATIBLE_KINDS:
            return None
        spec = dict(node.spec)
        if spec.get("callable") is not None or spec.get("portal_verb") is not None:
            return None
        target_id = spec.get("target_id")
        if isinstance(target_id, str) and target_id.strip() in registered:
            return None
        step: dict[str, Any] = {
            "id": node.id,
            "depends_on": list(node.depends_on),
        }
        if node.kind in {"command", "native_command"} or spec.get("argv") or spec.get("command_argv"):
            step["kind"] = "command"
            step["argv"] = list(spec.get("argv") or spec.get("command_argv") or [])
        else:
            step["kind"] = "pure_transform"
            for key in ("op", "transform", "template", "value", "input", "values", "args", "sep", "path"):
                if key in spec:
                    step[key] = spec[key]
        steps.append(step)
    return {
        "schema_version": SCHEMA_VERSION,
        "workflow_id": str(getattr(plan, "plan_id", "s0_plan")),
        "input_schema": [],
        "steps": steps,
    }


def execute_plan_via_s0_bridge(
    plan: Any,
    *,
    context: Mapping[str, Any] | None = None,
    callables: Mapping[str, Callable[..., Any]] | None = None,
    dry_run: bool = True,
    prefer_native: bool = True,
    native_bin: str | Path | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any] | None:
    """Execute a ``DagPlan`` through the native S0 DAG bridge if compatible."""
    if not prefer_native:
        return None
    workflow = build_s0_workflow_from_plan(plan, callables=callables)
    if workflow is None:
        return None
    ctx = context or {}
    raw_inputs = dict(ctx["inputs"]) if isinstance(ctx.get("inputs"), Mapping) else dict(ctx)
    return execute_smartscript_v2_dag(
        workflow,
        raw_inputs,
        dry_run=dry_run,
        prefer_native=True,
        native_bin=native_bin,
        timeout_s=timeout_s,
    )


__all__ = [
    "NATIVE_BACKEND",
    "RUNTIME_ENGINE_FALLBACK",
    "RUNTIME_ENGINE_NATIVE",
    "SCHEMA_VERSION",
    "S0DagExecutionReceipt",
    "S0DagNode",
    "S0DagNodeReceipt",
    "S0DagValidationError",
    "build_s0_workflow_from_plan",
    "dispatch_s0_node",
    "execute_plan_via_s0_bridge",
    "execute_s0_dag",
    "resolve_s0_runtime_binary",
    "topological_sort_s0_dag",
    "verify_s0_dag_parity",
]
