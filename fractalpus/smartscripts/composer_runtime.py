"""Declarative SmartScript composition runtime.

Pure Python 3.10+ stdlib. Executes single-pack (``uses``), sequential typed
pipelines (``pipe``), concurrent ``fanout -> join`` DAGs, and compiled
:class:`~fractalpus.smartscripts.port_graph.CompositionPlan` /
``smartscript.v2`` manifests with fail-closed port type validation, safe
AST-based ``when`` condition evaluation, and honest per-node receipts.
"""

from __future__ import annotations

import ast
import concurrent.futures
import graphlib
import inspect
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.nl_composer_v2 import (
    ComposedDagResult,
    NLComposerV2Error,
    compose_nl_to_dag,
    validate_composed_dag,
)
from fractalpus.smartscripts.port_graph import (
    PLAN_SCHEMA_VERSION,
    CompositionPlan,
    PackPortNode,
    PortSpec,
    is_port_compatible,
    load_port_catalog,
)

__all__ = [
    "ComposedDagResult",
    "ComposerError",
    "CompositionCycleError",
    "CompositionReceipt",
    "MissingRequiredPortError",
    "NLComposerV2Error",
    "NodeRunReceipt",
    "NodeTimeoutError",
    "PortTypeMismatchError",
    "UnknownPackError",
    "UnsafeConditionError",
    "compose_nl_to_dag",
    "evaluate_when",
    "execute_composition",
    "execute_nl_composition",
    "validate_composed_dag",
    "validate_port_bindings",
]


# ---------------------------------------------------------------------------
# Structured Exceptions
# ---------------------------------------------------------------------------


class ComposerError(RuntimeError):
    """Base error for SmartScript composition validation and execution."""


class PortTypeMismatchError(ComposerError):
    """Raised when an upstream port type is incompatible with a consumer port."""

    def __init__(
        self,
        producer_id: str,
        producer_port: str,
        producer_type: str,
        consumer_id: str,
        consumer_port: str,
        consumer_type: str,
        message: str | None = None,
    ) -> None:
        self.producer_id = producer_id
        self.producer_port = producer_port
        self.producer_type = producer_type
        self.consumer_id = consumer_id
        self.consumer_port = consumer_port
        self.consumer_type = consumer_type
        detail = message or (
            f"Port type mismatch: {producer_id}.{producer_port} ({producer_type}) "
            f"is not compatible with {consumer_id}.{consumer_port} ({consumer_type})"
        )
        super().__init__(detail)


class MissingRequiredPortError(ComposerError):
    """Raised when a consumer node is missing one or more required input ports."""

    def __init__(
        self,
        node_id: str,
        pack_id: str,
        missing_ports: Sequence[str],
        message: str | None = None,
    ) -> None:
        self.node_id = node_id
        self.pack_id = pack_id
        self.missing_ports = list(missing_ports)
        detail = message or (
            f"Node {node_id!r} (pack {pack_id!r}) missing required input port(s): "
            f"{', '.join(self.missing_ports)}"
        )
        super().__init__(detail)


class UnknownPackError(ComposerError):
    """Raised when a pack_id cannot be resolved in the registry or catalog."""


class UnsafeConditionError(ComposerError):
    """Raised when a ``when`` expression contains disallowed syntax or errors."""


class CompositionCycleError(ComposerError):
    """Raised when a composition graph contains a dependency cycle."""


class NodeTimeoutError(ComposerError):
    """Raised when a composition node exceeds its configured ``timeout_s``."""


# ---------------------------------------------------------------------------
# Receipt Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class NodeRunReceipt:
    """Execution or dry-run receipt for a single node in a composition."""

    node_id: str
    pack_id: str
    status: str
    latency_ms: float
    inputs_bound: dict[str, Any]
    outputs: dict[str, Any]
    error: str | None = None
    skipped_reason: str | None = None
    source: str = "catalog"
    attempts: int = 1
    error_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "pack_id": self.pack_id,
            "status": self.status,
            "latency_ms": round(self.latency_ms, 3),
            "inputs_bound": dict(self.inputs_bound),
            "outputs": dict(self.outputs),
            "error": self.error,
            "skipped_reason": self.skipped_reason,
            "source": self.source,
            "attempts": self.attempts,
            "error_type": self.error_type,
        }


@dataclass
class CompositionReceipt:
    """Aggregated receipt for a full SmartScript composition execution."""

    ok: bool
    plan_id: str
    strategy: str
    total_latency_ms: float
    node_receipts: list[NodeRunReceipt] = field(default_factory=list)
    edges_executed: list[dict[str, Any]] = field(default_factory=list)
    port_bindings: dict[str, dict[str, Any]] = field(default_factory=dict)
    final_outputs: dict[str, Any] = field(default_factory=dict)
    skipped_nodes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    dry_run: bool = False
    schema_version: str = PLAN_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "plan_id": self.plan_id,
            "strategy": self.strategy,
            "total_latency_ms": round(self.total_latency_ms, 3),
            "node_receipts": [r.to_dict() for r in self.node_receipts],
            "edges_executed": [dict(e) for e in self.edges_executed],
            "port_bindings": {k: dict(v) for k, v in self.port_bindings.items()},
            "final_outputs": dict(self.final_outputs),
            "skipped_nodes": list(self.skipped_nodes),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "dry_run": self.dry_run,
            "schema_version": self.schema_version,
        }


# ---------------------------------------------------------------------------
# Safe AST Conditional Evaluator
# ---------------------------------------------------------------------------


_ALLOWED_NODE_TYPES: tuple[type[ast.AST], ...] = (
    ast.Expression,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.UAdd,
    ast.USub,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
    ast.Constant,
    ast.Name,
    ast.Attribute,
    ast.Subscript,
    ast.Slice,
    ast.List,
    ast.Tuple,
    ast.Set,
    ast.Dict,
    ast.Load,
)


def _is_safe_slice_bound(node: ast.AST | None) -> bool:
    if node is None:
        return True
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, str, bool, type(None)))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        return isinstance(node.operand, ast.Constant) and isinstance(node.operand.value, int)
    return False


def _validate_ast(tree: ast.AST) -> None:
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_NODE_TYPES):
            raise UnsafeConditionError(
                f"Disallowed syntax in condition expression: {type(node).__name__}"
            )
        if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
            raise UnsafeConditionError(
                f"Access to private or dunder attribute {node.attr!r} is forbidden"
            )
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise UnsafeConditionError(
                f"Access to dunder name {node.id!r} is forbidden"
            )
        if isinstance(node, ast.Subscript):
            slc = node.slice
            if isinstance(slc, ast.Slice):
                if not (
                    _is_safe_slice_bound(slc.lower)
                    and _is_safe_slice_bound(slc.upper)
                    and _is_safe_slice_bound(slc.step)
                ):
                    raise UnsafeConditionError(
                        "Only constant int/str/None slice bounds are allowed"
                    )
            elif not _is_safe_slice_bound(slc):
                raise UnsafeConditionError(
                    f"Disallowed subscript index type: {type(slc).__name__}"
                )


def _eval_node(node: ast.AST, context: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, context)

    if isinstance(node, ast.Constant):
        return node.value

    if isinstance(node, ast.Name):
        return context.get(node.id)

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for value in node.values:
                result = _eval_node(value, context)
                if not result:
                    return result
            return result
        if isinstance(node.op, ast.Or):
            result = False
            for value in node.values:
                result = _eval_node(value, context)
                if result:
                    return result
            return result
        raise UnsafeConditionError(f"Unsupported boolean operator: {type(node.op).__name__}")

    if isinstance(node, ast.UnaryOp):
        operand = _eval_node(node.operand, context)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        if isinstance(node.op, ast.USub):
            return -operand
        raise UnsafeConditionError(f"Unsupported unary operator: {type(node.op).__name__}")

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, context)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_node(comparator, context)
            if isinstance(op, ast.Eq):
                matched = left == right
            elif isinstance(op, ast.NotEq):
                matched = left != right
            elif isinstance(op, ast.Lt):
                matched = left < right
            elif isinstance(op, ast.LtE):
                matched = left <= right
            elif isinstance(op, ast.Gt):
                matched = left > right
            elif isinstance(op, ast.GtE):
                matched = left >= right
            elif isinstance(op, ast.In):
                matched = left in right
            elif isinstance(op, ast.NotIn):
                matched = left not in right
            elif isinstance(op, ast.Is):
                matched = left is right
            elif isinstance(op, ast.IsNot):
                matched = left is not right
            else:
                raise UnsafeConditionError(f"Unsupported comparison operator: {type(op).__name__}")
            if not matched:
                return False
            left = right
        return True

    if isinstance(node, ast.Attribute):
        if node.attr.startswith("_"):
            raise UnsafeConditionError(
                f"Access to private or dunder attribute {node.attr!r} is forbidden"
            )
        target = _eval_node(node.value, context)
        if isinstance(target, Mapping):
            return target.get(node.attr)
        return getattr(target, node.attr, None)

    if isinstance(node, ast.Subscript):
        target = _eval_node(node.value, context)
        if target is None:
            return None
        slc = node.slice
        if isinstance(slc, ast.Slice):
            lower = _eval_node(slc.lower, context) if slc.lower is not None else None
            upper = _eval_node(slc.upper, context) if slc.upper is not None else None
            step = _eval_node(slc.step, context) if slc.step is not None else None
            return target[slice(lower, upper, step)]
        key = _eval_node(slc, context)
        if isinstance(target, Mapping):
            return target.get(key)
        return target[key]

    if isinstance(node, ast.List):
        return [_eval_node(elt, context) for elt in node.elts]

    if isinstance(node, ast.Tuple):
        return tuple(_eval_node(elt, context) for elt in node.elts)

    if isinstance(node, ast.Set):
        return {_eval_node(elt, context) for elt in node.elts}

    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                raise UnsafeConditionError("Dict unpacking is not allowed in condition expressions")
            out[_eval_node(k, context)] = _eval_node(v, context)
        return out

    raise UnsafeConditionError(f"Unsupported AST node: {type(node).__name__}")


def evaluate_when(expr: str, context: Mapping[str, Any]) -> bool:
    """Safely evaluate a boolean ``when`` expression using an AST allowlist.

    Never uses ``eval()`` or ``exec()``. Raises :class:`UnsafeConditionError`
    for syntax errors or any disallowed construct.
    """
    if not isinstance(expr, str) or not expr.strip():
        raise UnsafeConditionError("Condition expression must be a non-empty string")
    try:
        tree = ast.parse(expr.strip(), mode="eval")
    except SyntaxError as exc:
        raise UnsafeConditionError(f"Invalid condition syntax: {exc.msg}") from exc
    _validate_ast(tree)
    try:
        return bool(_eval_node(tree, context))
    except UnsafeConditionError:
        raise
    except Exception as exc:
        raise UnsafeConditionError(f"Condition evaluation error: {exc}") from exc


# ---------------------------------------------------------------------------
# Port Normalization & Validation
# ---------------------------------------------------------------------------


def _coerce_port_specs(raw: Any, *, default_required: bool = True) -> tuple[PortSpec, ...]:
    if not raw:
        return ()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    specs: list[PortSpec] = []
    for item in items:
        if isinstance(item, PortSpec):
            specs.append(item)
        elif isinstance(item, Mapping):
            specs.append(PortSpec.from_dict(item))
        elif isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if ":" in text:
                pname, ptype = text.split(":", 1)
                specs.append(
                    PortSpec(port=pname.strip(), schema_type=ptype.strip() or "Any", required=default_required)
                )
            else:
                specs.append(PortSpec(port=text, schema_type=text, required=default_required))
    return tuple(specs)


def _extract_node_ports(node: Any) -> tuple[tuple[PortSpec, ...], tuple[PortSpec, ...]]:
    if isinstance(node, PackPortNode):
        return node.consumes, node.produces
    if isinstance(node, Mapping):
        consumes = _coerce_port_specs(node.get("consumes"), default_required=True)
        produces = _coerce_port_specs(node.get("produces"), default_required=True)
        return consumes, produces
    consumes_attr = getattr(node, "consumes", ())
    produces_attr = getattr(node, "produces", ())
    return (
        _coerce_port_specs(consumes_attr, default_required=True),
        _coerce_port_specs(produces_attr, default_required=True),
    )


def _edge_field(edge: Any, name: str, default: Any = "") -> Any:
    if isinstance(edge, Mapping):
        return edge.get(name, default)
    return getattr(edge, name, default)


def validate_port_bindings(
    edges: Sequence[Any],
    node_map: Mapping[str, Any],
    available_inputs: Mapping[str, Any] | Sequence[str] | None = None,
) -> None:
    """Validate that every directed port edge has compatible producer/consumer types.

    Raises :class:`PortTypeMismatchError` fail-closed on any incompatibility.
    """
    input_names: set[str] = set()
    if isinstance(available_inputs, Mapping):
        input_names = set(available_inputs.keys())
    elif isinstance(available_inputs, Sequence) and not isinstance(available_inputs, (str, bytes)):
        input_names = {str(x) for x in available_inputs}

    for edge in edges:
        from_node = str(_edge_field(edge, "from_node", ""))
        from_port = str(_edge_field(edge, "from_port", ""))
        to_node = str(_edge_field(edge, "to_node", ""))
        to_port = str(_edge_field(edge, "to_port", ""))
        edge_type = str(_edge_field(edge, "schema_type", "") or "").strip()

        if to_node and node_map and to_node not in node_map:
            raise ComposerError(
                f"Edge references unknown consumer node {to_node!r} (from={from_node!r})"
            )

        consumer_entry = node_map.get(to_node)
        consumer_type = edge_type or "Any"
        if consumer_entry is not None:
            consumes, _ = _extract_node_ports(consumer_entry)
            match = next((p for p in consumes if p.port == to_port), None)
            if match is not None:
                consumer_type = match.schema_type

        if from_node == "__input__":
            if edge_type and not is_port_compatible(edge_type, consumer_type):
                raise PortTypeMismatchError(
                    producer_id=from_node,
                    producer_port=from_port,
                    producer_type=edge_type,
                    consumer_id=to_node,
                    consumer_port=to_port,
                    consumer_type=consumer_type,
                )
            _ = input_names  # acknowledged for callers passing available input names
            continue

        if from_node and node_map and from_node not in node_map:
            raise ComposerError(
                f"Edge references unknown producer node {from_node!r} (to={to_node!r})"
            )

        producer_entry = node_map.get(from_node)
        producer_type = edge_type or "Any"
        if producer_entry is not None:
            _, produces = _extract_node_ports(producer_entry)
            match = next((p for p in produces if p.port == from_port), None)
            if match is not None:
                producer_type = match.schema_type

        if not is_port_compatible(producer_type, consumer_type):
            raise PortTypeMismatchError(
                producer_id=from_node,
                producer_port=from_port,
                producer_type=producer_type,
                consumer_id=to_node,
                consumer_port=to_port,
                consumer_type=consumer_type,
            )


# ---------------------------------------------------------------------------
# Pack Resolution & Invocation
# ---------------------------------------------------------------------------


@dataclass
class _ResolvedPack:
    pack_id: str
    source: str  # "registry" | "catalog"
    consumes: tuple[PortSpec, ...]
    produces: tuple[PortSpec, ...]
    handler: Callable[..., Any] | None = None


def _resolve_pack(
    pack_id: str,
    pack_registry: Mapping[str, Any] | None,
    catalog_by_id: Mapping[str, PackPortNode],
    explicit_consumes: Sequence[Any] | None = None,
    explicit_produces: Sequence[Any] | None = None,
) -> _ResolvedPack:
    # 1. Check explicit pack_registry first.
    if pack_registry and pack_id in pack_registry:
        entry = pack_registry[pack_id]
        if callable(entry):
            cat_node = catalog_by_id.get(pack_id)
            consumes = _coerce_port_specs(explicit_consumes) if explicit_consumes else (
                cat_node.consumes if cat_node else ()
            )
            produces = _coerce_port_specs(explicit_produces) if explicit_produces else (
                cat_node.produces if cat_node else ()
            )
            return _ResolvedPack(
                pack_id=pack_id,
                source="registry",
                consumes=consumes,
                produces=produces,
                handler=entry,
            )
        if isinstance(entry, Mapping):
            fn = entry.get("handler") or entry.get("callable")
            if not callable(fn):
                raise UnknownPackError(
                    f"Registry entry for pack {pack_id!r} has no callable 'handler' or 'callable'"
                )
            cat_node = catalog_by_id.get(pack_id)
            raw_consumes = entry.get("consumes") if "consumes" in entry else explicit_consumes
            raw_produces = entry.get("produces") if "produces" in entry else explicit_produces
            consumes = (
                _coerce_port_specs(raw_consumes)
                if raw_consumes is not None
                else (cat_node.consumes if cat_node else ())
            )
            produces = (
                _coerce_port_specs(raw_produces)
                if raw_produces is not None
                else (cat_node.produces if cat_node else ())
            )
            return _ResolvedPack(
                pack_id=pack_id,
                source="registry",
                consumes=consumes,
                produces=produces,
                handler=fn,
            )
        raise UnknownPackError(
            f"Unsupported registry entry type for pack {pack_id!r}: {type(entry).__name__}"
        )

    # 2. Fall back to real SmartScript library catalog.
    if pack_id in catalog_by_id:
        cat_node = catalog_by_id[pack_id]
        consumes = _coerce_port_specs(explicit_consumes) if explicit_consumes else cat_node.consumes
        produces = _coerce_port_specs(explicit_produces) if explicit_produces else cat_node.produces
        return _ResolvedPack(
            pack_id=pack_id,
            source="catalog",
            consumes=consumes,
            produces=produces,
            handler=None,
        )

    raise UnknownPackError(
        f"Unknown SmartScript pack {pack_id!r}: not found in pack_registry or port catalog"
    )


def _invoke_registry_callable(
    fn: Callable[..., Any],
    inputs: dict[str, Any],
    repo_root: str,
    dry_run: bool,
) -> Any:
    sig = inspect.signature(fn)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    if "inputs" in params or has_var_kw:
        kwargs["inputs"] = inputs
    if "repo_root" in params or has_var_kw:
        kwargs["repo_root"] = repo_root
    if "dry_run" in params or has_var_kw:
        kwargs["dry_run"] = dry_run
    if kwargs:
        return fn(**kwargs)
    if len(params) == 1:
        return fn(inputs)
    return fn()


def _normalize_outputs(raw_result: Any, produces: tuple[PortSpec, ...]) -> dict[str, Any]:
    if isinstance(raw_result, Mapping):
        if "outputs" in raw_result and isinstance(raw_result["outputs"], Mapping):
            return dict(raw_result["outputs"])
        return dict(raw_result)
    if len(produces) == 1:
        return {produces[0].port: raw_result}
    return {"result": raw_result}


def _bind_node_inputs(
    *,
    node_id: str,
    resolved: _ResolvedPack,
    explicit_inputs: Mapping[str, Any],
    input_map: Mapping[str, Any],
    initial_inputs: Mapping[str, Any],
    upstream_outputs: Mapping[str, dict[str, Any]],
    upstream_types: Mapping[str, dict[str, str]],
    incoming_edges: Sequence[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Bind inputs for a node using exact name match, edges, and compatible schema types."""
    bound: dict[str, Any] = {}
    executed_edges: list[dict[str, Any]] = []

    # 1. Start with explicit node inputs (literal values).
    for k, v in explicit_inputs.items():
        bound[k] = v

    # 2. Apply explicit incoming edges.
    for edge in incoming_edges:
        from_node = str(edge.get("from_node") or "")
        from_port = str(edge.get("from_port") or "")
        to_port = str(edge.get("to_port") or from_port)
        edge_type = str(edge.get("schema_type") or "")

        if from_node == "__input__":
            if from_port in initial_inputs and to_port not in bound:
                bound[to_port] = initial_inputs[from_port]
                executed_edges.append(
                    {
                        "from_node": from_node,
                        "from_port": from_port,
                        "to_node": node_id,
                        "to_port": to_port,
                        "schema_type": edge_type or "Any",
                    }
                )
        elif from_node in upstream_outputs:
            prod_out = upstream_outputs[from_node]
            if from_port in prod_out:
                prod_type = upstream_types.get(from_node, {}).get(from_port, edge_type or "Any")
                cons_spec = next((p for p in resolved.consumes if p.port == to_port), None)
                if cons_spec is not None and not is_port_compatible(prod_type, cons_spec.schema_type):
                    raise PortTypeMismatchError(
                        producer_id=from_node,
                        producer_port=from_port,
                        producer_type=prod_type,
                        consumer_id=node_id,
                        consumer_port=to_port,
                        consumer_type=cons_spec.schema_type,
                    )
                bound[to_port] = prod_out[from_port]
                executed_edges.append(
                    {
                        "from_node": from_node,
                        "from_port": from_port,
                        "to_node": node_id,
                        "to_port": to_port,
                        "schema_type": prod_type,
                    }
                )

    # 3. Apply explicit input_map (consumer_port -> source_key in upstream or initial_inputs).
    flat_upstream: dict[str, tuple[str, str, Any]] = {}
    for uid, uout in upstream_outputs.items():
        for pname, pval in uout.items():
            flat_upstream[pname] = (uid, upstream_types.get(uid, {}).get(pname, "Any"), pval)

    for target_port, source_ref in input_map.items():
        if isinstance(source_ref, str) and "." in source_ref:
            ref_node, ref_port = source_ref.split(".", 1)
            if ref_node in upstream_outputs and ref_port in upstream_outputs[ref_node]:
                bound[target_port] = upstream_outputs[ref_node][ref_port]
                continue
        if isinstance(source_ref, str) and source_ref in flat_upstream:
            _, _, pval = flat_upstream[source_ref]
            bound[target_port] = pval
        elif isinstance(source_ref, str) and source_ref in initial_inputs:
            bound[target_port] = initial_inputs[source_ref]
        else:
            bound[target_port] = source_ref

    # 4. Auto-bind declared consumed ports: exact name match first, then compatible schema_type.
    for cspec in resolved.consumes:
        if cspec.port in bound:
            continue
        if cspec.port in flat_upstream:
            uid, ptype, pval = flat_upstream[cspec.port]
            if not is_port_compatible(ptype, cspec.schema_type):
                raise PortTypeMismatchError(
                    producer_id=uid,
                    producer_port=cspec.port,
                    producer_type=ptype,
                    consumer_id=node_id,
                    consumer_port=cspec.port,
                    consumer_type=cspec.schema_type,
                )
            bound[cspec.port] = pval
            executed_edges.append(
                {
                    "from_node": uid,
                    "from_port": cspec.port,
                    "to_node": node_id,
                    "to_port": cspec.port,
                    "schema_type": ptype,
                }
            )
            continue
        if cspec.port in initial_inputs:
            bound[cspec.port] = initial_inputs[cspec.port]
            executed_edges.append(
                {
                    "from_node": "__input__",
                    "from_port": cspec.port,
                    "to_node": node_id,
                    "to_port": cspec.port,
                    "schema_type": cspec.schema_type,
                }
            )
            continue
        # Fallback: compatible schema_type from upstream outputs.
        matched_type_port = False
        for uid, uout in upstream_outputs.items():
            utypes = upstream_types.get(uid, {})
            for pname, pval in uout.items():
                ptype = utypes.get(pname, "")
                if ptype and is_port_compatible(ptype, cspec.schema_type):
                    bound[cspec.port] = pval
                    executed_edges.append(
                        {
                            "from_node": uid,
                            "from_port": pname,
                            "to_node": node_id,
                            "to_port": cspec.port,
                            "schema_type": ptype,
                        }
                    )
                    matched_type_port = True
                    break
            if matched_type_port:
                break

    # 5. If node has no declared consumes, pass through explicit initial_inputs not already set.
    if not resolved.consumes:
        for k, v in initial_inputs.items():
            bound.setdefault(k, v)

    # 6. Fail-closed check for missing required ports.
    missing = [
        cspec.port for cspec in resolved.consumes if cspec.required and cspec.port not in bound
    ]
    if missing:
        raise MissingRequiredPortError(node_id=node_id, pack_id=resolved.pack_id, missing_ports=missing)

    return bound, executed_edges


def _dynamic_worker_count(item_count: int) -> int:
    return max(1, min(item_count, (os.cpu_count() or 2) * 2))


def _normalize_step_spec(item: Any, default_id: str) -> dict[str, Any]:
    if isinstance(item, str):
        return {"id": default_id, "pack_id": item.strip(), "inputs": {}, "input_map": {}}
    if isinstance(item, Mapping):
        pack_id = str(item.get("pack_id") or item.get("uses") or "").strip()
        if not pack_id:
            raise ComposerError(f"Step {default_id!r} missing 'pack_id' or 'uses'")
        raw_node_id = item.get("id") if "id" in item else item.get("node_id")
        if raw_node_id is not None:
            if not isinstance(raw_node_id, str) or not raw_node_id.strip():
                raise ComposerError(
                    f"Step {default_id!r} has invalid/empty node id: {raw_node_id!r}"
                )
            node_id = raw_node_id.strip()
        else:
            node_id = str(default_id).strip()
        if not node_id:
            raise ComposerError(f"Step {default_id!r} resolved to an empty node id")
        raw_deps = item.get("depends_on")
        if raw_deps is not None:
            if isinstance(raw_deps, (str, bytes)) or not isinstance(raw_deps, Sequence):
                raise ComposerError(
                    f"Step {node_id!r} field 'depends_on' must be a sequence of node ids"
                )
            depends_on = [str(d).strip() for d in raw_deps]
        else:
            depends_on = []
        return {
            "id": node_id,
            "pack_id": pack_id,
            "inputs": dict(item.get("inputs") or item.get("input_bindings") or {}),
            "input_map": dict(item.get("input_map") or {}),
            "when": item.get("when"),
            "consumes": item.get("consumes"),
            "produces": item.get("produces"),
            "depends_on": depends_on,
            "timeout_s": item.get("timeout_s"),
            "max_retries": item.get("max_retries"),
            "retry_backoff_s": item.get("retry_backoff_s"),
        }
    raise ComposerError(f"Unsupported step specification: {type(item).__name__}")


def _ensure_unique_node_ids(steps: Sequence[Mapping[str, Any]]) -> list[str]:
    node_ids: list[str] = []
    seen: set[str] = set()
    for step in steps:
        nid = str(step.get("id") or "").strip()
        if not nid:
            raise ComposerError("Composition step must have a non-empty node id")
        if nid in seen:
            raise ComposerError(f"Duplicate node id {nid!r} in composition graph")
        seen.add(nid)
        node_ids.append(nid)
    return node_ids


def _build_layers_from_edges(node_ids: list[str], edges: Sequence[dict[str, Any]]) -> list[list[str]]:
    seen_ids: set[str] = set()
    for nid in node_ids:
        if not nid:
            raise ComposerError("Composition node id must be non-empty")
        if nid in seen_ids:
            raise ComposerError(f"Duplicate node id {nid!r} in composition graph")
        seen_ids.add(nid)
    deps: dict[str, set[str]] = {nid: set() for nid in node_ids}
    node_set = set(node_ids)
    for edge in edges:
        if not isinstance(edge, Mapping):
            raise ComposerError(f"Edge specification must be a mapping, got {type(edge).__name__}")
        src = str(edge.get("from_node") or "").strip()
        dst = str(edge.get("to_node") or "").strip()
        if src == dst and src:
            raise CompositionCycleError(
                f"Composition graph contains a self-loop cycle on node {src!r}"
            )
        if src and src != "__input__" and src not in node_set:
            raise ComposerError(
                f"Edge references unknown source/dependency node {src!r} (target={dst!r})"
            )
        if dst and dst not in node_set:
            raise ComposerError(
                f"Edge references unknown target node {dst!r} (source={src!r})"
            )
        if src in node_set and dst in node_set:
            deps[dst].add(src)
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter(deps)
    try:
        sorter.prepare()
    except graphlib.CycleError as exc:
        raise CompositionCycleError(f"Composition graph contains a cycle: {exc}") from exc
    layers: list[list[str]] = []
    while sorter.is_active():
        ready = list(sorter.get_ready())
        if not ready:
            break
        layers.append(ready)
        sorter.done(*ready)
    return layers


def _invoke_with_timeout(
    fn: Callable[[], Any],
    *,
    node_id: str,
    timeout_s: float | None,
) -> Any:
    if timeout_s is None:
        return fn()
    if timeout_s <= 0:
        raise ComposerError(f"Node {node_id!r} timeout_s must be positive, got {timeout_s!r}")
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(fn)
    try:
        return future.result(timeout=timeout_s)
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise NodeTimeoutError(
            f"Node {node_id!r} timed out after {timeout_s:.3f}s"
        ) from exc
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _execute_single_node(
    *,
    step: dict[str, Any],
    resolved: _ResolvedPack,
    initial_inputs: Mapping[str, Any],
    upstream_outputs: Mapping[str, dict[str, Any]],
    upstream_types: Mapping[str, dict[str, str]],
    incoming_edges: Sequence[dict[str, Any]],
    dry_run: bool,
    repo_root: str,
    timeout_s: float | None = None,
    max_retries: int = 0,
    retry_backoff_s: float = 0.0,
    continue_on_error: bool = False,
) -> tuple[NodeRunReceipt, list[dict[str, Any]], dict[str, str]]:
    node_id = step["id"]
    t0 = time.perf_counter()

    # Check optional AST-safe `when` condition.
    when_expr = step.get("when")
    if when_expr is not None:
        cond_context: dict[str, Any] = dict(initial_inputs)
        for uid, uout in upstream_outputs.items():
            cond_context[uid] = uout
            for pk, pv in uout.items():
                cond_context.setdefault(pk, pv)
        if not evaluate_when(str(when_expr), cond_context):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return (
                NodeRunReceipt(
                    node_id=node_id,
                    pack_id=resolved.pack_id,
                    status="skipped",
                    latency_ms=elapsed_ms,
                    inputs_bound={},
                    outputs={},
                    skipped_reason=f"when condition evaluated false: {when_expr}",
                    source=resolved.source,
                ),
                [],
                {},
            )

    bound, executed_edges = _bind_node_inputs(
        node_id=node_id,
        resolved=resolved,
        explicit_inputs=step.get("inputs") or {},
        input_map=step.get("input_map") or {},
        initial_inputs=initial_inputs,
        upstream_outputs=upstream_outputs,
        upstream_types=upstream_types,
        incoming_edges=incoming_edges,
    )

    out_types = {ps.port: ps.schema_type for ps in resolved.produces}

    if dry_run:
        dry_outputs: dict[str, Any] = {}
        if resolved.source == "catalog":
            from fractalpus.smartscripts.library import run_library_pack

            cat_receipt = run_library_pack(
                resolved.pack_id,
                repo_root=repo_root,
                inputs=bound,
                dry_run=True,
            )
            dry_outputs = dict(cat_receipt.get("result") or {})
        else:
            for ps in resolved.produces:
                dry_outputs[ps.port] = f"<dry-run:{ps.schema_type}>"
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return (
            NodeRunReceipt(
                node_id=node_id,
                pack_id=resolved.pack_id,
                status="dry_run",
                latency_ms=elapsed_ms,
                inputs_bound=bound,
                outputs=dry_outputs,
                source=resolved.source,
            ),
            executed_edges,
            out_types,
        )

    eff_timeout_s = step.get("timeout_s") if step.get("timeout_s") is not None else timeout_s
    eff_max_retries = int(
        step.get("max_retries") if step.get("max_retries") is not None else max_retries
    )
    eff_backoff_s = float(
        step.get("retry_backoff_s") if step.get("retry_backoff_s") is not None else retry_backoff_s
    )
    if eff_max_retries < 0:
        raise ComposerError(f"Node {node_id!r} max_retries must be >= 0, got {eff_max_retries}")
    if eff_backoff_s < 0:
        raise ComposerError(f"Node {node_id!r} retry_backoff_s must be >= 0, got {eff_backoff_s}")

    def _run_once() -> dict[str, Any]:
        if resolved.source == "registry":
            assert resolved.handler is not None
            raw_result = _invoke_registry_callable(
                resolved.handler,
                inputs=bound,
                repo_root=repo_root,
                dry_run=False,
            )
            return _normalize_outputs(raw_result, resolved.produces)
        from fractalpus.smartscripts.library import run_library_pack

        cat_receipt = run_library_pack(
            resolved.pack_id,
            repo_root=repo_root,
            inputs=bound,
            dry_run=False,
        )
        raw_payload = cat_receipt.get("result")
        return _normalize_outputs(raw_payload, resolved.produces)

    total_attempts = eff_max_retries + 1
    outputs: dict[str, Any] = {}
    last_exc: Exception | None = None
    attempts_done = 0
    for attempt in range(1, total_attempts + 1):
        attempts_done = attempt
        try:
            outputs = _invoke_with_timeout(
                _run_once,
                node_id=node_id,
                timeout_s=eff_timeout_s,
            )
            last_exc = None
            break
        except Exception as exc:  # noqa: BLE001 - captured for structured retry/receipt
            last_exc = exc
            if attempt < total_attempts and eff_backoff_s > 0:
                time.sleep(eff_backoff_s * (2 ** (attempt - 1)))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if last_exc is not None:
        if not continue_on_error:
            raise last_exc
        status = "timeout" if isinstance(last_exc, NodeTimeoutError) else "error"
        return (
            NodeRunReceipt(
                node_id=node_id,
                pack_id=resolved.pack_id,
                status=status,
                latency_ms=elapsed_ms,
                inputs_bound=bound,
                outputs={},
                error=str(last_exc),
                source=resolved.source,
                attempts=attempts_done,
                error_type=type(last_exc).__name__,
            ),
            executed_edges,
            {},
        )

    return (
        NodeRunReceipt(
            node_id=node_id,
            pack_id=resolved.pack_id,
            status="ok",
            latency_ms=elapsed_ms,
            inputs_bound=bound,
            outputs=outputs,
            source=resolved.source,
            attempts=attempts_done,
        ),
        executed_edges,
        out_types,
    )


# ---------------------------------------------------------------------------
# Spec Normalization
# ---------------------------------------------------------------------------


def _compile_spec(
    spec: CompositionPlan | Mapping[str, Any],
) -> tuple[str, str, list[dict[str, Any]], list[dict[str, Any]], list[list[str]]]:
    """Normalize any supported composition spec into ``(plan_id, strategy, steps, edges, layers)``."""
    if isinstance(spec, CompositionPlan):
        data = spec.to_dict()
        return _compile_spec(data)

    if not isinstance(spec, Mapping):
        raise ComposerError(f"Unsupported composition spec type: {type(spec).__name__}")

    # Form 1: single pack `uses: <pack_id>`
    if "uses" in spec and "pipe" not in spec and "fanout" not in spec:
        step = _normalize_step_spec(spec, default_id=str(spec.get("id") or "step_0"))
        plan_id = str(spec.get("plan_id") or f"uses-{step['pack_id']}")
        return plan_id, "single", [step], [], [[step["id"]]]

    # Form 2: sequential `pipe: [<step>, ...]`
    if "pipe" in spec:
        raw_pipe = spec.get("pipe")
        if not isinstance(raw_pipe, Sequence) or isinstance(raw_pipe, (str, bytes)) or not raw_pipe:
            raise ComposerError("'pipe' must be a non-empty list of steps or pack_ids")
        steps = [_normalize_step_spec(item, f"step_{idx}") for idx, item in enumerate(raw_pipe)]
        _ensure_unique_node_ids(steps)
        edges: list[dict[str, Any]] = []
        layers = [[s["id"]] for s in steps]
        plan_id = str(spec.get("plan_id") or spec.get("id") or "pipe")
        return plan_id, "pipe", steps, edges, layers

    # Form 3: concurrent `fanout: {"parallel": [...], "join": <step>}`
    if "fanout" in spec:
        raw_fanout = spec.get("fanout")
        if not isinstance(raw_fanout, Mapping):
            raise ComposerError("'fanout' must be a mapping with 'parallel' and optional 'join'")
        raw_parallel = raw_fanout.get("parallel")
        if not isinstance(raw_parallel, Sequence) or isinstance(raw_parallel, (str, bytes)) or not raw_parallel:
            raise ComposerError("'fanout.parallel' must be a non-empty list of steps or pack_ids")
        parallel_steps = [
            _normalize_step_spec(item, f"branch_{idx}") for idx, item in enumerate(raw_parallel)
        ]
        steps = list(parallel_steps)
        layers = [[s["id"] for s in parallel_steps]]
        if raw_fanout.get("join") is not None:
            join_step = _normalize_step_spec(raw_fanout["join"], "join")
            steps.append(join_step)
            layers.append([join_step["id"]])
        _ensure_unique_node_ids(steps)
        plan_id = str(spec.get("plan_id") or spec.get("id") or "fanout")
        return plan_id, "fanout_join", steps, [], layers

    # Form 4: CompositionPlan dict / smartscript.v2 manifest (`nodes` or `steps`)
    raw_nodes = spec.get("nodes") if "nodes" in spec else spec.get("steps")
    if isinstance(raw_nodes, Sequence) and not isinstance(raw_nodes, (str, bytes)):
        steps = [_normalize_step_spec(item, f"node_{idx}") for idx, item in enumerate(raw_nodes)]
        node_ids = _ensure_unique_node_ids(steps)
        raw_edges = spec.get("edges")
        if raw_edges is None:
            raw_edges = []
        elif isinstance(raw_edges, (str, bytes)) or not isinstance(raw_edges, Sequence):
            raise ComposerError("'edges' must be a sequence of edge mappings")
        edges = []
        for e in raw_edges:
            if isinstance(e, Mapping):
                edges.append(dict(e))
            elif hasattr(e, "to_dict") and callable(e.to_dict):
                edges.append(e.to_dict())
            else:
                raise ComposerError(f"Unsupported edge specification type: {type(e).__name__}")
        # Convert any depends_on references into ordering edges if no explicit edges cover them.
        if not edges:
            for s in steps:
                for dep_id in s.get("depends_on") or []:
                    edges.append(
                        {
                            "from_node": str(dep_id),
                            "from_port": "",
                            "to_node": s["id"],
                            "to_port": "",
                            "schema_type": "Any",
                        }
                    )
        # Always validate acyclicity, self-loops, duplicate ids, and unknown deps.
        computed_layers = _build_layers_from_edges(node_ids, edges)
        raw_layers = spec.get("layers")
        if isinstance(raw_layers, list) and raw_layers:
            layers = [[str(nid) for nid in layer] for layer in raw_layers]
        else:
            layers = computed_layers
        plan_id = str(spec.get("plan_id") or spec.get("id") or "plan")
        strategy = str(spec.get("strategy") or "dag")
        return plan_id, strategy, steps, edges, layers

    raise ComposerError(
        "Composition spec must contain one of: 'uses', 'pipe', 'fanout', 'nodes', or 'steps'"
    )


# ---------------------------------------------------------------------------
# Public Entrypoint
# ---------------------------------------------------------------------------


def execute_composition(
    spec: CompositionPlan | Mapping[str, Any],
    *,
    initial_inputs: Mapping[str, Any] | None = None,
    catalog: Sequence[PackPortNode] | None = None,
    pack_registry: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    repo_root: str | Path = ".",
    timeout_s: float | None = None,
    max_retries: int = 0,
    retry_backoff_s: float = 0.0,
    continue_on_error: bool = False,
) -> CompositionReceipt:
    """Execute or dry-run a declarative SmartScript composition.

    Supports:
    - ``uses: <pack_id>`` (single pack invocation)
    - ``pipe: [<step_or_pack_id>, ...]`` (sequential typed handoff)
    - ``fanout: {"parallel": [...], "join": <step_or_pack_id>}`` (concurrent execution + join)
    - :class:`CompositionPlan` / ``smartscript.v2`` dict with ``nodes``/``steps``, ``edges``, ``layers``

    Resolves each ``pack_id`` from ``pack_registry`` first, then falls back to
    :func:`fractalpus.smartscripts.library.run_library_pack`. Raises
    :class:`UnknownPackError` if neither exists.
    """
    t_start = time.perf_counter()
    resolved_repo = str(Path(repo_root).resolve())
    if initial_inputs is not None and not isinstance(initial_inputs, Mapping):
        raise ComposerError(
            f"initial_inputs must be a mapping or None, got {type(initial_inputs).__name__}"
        )
    init_inputs = dict(initial_inputs or {})

    plan_id, strategy, steps, edges, layers = _compile_spec(spec)
    step_by_id = {s["id"]: s for s in steps}

    warnings: list[str] = []

    # Load port catalog lazily only if needed.
    if catalog is None:
        try:
            catalog_list = list(load_port_catalog())
        except (OSError, RuntimeError, ValueError) as exc:
            catalog_list = []
            warnings.append(
                f"load_port_catalog failed ({type(exc).__name__}): {exc}"
            )
    else:
        catalog_list = list(catalog)
    catalog_by_id = {node.pack_id: node for node in catalog_list}

    # Validate explicit layers fail-closed against declared step ids.
    for layer in layers:
        for nid in layer:
            if nid not in step_by_id:
                raise ComposerError(
                    f"Layer references unknown node id {nid!r} not present in composition steps"
                )

    # Resolve all packs upfront (fail-closed UnknownPackError).
    resolved_by_id: dict[str, _ResolvedPack] = {}
    for step in steps:
        resolved_by_id[step["id"]] = _resolve_pack(
            step["pack_id"],
            pack_registry,
            catalog_by_id,
            explicit_consumes=step.get("consumes"),
            explicit_produces=step.get("produces"),
        )

    # Validate explicit edges fail-closed before executing any node.
    if edges:
        node_port_map = {
            nid: {"consumes": rp.consumes, "produces": rp.produces}
            for nid, rp in resolved_by_id.items()
        }
        validate_port_bindings(edges, node_port_map, init_inputs)

    incoming_by_node: dict[str, list[dict[str, Any]]] = {s["id"]: [] for s in steps}
    for edge in edges:
        dst = str(edge.get("to_node") or "")
        if dst in incoming_by_node:
            incoming_by_node[dst].append(edge)

    node_receipts: list[NodeRunReceipt] = []
    edges_executed: list[dict[str, Any]] = []
    port_bindings: dict[str, dict[str, Any]] = {}
    upstream_outputs: dict[str, dict[str, Any]] = {}
    upstream_types: dict[str, dict[str, str]] = {}
    skipped_nodes: list[str] = []
    errors: list[str] = []

    for layer in layers:
        layer_steps = [step_by_id[nid] for nid in layer if nid in step_by_id]
        if not layer_steps:
            continue

        if len(layer_steps) == 1:
            step = layer_steps[0]
            receipt, layer_edges, out_types = _execute_single_node(
                step=step,
                resolved=resolved_by_id[step["id"]],
                initial_inputs=init_inputs,
                upstream_outputs=upstream_outputs,
                upstream_types=upstream_types,
                incoming_edges=incoming_by_node.get(step["id"], ()),
                dry_run=dry_run,
                repo_root=resolved_repo,
                timeout_s=timeout_s,
                max_retries=max_retries,
                retry_backoff_s=retry_backoff_s,
                continue_on_error=continue_on_error,
            )
            node_receipts.append(receipt)
            edges_executed.extend(layer_edges)
            port_bindings[receipt.node_id] = dict(receipt.inputs_bound)
            if receipt.status == "skipped":
                skipped_nodes.append(receipt.node_id)
            else:
                upstream_outputs[receipt.node_id] = dict(receipt.outputs)
                upstream_types[receipt.node_id] = out_types
            if receipt.error:
                errors.append(receipt.error)
        else:
            dynamic_count = _dynamic_worker_count(len(layer_steps))
            snapshot_outputs = dict(upstream_outputs)
            snapshot_types = dict(upstream_types)
            with concurrent.futures.ThreadPoolExecutor(max_workers=dynamic_count) as pool:
                future_map = {
                    pool.submit(
                        _execute_single_node,
                        step=step,
                        resolved=resolved_by_id[step["id"]],
                        initial_inputs=init_inputs,
                        upstream_outputs=snapshot_outputs,
                        upstream_types=snapshot_types,
                        incoming_edges=incoming_by_node.get(step["id"], ()),
                        dry_run=dry_run,
                        repo_root=resolved_repo,
                        timeout_s=timeout_s,
                        max_retries=max_retries,
                        retry_backoff_s=retry_backoff_s,
                        continue_on_error=continue_on_error,
                    ): step["id"]
                    for step in layer_steps
                }
                for future in concurrent.futures.as_completed(future_map):
                    receipt, layer_edges, out_types = future.result()
                    node_receipts.append(receipt)
                    edges_executed.extend(layer_edges)
                    port_bindings[receipt.node_id] = dict(receipt.inputs_bound)
                    if receipt.status == "skipped":
                        skipped_nodes.append(receipt.node_id)
                    else:
                        upstream_outputs[receipt.node_id] = dict(receipt.outputs)
                        upstream_types[receipt.node_id] = out_types
                    if receipt.error:
                        errors.append(receipt.error)

    # Aggregate final outputs from the last executed layer (or non-skipped terminal nodes).
    final_outputs: dict[str, Any] = {}
    last_layer_ids = set(layers[-1]) if layers else set()
    for receipt in node_receipts:
        if receipt.status != "skipped" and receipt.node_id in last_layer_ids:
            final_outputs.update(receipt.outputs)
    if not final_outputs:
        for receipt in node_receipts:
            if receipt.status != "skipped":
                final_outputs.update(receipt.outputs)

    total_latency_ms = (time.perf_counter() - t_start) * 1000.0
    return CompositionReceipt(
        ok=not errors,
        plan_id=plan_id,
        strategy=strategy,
        total_latency_ms=total_latency_ms,
        node_receipts=node_receipts,
        edges_executed=edges_executed,
        port_bindings=port_bindings,
        final_outputs=final_outputs,
        skipped_nodes=skipped_nodes,
        errors=errors,
        warnings=warnings,
        dry_run=dry_run,
        schema_version=PLAN_SCHEMA_VERSION,
    )


def execute_nl_composition(
    intent: str,
    *,
    name: str | None = None,
    initial_inputs: Mapping[str, Any] | None = None,
    catalog: Sequence[PackPortNode] | None = None,
    pack_registry: Mapping[str, Any] | None = None,
    depot_registry: Any = None,
    depot_store: Any = None,
    deopt_policy: Mapping[str, Any] | None = None,
    dry_run: bool = False,
    repo_root: str | Path = ".",
) -> CompositionReceipt:
    """Compose a ``smartscript.v2`` DAG from natural-language *intent* and execute it.

    Enforces S0 safety rails, strict schema validation, and deopt bailout
    policies via :func:`fractalpus.smartscripts.nl_composer_v2.compose_nl_to_dag`
    and :func:`fractalpus.smartscripts.nl_composer_v2.validate_composed_dag`
    before dispatching to :func:`execute_composition`.
    """
    composed = compose_nl_to_dag(
        intent,
        name=name,
        catalog=catalog,
        depot_registry=depot_registry,
        depot_store=depot_store,
        deopt_policy=deopt_policy,
        fail_closed=True,
        repo_root=repo_root,
    )
    validate_composed_dag(
        composed.dag,
        registry=depot_registry,
        store=depot_store,
        strict_deopt=True,
        raise_on_error=True,
    )
    return execute_composition(
        composed.dag,
        initial_inputs=initial_inputs,
        catalog=catalog,
        pack_registry=pack_registry,
        dry_run=dry_run,
        repo_root=repo_root,
    )
