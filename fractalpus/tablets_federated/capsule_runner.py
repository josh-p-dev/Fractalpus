"""Cold-workspace transplant runner and counterfactual verifier for Genius Capsules.

Executes signed ``GeniusCapsuleV1`` executable portals via the ``smartscript.v2``
``HybridDagExecutor``, hydrates embedded squad topologies, runs safe workspace
verifiers (zero ``eval``/``exec``, strict path-traversal containment) with
optional counterfactual mutant probes, and records ``DecisionContractV1`` /
``DecisionEffectV1`` telemetry through the octopus capability ledger.

Pure Python 3.10+ stdlib + internal ``fractalpus`` imports. ``python -I`` safe.
"""

# wiring-exempt: reason=OURO05 disjoint 9-file lane; __main__.py CLI consumer wired in follow-up integration PR expiry=2027-01-31
from __future__ import annotations

import ast
import copy
import hashlib
import json
import operator
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.smartscripts.dag import (
    DagNode,
    DagPlan,
    compile_dag,
    lift_plan,
)
from fractalpus.smartscripts.dag_executor import HybridDagExecutor
from fractalpus.tablets_federated.genius_capsule import (
    GeniusCapsuleV1,
    GeniusSquadCartridgeSpec,
    GeniusVerifierSpec,
    verify_genius_capsule,
)
from fractalpus.tablets_federated.schema import (
    CANONICAL_PROVENANCES,
    TabletSchemaError,
)
from fractalpus.tablets_federated.signing import (
    TabletKeyring,
    TabletTrustPolicy,
)

if TYPE_CHECKING:
    from fractalpus.sovereign.squad_process import SquadTopology

CAPSULE_TRANSPLANT_CAPABILITY_ID = "tablets_federated.genius_capsule_transplant"

_CONSUMER_ID = "tablets_federated.cold_workspace_target"
_ACTIVATION_MECHANISM = "run_transplant"
_PASSING_PORTAL_STATUSES: frozenset[str] = frozenset({"ok", "verified_noop"})
_RESERVED_SPEC_KEYS: frozenset[str] = frozenset(
    {"callable", "command", "ref", "effect_class", "idempotent", "metadata", "params"}
)
_MAX_EXPONENT = 1024

__all__ = [
    "CAPSULE_TRANSPLANT_CAPABILITY_ID",
    "PortalRunOutcome",
    "VerifierProbeOutcome",
    "CapsuleTransplantReceipt",
    "GeniusCapsuleRunner",
    "transplant_and_verify",
]


@dataclass(frozen=True)
class PortalRunOutcome:
    """Execution outcome for a single ``executable_portals`` DAG."""

    portal_id: str
    status: str
    nodes_executed: int
    outputs: dict[str, Any]
    cost_usd: float
    latency_ms: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this portal run outcome to a JSON-compatible dictionary."""
        return {
            "portal_id": self.portal_id,
            "status": self.status,
            "nodes_executed": int(self.nodes_executed),
            "outputs": copy.deepcopy(self.outputs),
            "cost_usd": float(self.cost_usd),
            "latency_ms": float(self.latency_ms),
            "error": self.error,
        }


@dataclass(frozen=True)
class VerifierProbeOutcome:
    """Outcome of running a single verifier (and optional counterfactual mutant)."""

    verifier_id: str
    passed: bool
    counterfactual_failed: bool | None
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this verifier probe outcome to a JSON-compatible dictionary."""
        return {
            "verifier_id": self.verifier_id,
            "passed": bool(self.passed),
            "counterfactual_failed": self.counterfactual_failed,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class CapsuleTransplantReceipt:
    """Structured receipt emitted by a Genius Capsule cold-workspace transplant."""

    capsule_id: str
    domain_pack: str
    status: str
    verified: bool
    verification_reason: str
    portals_executed: int
    portals_passed: int
    verifiers_passed: int
    verifiers_total: int
    transplant_score: float
    total_cost_usd: float
    latency_ms: float
    portal_outcomes: tuple[PortalRunOutcome, ...]
    verifier_outcomes: tuple[VerifierProbeOutcome, ...]
    hydrated_topologies: tuple[str, ...]
    provenance: str
    applied: bool = False
    reason: str = ""
    shadow_replay_passed: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this transplant receipt to a JSON-compatible dictionary."""
        return {
            "capsule_id": self.capsule_id,
            "domain_pack": self.domain_pack,
            "status": self.status,
            "verified": bool(self.verified),
            "verification_reason": self.verification_reason,
            "portals_executed": int(self.portals_executed),
            "portals_passed": int(self.portals_passed),
            "verifiers_passed": int(self.verifiers_passed),
            "verifiers_total": int(self.verifiers_total),
            "transplant_score": float(self.transplant_score),
            "total_cost_usd": float(self.total_cost_usd),
            "latency_ms": float(self.latency_ms),
            "portal_outcomes": [o.to_dict() for o in self.portal_outcomes],
            "verifier_outcomes": [v.to_dict() for v in self.verifier_outcomes],
            "hydrated_topologies": list(self.hydrated_topologies),
            "provenance": self.provenance,
            "applied": bool(self.applied),
            "reason": self.reason,
            "shadow_replay_passed": bool(self.shadow_replay_passed),
        }


def _elapsed_ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 4)


def _validate_provenance(provenance: str) -> str:
    if not isinstance(provenance, str) or provenance not in CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(CANONICAL_PROVENANCES)}"
        )
    return provenance


def _safe_workspace_path(
    workspace_path: Path,
    rel: str | Path,
    *,
    allow_root: bool = False,
) -> Path:
    """Resolve *rel* strictly inside *workspace_path*, rejecting traversal escapes."""
    if not isinstance(rel, (str, Path)):
        raise ValueError(f"Workspace path must be str or Path, got {type(rel).__name__}")
    raw = str(rel).strip()
    if not raw or "\x00" in raw:
        raise ValueError("Workspace path must be a non-empty string without null bytes")
    if (
        raw.startswith(("/", "\\"))
        or Path(raw).is_absolute()
        or (len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha())
    ):
        raise ValueError(f"Absolute workspace path forbidden: {raw!r}")

    ws_resolved = workspace_path.resolve()
    target = (ws_resolved / raw).resolve()
    if not target.is_relative_to(ws_resolved):
        raise ValueError(f"Path traversal outside workspace forbidden: {raw!r}")
    if not allow_root and target == ws_resolved:
        raise ValueError(f"Target path must refer to a child entry inside workspace: {raw!r}")
    return target


def _strict_eq(left: Any, right: Any) -> bool:
    """Compare values for equality without conflating ``bool`` and ``int``/``float``."""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if len(left) != len(right):
            return False
        return all(k in right and _strict_eq(v, right[k]) for k, v in left.items())
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            return False
        return all(_strict_eq(a, b) for a, b in zip(left, right))
    return bool(left == right)


def _walk_json_path(data: Any, field_path: str) -> tuple[bool, Any]:
    """Walk a dotted JSON path across mappings and integer-indexed sequences."""
    current = data
    segments = [seg for seg in field_path.split(".") if seg != ""]
    for seg in segments:
        if isinstance(current, Mapping):
            if seg not in current:
                return False, None
            current = current[seg]
        elif isinstance(current, (list, tuple)):
            try:
                idx = int(seg)
            except ValueError:
                return False, None
            if idx < 0 or idx >= len(current):
                return False, None
            current = current[idx]
        else:
            return False, None
    return True, current


# ---------------------------------------------------------------------------
# Pure-AST safe expression evaluator (zero eval / exec)
# ---------------------------------------------------------------------------

_BIN_OPS: dict[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.BitAnd: operator.and_,
    ast.BitOr: operator.or_,
    ast.BitXor: operator.xor,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Not: operator.not_,
    ast.Invert: operator.invert,
}

_SAFE_MAPPING_METHODS: frozenset[str] = frozenset({"get", "keys", "values", "items"})
_SAFE_STR_METHODS: frozenset[str] = frozenset(
    {
        "strip",
        "lstrip",
        "rstrip",
        "lower",
        "upper",
        "startswith",
        "endswith",
        "count",
        "split",
        "splitlines",
        "replace",
        "isdigit",
        "isalpha",
    }
)


def _eval_safe_ast(
    expr: str,
    ws: Path,
) -> Any:
    """Safely evaluate a restricted Python expression scoped to *ws*."""
    if not isinstance(expr, str) or not expr.strip():
        raise ValueError("python_expr target must be a non-empty expression string")
    tree = ast.parse(expr, mode="eval")

    def _ws_exists(rel: str) -> bool:
        return _safe_workspace_path(ws, rel, allow_root=True).exists()

    def _ws_read_text(rel: str, encoding: str = "utf-8") -> str:
        target = _safe_workspace_path(ws, rel)
        return target.read_text(encoding=encoding)

    def _ws_read_json(rel: str) -> Any:
        target = _safe_workspace_path(ws, rel)
        return json.loads(target.read_text(encoding="utf-8"))

    safe_funcs: dict[str, Callable[..., Any]] = {
        "exists": _ws_exists,
        "read_text": _ws_read_text,
        "read_json": _ws_read_json,
        "len": len,
        "all": all,
        "any": any,
        "str": str,
        "int": int,
        "float": float,
        "bool": bool,
        "abs": abs,
        "min": min,
        "max": max,
        "sum": sum,
        "sorted": sorted,
        "set": set,
        "list": list,
        "tuple": tuple,
        "round": round,
    }
    safe_consts: dict[str, Any] = {"True": True, "False": False, "None": None}

    def _assign_target(target: ast.AST, value: Any, env: dict[str, Any]) -> None:
        if isinstance(target, ast.Name):
            if target.id.startswith("_"):
                raise ValueError(f"Disallowed comprehension variable: {target.id!r}")
            env[target.id] = value
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            seq = list(value)
            if len(seq) != len(target.elts):
                raise ValueError("Unpacking length mismatch in comprehension")
            for elt, item in zip(target.elts, seq):
                _assign_target(elt, item, env)
            return
        raise ValueError(f"Unsupported comprehension target node: {type(target).__name__}")

    def _eval_comprehension(
        elt: ast.AST,
        generators: Sequence[ast.comprehension],
        env: dict[str, Any],
    ) -> list[Any]:
        results: list[Any] = []

        def _step(idx: int, cur_env: dict[str, Any]) -> None:
            if idx == len(generators):
                results.append(_eval(elt, cur_env))
                return
            gen = generators[idx]
            if gen.is_async:
                raise ValueError("Async comprehensions are not allowed")
            iterable = _eval(gen.iter, cur_env)
            for item in iterable:
                next_env = dict(cur_env)
                _assign_target(gen.target, item, next_env)
                if all(bool(_eval(if_clause, next_env)) for if_clause in gen.ifs):
                    _step(idx + 1, next_env)

        _step(0, env)
        return results

    def _eval(node: ast.AST, env: dict[str, Any]) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body, env)
        if isinstance(node, ast.Constant):
            if node.value is None or isinstance(
                node.value, (bool, int, float, str, bytes)
            ):
                return node.value
            raise ValueError(f"Disallowed constant type: {type(node.value).__name__}")
        if isinstance(node, ast.Name):
            name = node.id
            if name.startswith("_"):
                raise ValueError(f"Disallowed name access: {name!r}")
            if name in env:
                return env[name]
            if name in safe_consts:
                return safe_consts[name]
            raise ValueError(f"Disallowed or unknown identifier: {name!r}")
        if isinstance(node, ast.List):
            return [_eval(elt, env) for elt in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(_eval(elt, env) for elt in node.elts)
        if isinstance(node, ast.Set):
            return {_eval(elt, env) for elt in node.elts}
        if isinstance(node, ast.Dict):
            out: dict[Any, Any] = {}
            for k_node, v_node in zip(node.keys, node.values):
                if k_node is None:
                    raise ValueError("Dict unpacking is not allowed")
                out[_eval(k_node, env)] = _eval(v_node, env)
            return out
        if isinstance(node, ast.UnaryOp):
            op_fn = _UNARY_OPS.get(type(node.op))
            if op_fn is None:
                raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")
            return op_fn(_eval(node.operand, env))
        if isinstance(node, ast.BinOp):
            left = _eval(node.left, env)
            right = _eval(node.right, env)
            if isinstance(node.op, ast.Pow):
                if isinstance(right, (int, float)) and abs(right) > _MAX_EXPONENT:
                    raise ValueError("Exponent exceeds safe limit")
                return operator.pow(left, right)
            op_fn = _BIN_OPS.get(type(node.op))
            if op_fn is None:
                raise ValueError(f"Unsupported binary operator: {type(node.op).__name__}")
            return op_fn(left, right)
        if isinstance(node, ast.BoolOp):
            if isinstance(node.op, ast.And):
                val: Any = True
                for operand in node.values:
                    val = _eval(operand, env)
                    if not val:
                        return val
                return val
            if isinstance(node.op, ast.Or):
                val = False
                for operand in node.values:
                    val = _eval(operand, env)
                    if val:
                        return val
                return val
            raise ValueError(f"Unsupported bool operator: {type(node.op).__name__}")
        if isinstance(node, ast.Compare):
            left = _eval(node.left, env)
            for op_node, comp_node in zip(node.ops, node.comparators):
                right = _eval(comp_node, env)
                if isinstance(op_node, ast.Eq):
                    ok = _strict_eq(left, right)
                elif isinstance(op_node, ast.NotEq):
                    ok = not _strict_eq(left, right)
                elif isinstance(op_node, ast.Lt):
                    ok = bool(left < right)
                elif isinstance(op_node, ast.LtE):
                    ok = bool(left <= right)
                elif isinstance(op_node, ast.Gt):
                    ok = bool(left > right)
                elif isinstance(op_node, ast.GtE):
                    ok = bool(left >= right)
                elif isinstance(op_node, ast.In):
                    ok = bool(left in right)
                elif isinstance(op_node, ast.NotIn):
                    ok = bool(left not in right)
                elif isinstance(op_node, ast.Is):
                    ok = left is right
                elif isinstance(op_node, ast.IsNot):
                    ok = left is not right
                else:
                    raise ValueError(f"Unsupported comparator: {type(op_node).__name__}")
                if not ok:
                    return False
                left = right
            return True
        if isinstance(node, ast.IfExp):
            return _eval(node.body, env) if _eval(node.test, env) else _eval(node.orelse, env)
        if isinstance(node, ast.Subscript):
            obj = _eval(node.value, env)
            if not isinstance(obj, (Mapping, list, tuple, str, bytes)):
                raise ValueError(f"Subscript not allowed on {type(obj).__name__}")
            if isinstance(node.slice, ast.Slice):
                lower = _eval(node.slice.lower, env) if node.slice.lower is not None else None
                upper = _eval(node.slice.upper, env) if node.slice.upper is not None else None
                step = _eval(node.slice.step, env) if node.slice.step is not None else None
                return obj[slice(lower, upper, step)]
            key = _eval(node.slice, env)
            return obj[key]
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise ValueError(f"Dunder/private attribute access forbidden: {node.attr!r}")
            obj = _eval(node.value, env)
            if isinstance(obj, Mapping) and node.attr in obj:
                return obj[node.attr]
            raise ValueError(
                f"Attribute access {node.attr!r} forbidden on {type(obj).__name__}"
            )
        if isinstance(node, ast.ListComp):
            return _eval_comprehension(node.elt, node.generators, env)
        if isinstance(node, ast.GeneratorExp):
            return tuple(_eval_comprehension(node.elt, node.generators, env))
        if isinstance(node, ast.Call):
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                raise ValueError("Starred arguments are not allowed")
            if any(kw.arg is None for kw in node.keywords):
                raise ValueError("Keyword unpacking is not allowed")
            args = [_eval(arg, env) for arg in node.args]
            kwargs = {kw.arg: _eval(kw.value, env) for kw in node.keywords if kw.arg is not None}
            if isinstance(node.func, ast.Name):
                func = safe_funcs.get(node.func.id)
                if func is None:
                    raise ValueError(f"Disallowed function call: {node.func.id!r}")
                return func(*args, **kwargs)
            if isinstance(node.func, ast.Attribute):
                method_name = node.func.attr
                if method_name.startswith("_"):
                    raise ValueError(f"Disallowed method call: {method_name!r}")
                target_obj = _eval(node.func.value, env)
                if isinstance(target_obj, Mapping) and method_name in _SAFE_MAPPING_METHODS:
                    return getattr(target_obj, method_name)(*args, **kwargs)
                if isinstance(target_obj, str) and method_name in _SAFE_STR_METHODS:
                    return getattr(target_obj, method_name)(*args, **kwargs)
                raise ValueError(
                    f"Disallowed method call {method_name!r} on {type(target_obj).__name__}"
                )
            raise ValueError(f"Disallowed call target: {type(node.func).__name__}")
        raise ValueError(f"Disallowed AST node: {type(node).__name__}")

    return _eval(tree, {})


# ---------------------------------------------------------------------------
# Workspace built-in deterministic actions
# ---------------------------------------------------------------------------


def _extract_action_params(
    node_spec: Mapping[str, Any],
    context: Mapping[str, Any],
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for key, value in node_spec.items():
        if key not in _RESERVED_SPEC_KEYS:
            merged[key] = copy.deepcopy(value)
    ctx_params = context.get("params")
    if isinstance(ctx_params, Mapping):
        merged.update(copy.deepcopy(dict(ctx_params)))
    spec_params = node_spec.get("params")
    if isinstance(spec_params, Mapping):
        merged.update(copy.deepcopy(dict(spec_params)))
    return merged


def _build_workspace_actions(workspace_path: Path) -> dict[str, Callable[[Mapping[str, Any]], Any]]:
    """Construct workspace-scoped deterministic built-in actions."""

    def _get_params(ctx: Mapping[str, Any]) -> Mapping[str, Any]:
        params = ctx.get("params")
        return params if isinstance(params, Mapping) else {}

    def _write_file(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        rel = str(params.get("path", ""))
        content = str(params.get("content", ""))
        encoding = str(params.get("encoding", "utf-8"))
        target = _safe_workspace_path(workspace_path, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode(encoding)
        target.write_bytes(raw)
        return {"path": rel, "bytes_written": len(raw)}

    def _append_file(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        rel = str(params.get("path", ""))
        content = str(params.get("content", ""))
        encoding = str(params.get("encoding", "utf-8"))
        target = _safe_workspace_path(workspace_path, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = content.encode(encoding)
        with target.open("ab") as fh:
            fh.write(raw)
        return {"path": rel, "bytes_written": len(raw)}

    def _write_json(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        rel = str(params.get("path", ""))
        data = params.get("data")
        indent = params.get("indent", 2)
        target = _safe_workspace_path(workspace_path, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = (json.dumps(data, indent=indent, sort_keys=True) + "\n").encode("utf-8")
        target.write_bytes(payload)
        return {"path": rel, "bytes_written": len(payload)}

    def _ensure_dir(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        rel = str(params.get("path", "."))
        target = _safe_workspace_path(workspace_path, rel, allow_root=True)
        target.mkdir(parents=True, exist_ok=True)
        return {"path": rel, "exists": target.is_dir()}

    def _copy_file(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        src_rel = str(params.get("src", params.get("source", "")))
        dst_rel = str(params.get("dst", params.get("dest", "")))
        src = _safe_workspace_path(workspace_path, src_rel)
        dst = _safe_workspace_path(workspace_path, dst_rel)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        return {"src": src_rel, "dst": dst_rel, "bytes_copied": dst.stat().st_size}

    def _read_file(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        rel = str(params.get("path", ""))
        encoding = str(params.get("encoding", "utf-8"))
        target = _safe_workspace_path(workspace_path, rel)
        text = target.read_text(encoding=encoding)
        return {"path": rel, "content": text}

    def _exists(ctx: Mapping[str, Any]) -> dict[str, Any]:
        params = _get_params(ctx)
        rel = str(params.get("path", ""))
        target = _safe_workspace_path(workspace_path, rel, allow_root=True)
        return {"path": rel, "exists": target.exists()}

    def _noop(ctx: Mapping[str, Any]) -> dict[str, Any]:
        _ = ctx
        return {"status": "noop"}

    return {
        "workspace.write_file": _write_file,
        "workspace.append_file": _append_file,
        "workspace.write_json": _write_json,
        "workspace.ensure_dir": _ensure_dir,
        "workspace.copy_file": _copy_file,
        "workspace.read_file": _read_file,
        "workspace.exists": _exists,
        "workspace.noop": _noop,
    }


def _invoke_action(fn: Callable[..., Any], context: Mapping[str, Any]) -> Any:
    try:
        return fn(context)
    except TypeError:
        return fn()


def _bind_portal_plan(
    plan: DagPlan,
    portal_id: str,
    builtin_actions: Mapping[str, Callable[..., Any]],
    caller_actions: Mapping[str, Callable[..., Any]],
) -> tuple[DagPlan, dict[str, Callable[..., Any]]]:
    """Bind node-specific ``params`` for deterministic nodes without mutating *plan*."""
    callables: dict[str, Callable[..., Any]] = dict(builtin_actions)
    callables.update(caller_actions)

    rebound_nodes: list[DagNode] = []
    changed = False
    for node in plan.nodes:
        c_ref = node.spec.get("callable")
        if node.kind == "det" and isinstance(c_ref, str):
            has_params = isinstance(node.spec.get("params"), Mapping) or any(
                k not in _RESERVED_SPEC_KEYS for k in node.spec
            )
            if c_ref in caller_actions and isinstance(node.spec.get("params"), Mapping):
                fn = caller_actions[c_ref]
                params_copy = copy.deepcopy(dict(node.spec["params"]))
                alias = f"__capsule_node__:{portal_id}:{node.id}:{c_ref}"

                def _caller_wrapper(
                    ctx: Mapping[str, Any],
                    _fn: Callable[..., Any] = fn,
                    _params: dict[str, Any] = params_copy,
                ) -> Any:
                    node_ctx = dict(ctx)
                    node_ctx["params"] = copy.deepcopy(_params)
                    return _invoke_action(_fn, node_ctx)

                callables[alias] = _caller_wrapper
                new_spec = copy.deepcopy(node.spec)
                new_spec["callable"] = alias
                rebound_nodes.append(
                    DagNode(
                        id=node.id,
                        kind=node.kind,
                        depends_on=node.depends_on,
                        spec=new_spec,
                        optional_stub=node.optional_stub,
                    )
                )
                changed = True
                continue

            if c_ref not in caller_actions and c_ref in builtin_actions and has_params:
                fn = builtin_actions[c_ref]
                node_spec_copy = copy.deepcopy(node.spec)
                alias = f"__capsule_node__:{portal_id}:{node.id}:{c_ref}"

                def _builtin_wrapper(
                    ctx: Mapping[str, Any],
                    _fn: Callable[..., Any] = fn,
                    _spec: dict[str, Any] = node_spec_copy,
                ) -> Any:
                    node_ctx = dict(ctx)
                    node_ctx["params"] = _extract_action_params(_spec, ctx)
                    return _fn(node_ctx)

                callables[alias] = _builtin_wrapper
                new_spec = copy.deepcopy(node.spec)
                new_spec["callable"] = alias
                rebound_nodes.append(
                    DagNode(
                        id=node.id,
                        kind=node.kind,
                        depends_on=node.depends_on,
                        spec=new_spec,
                        optional_stub=node.optional_stub,
                    )
                )
                changed = True
                continue

        rebound_nodes.append(node)

    if not changed:
        return plan, callables
    return (
        compile_dag(plan.plan_id, rebound_nodes, metadata=plan.metadata),
        callables,
    )


# ---------------------------------------------------------------------------
# Verifiers & counterfactual mutant evaluation
# ---------------------------------------------------------------------------


def _eval_file_contains(ws: Path, target: str, expected: Any) -> tuple[bool, str]:
    path = _safe_workspace_path(ws, target)
    if not path.is_file():
        return False, f"file_missing:{target}"
    text = path.read_text(encoding="utf-8")
    if isinstance(expected, str):
        if expected in text:
            return True, "ok"
        return False, f"substring_not_found:{target}"
    if isinstance(expected, (list, tuple)):
        missing = [str(item) for item in expected if str(item) not in text]
        if missing:
            return False, f"substrings_not_found:{target}:{missing[0]}"
        return True, "ok"
    if expected is None:
        return False, "file_contains_missing_expected"
    needle = str(expected)
    if needle in text:
        return True, "ok"
    return False, f"substring_not_found:{target}"


def _eval_file_absent(ws: Path, target: str, expected: Any) -> tuple[bool, str]:
    path = _safe_workspace_path(ws, target, allow_root=False)
    exists = path.exists()
    if expected is False:
        return (True, "ok") if exists else (False, f"expected_present_but_absent:{target}")
    return (False, f"expected_absent_but_exists:{target}") if exists else (True, "ok")


def _eval_json_field(ws: Path, target: str, expected: Any) -> tuple[bool, str]:
    if "::" in target:
        rel_path, field_path = target.split("::", 1)
    else:
        rel_path, field_path = target, ""
    path = _safe_workspace_path(ws, rel_path)
    if not path.is_file():
        return False, f"json_file_missing:{rel_path}"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return False, f"invalid_json:{rel_path}:{exc}"

    if not field_path:
        if isinstance(expected, Mapping) and isinstance(data, Mapping):
            for key, exp_val in expected.items():
                if key not in data or not _strict_eq(data[key], exp_val):
                    return False, f"json_subset_mismatch:{key}"
            return True, "ok"
        return (True, "ok") if _strict_eq(data, expected) else (False, "json_value_mismatch")

    found, actual = _walk_json_path(data, field_path)
    if not found:
        return False, f"json_field_missing:{field_path}"
    if _strict_eq(actual, expected):
        return True, "ok"
    return False, f"json_field_mismatch:{field_path}"


def _evaluate_single_verifier(
    spec: GeniusVerifierSpec,
    ws: Path,
    verifier_registry: Mapping[str, Callable[[Path, Mapping[str, Any]], bool]],
    *,
    raise_on_error: bool = False,
) -> tuple[bool, str]:
    kind = spec.kind
    try:
        if kind == "file_contains":
            return _eval_file_contains(ws, spec.target, spec.expected)
        if kind == "file_absent":
            return _eval_file_absent(ws, spec.target, spec.expected)
        if kind == "json_field":
            return _eval_json_field(ws, spec.target, spec.expected)
        if kind == "python_expr":
            result = _eval_safe_ast(spec.target, ws)
            if spec.expected is None or spec.expected is True:
                ok = bool(result) is True
            elif spec.expected is False:
                ok = bool(result) is False
            else:
                ok = _strict_eq(result, spec.expected)
            return (True, "ok") if ok else (False, "python_expr_false")
        if kind == "callable_ref":
            fn = verifier_registry.get(spec.target)
            if not callable(fn):
                return False, f"missing_verifier_callable:{spec.target}"
            ok = bool(fn(ws, spec.to_dict()))
            return (True, "ok") if ok else (False, f"callable_ref_failed:{spec.target}")
        if kind == "counterfactual_probe":
            fn = verifier_registry.get(spec.target)
            if callable(fn):
                ok = bool(fn(ws, spec.to_dict()))
                return (True, "ok") if ok else (False, f"counterfactual_probe_failed:{spec.target}")
            if isinstance(spec.expected, Mapping):
                exp = spec.expected
                if "path" in exp and "contains" in exp:
                    return _eval_file_contains(ws, str(exp["path"]), exp["contains"])
                if "json_field" in exp and "value" in exp:
                    jf = str(exp["json_field"])
                    if "path" in exp and "::" not in jf:
                        jf = f"{exp['path']}::{jf}"
                    return _eval_json_field(ws, jf, exp["value"])
                if "path" in exp and "absent" in exp:
                    absent_flag = bool(exp["absent"])
                    return _eval_file_absent(ws, str(exp["path"]), absent_flag)
                return False, "counterfactual_probe_missing_spec"
            return False, "counterfactual_probe_unresolvable"
        return False, f"unsupported_verifier_kind:{kind}"
    except Exception as exc:
        if raise_on_error:
            raise
        return False, f"verifier_error:{type(exc).__name__}:{exc}"


def _set_json_nested(data: Any, field_path: str, value: Any) -> Any:
    segments = [seg for seg in field_path.split(".") if seg != ""]
    if not segments:
        return value
    cur = data
    for seg in segments[:-1]:
        if isinstance(cur, dict):
            if seg not in cur or not isinstance(cur[seg], (dict, list)):
                cur[seg] = {}
            cur = cur[seg]
        elif isinstance(cur, list):
            idx = int(seg)
            cur = cur[idx]
        else:
            raise ValueError(f"Cannot traverse non-container segment {seg!r} in mutant")
    last = segments[-1]
    if isinstance(cur, dict):
        cur[last] = value
    elif isinstance(cur, list):
        cur[int(last)] = value
    else:
        raise ValueError(f"Cannot assign segment {last!r} on non-container in mutant")
    return data


def _apply_mutant(mutant_ws: Path, mutant: Mapping[str, Any]) -> None:
    """Apply a counterfactual mutant operation strictly inside *mutant_ws*."""
    if not isinstance(mutant, Mapping):
        raise ValueError("counterfactual_mutant must be a mapping")

    op = mutant.get("op")
    if isinstance(op, str):
        op_name = op.strip().lower()
        rel = mutant.get("path")
        if op_name == "delete_file":
            target = _safe_workspace_path(mutant_ws, str(rel))
            if target.is_file() or target.is_symlink():
                target.unlink()
            return
        if op_name == "write_file":
            target = _safe_workspace_path(mutant_ws, str(rel))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(mutant.get("content", "")), encoding="utf-8")
            return
        if op_name == "replace_text":
            target = _safe_workspace_path(mutant_ws, str(rel))
            if target.is_file():
                old = str(mutant.get("old", ""))
                new = str(mutant.get("new", ""))
                text = target.read_text(encoding="utf-8")
                target.write_text(text.replace(old, new), encoding="utf-8")
            return
        if op_name == "remove_text":
            target = _safe_workspace_path(mutant_ws, str(rel))
            if target.is_file():
                needle = str(mutant.get("text", ""))
                text = target.read_text(encoding="utf-8")
                target.write_text(text.replace(needle, ""), encoding="utf-8")
            return
        if op_name == "set_json_field":
            target = _safe_workspace_path(mutant_ws, str(rel))
            data: Any = {}
            if target.is_file():
                data = json.loads(target.read_text(encoding="utf-8"))
            updated = _set_json_nested(
                data, str(mutant.get("field", "")), copy.deepcopy(mutant.get("value"))
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(json.dumps(updated, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return
        if op_name == "corrupt_json":
            target = _safe_workspace_path(mutant_ws, str(rel))
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{corrupted_json", encoding="utf-8")
            return
        raise ValueError(f"Unsupported counterfactual mutant op: {op!r}")

    # Concise shorthand dict forms
    if "delete" in mutant:
        _apply_mutant(mutant_ws, {"op": "delete_file", "path": mutant["delete"]})
        return
    if "write" in mutant and isinstance(mutant["write"], Mapping):
        spec = dict(mutant["write"])
        spec["op"] = "write_file"
        _apply_mutant(mutant_ws, spec)
        return
    if "replace" in mutant and isinstance(mutant["replace"], Mapping):
        spec = dict(mutant["replace"])
        spec["op"] = "replace_text"
        _apply_mutant(mutant_ws, spec)
        return
    if "remove_text" in mutant and isinstance(mutant["remove_text"], Mapping):
        spec = dict(mutant["remove_text"])
        spec["op"] = "remove_text"
        _apply_mutant(mutant_ws, spec)
        return
    if "set_json" in mutant and isinstance(mutant["set_json"], Mapping):
        spec = dict(mutant["set_json"])
        spec["op"] = "set_json_field"
        _apply_mutant(mutant_ws, spec)
        return
    if "corrupt_json" in mutant:
        _apply_mutant(mutant_ws, {"op": "corrupt_json", "path": mutant["corrupt_json"]})
        return
    raise ValueError("Unrecognized counterfactual_mutant format")


# ---------------------------------------------------------------------------
# Telemetry helper
# ---------------------------------------------------------------------------


def _emit_transplant_telemetry(
    repo_root: str | Path,
    *,
    capsule_id: str,
    domain_pack: str,
    status: str,
    transplant_score: float,
    latency_ms: float,
    provenance: str,
    verification_reason: str,
    portals_executed: int,
    portals_passed: int,
    verifiers_passed: int,
    verifiers_total: int,
) -> None:
    effective = status == "PASS"
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": CAPSULE_TRANSPLANT_CAPABILITY_ID,
        "consumer_id": _CONSUMER_ID,
        "identified_consumer": _CONSUMER_ID,
        "default_on": True,
        "activation_mechanism": _ACTIVATION_MECHANISM,
        "provenance": provenance,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": CAPSULE_TRANSPLANT_CAPABILITY_ID,
        "consumer_id": _CONSUMER_ID,
        "default_on": True,
        "activation_mechanism": _ACTIVATION_MECHANISM,
        "provenance": provenance,
        "crashed": False,
        "exit_code": 0 if effective else 1,
        "behavioral_delta": {
            "changed": effective,
            "receipt_id": capsule_id,
            "transplant_score": float(transplant_score),
            "provenance": provenance,
        },
    }
    detail = {
        "capsule_id": capsule_id,
        "domain_pack": domain_pack,
        "status": status,
        "verification_reason": verification_reason,
        "portals_executed": int(portals_executed),
        "portals_passed": int(portals_passed),
        "verifiers_passed": int(verifiers_passed),
        "verifiers_total": int(verifiers_total),
        "transplant_score": float(transplant_score),
    }
    record_organ_activation(
        CAPSULE_TRANSPLANT_CAPABILITY_ID,
        ops_dir=Path(repo_root) / ".ops",
        invoked=True,
        effective=effective,
        provenance=provenance,
        latency_ms=float(latency_ms),
        decision_contract=decision_contract,
        decision_effect=decision_effect,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# Runner class and convenience wrapper
# ---------------------------------------------------------------------------


class GeniusCapsuleRunner:
    """Verifies, hydrates, executes, and probes Genius Capsules in a cold workspace."""

    @staticmethod
    def load_capsule(
        source: GeniusCapsuleV1 | Mapping[str, Any] | str | Path,
    ) -> GeniusCapsuleV1:
        """Load a ``GeniusCapsuleV1`` from an instance, mapping, or JSON file path."""
        if isinstance(source, GeniusCapsuleV1):
            return source
        if isinstance(source, Mapping):
            return GeniusCapsuleV1.from_dict(source)
        if isinstance(source, (str, Path)):
            path = Path(source)
            try:
                raw_text = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise TabletSchemaError(f"Failed to read capsule file {path}: {exc}") from exc
            try:
                data = json.loads(raw_text)
            except ValueError as exc:
                raise TabletSchemaError(f"Invalid JSON in capsule file {path}: {exc}") from exc
            if not isinstance(data, Mapping):
                raise TabletSchemaError(f"Capsule JSON root must be a mapping in {path}")
            return GeniusCapsuleV1.from_dict(data)
        raise TabletSchemaError(
            f"Unsupported capsule source type: {type(source).__name__}"
        )

    @staticmethod
    def hydrate_squad_topologies(capsule: GeniusCapsuleV1) -> list[SquadTopology]:
        """Hydrate all embedded ``squad_cartridges`` specs into ``SquadTopology`` objects."""
        topologies: list[SquadTopology] = []
        for entry in capsule.squad_cartridges:
            spec = GeniusSquadCartridgeSpec.from_dict(entry)
            topologies.append(spec.to_squad_topology())
        return topologies

    def _execute_in_workspace(
        self,
        parsed: GeniusCapsuleV1,
        workspace_path: Path,
        *,
        action_registry: Mapping[str, Callable[..., Any]] | None,
        verifier_registry: Mapping[str, Callable[[Path, Mapping[str, Any]], bool]] | None,
    ) -> tuple[list[PortalRunOutcome], list[VerifierProbeOutcome], str, float, int, int, int, int]:
        """Execute portals and verifiers (with counterfactual probes) inside *workspace_path*."""
        builtin_actions = _build_workspace_actions(workspace_path)
        caller_actions = dict(action_registry or {})
        portal_outcomes: list[PortalRunOutcome] = []
        prior_portal_outputs: dict[str, Any] = {}

        for idx, portal_raw in enumerate(parsed.executable_portals):
            p_t0 = time.perf_counter()
            portal_id = str(
                (portal_raw.get("plan_id") or portal_raw.get("id"))
                if isinstance(portal_raw, Mapping)
                else f"portal_{idx}"
            )
            if not portal_id:
                portal_id = f"portal_{idx}"
            try:
                plan = lift_plan(portal_raw)
                portal_id = plan.plan_id or portal_id
                bound_plan, portal_callables = _bind_portal_plan(
                    plan,
                    portal_id,
                    builtin_actions,
                    caller_actions,
                )
                executor = HybridDagExecutor(
                    callables=portal_callables,
                    worktree_path=workspace_path,
                    required_commands=(),
                    require_python=False,
                )
                portal_ctx: dict[str, Any] = {
                    "workspace_dir": str(workspace_path),
                    "workspace_path": workspace_path,
                    "capsule_id": parsed.capsule_id,
                    "domain_pack": parsed.domain_pack,
                    "portal_id": portal_id,
                    "portal_outputs": copy.deepcopy(prior_portal_outputs),
                    "params": {},
                }
                dag_receipt = executor.execute(bound_plan, context=portal_ctx)
                outputs = {r.node_id: r.output for r in dag_receipt.node_receipts}
                prior_portal_outputs[portal_id] = copy.deepcopy(outputs)
                portal_outcomes.append(
                    PortalRunOutcome(
                        portal_id=portal_id,
                        status=str(dag_receipt.status),
                        nodes_executed=len(dag_receipt.node_receipts),
                        outputs=outputs,
                        cost_usd=float(dag_receipt.total_estimated_cost_usd),
                        latency_ms=float(dag_receipt.total_latency_ms),
                        error=dag_receipt.error,
                    )
                )
            except Exception as exc:
                portal_outcomes.append(
                    PortalRunOutcome(
                        portal_id=portal_id,
                        status="error",
                        nodes_executed=0,
                        outputs={},
                        cost_usd=0.0,
                        latency_ms=_elapsed_ms(p_t0),
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )

        v_registry = dict(verifier_registry or {})
        verifier_outcomes: list[VerifierProbeOutcome] = []
        for raw_verifier in parsed.verifiers:
            spec = GeniusVerifierSpec.from_dict(raw_verifier)
            passed, detail = _evaluate_single_verifier(spec, workspace_path, v_registry)
            counterfactual_failed: bool | None = None

            if spec.counterfactual_mutant is not None:
                try:
                    with tempfile.TemporaryDirectory(prefix="capsule_mutant_") as tmp_dir:
                        mutant_ws = Path(tmp_dir) / "ws"
                        shutil.copytree(workspace_path, mutant_ws, symlinks=False)
                        _apply_mutant(mutant_ws, spec.counterfactual_mutant)
                        mutant_passed, _mutant_detail = _evaluate_single_verifier(
                            spec, mutant_ws, v_registry, raise_on_error=True
                        )
                        counterfactual_failed = not mutant_passed
                        if passed and not counterfactual_failed:
                            passed = False
                            detail = "vacuous_verifier_passed_counterfactual_mutant"
                except Exception as exc:
                    counterfactual_failed = False
                    passed = False
                    detail = f"mutant_error:{type(exc).__name__}:{exc}"

            verifier_outcomes.append(
                VerifierProbeOutcome(
                    verifier_id=spec.verifier_id,
                    passed=passed,
                    counterfactual_failed=counterfactual_failed,
                    detail=detail,
                )
            )

        portals_executed = len(portal_outcomes)
        portals_passed = sum(
            1 for o in portal_outcomes if o.status in _PASSING_PORTAL_STATUSES
        )
        verifiers_total = len(verifier_outcomes)
        verifiers_passed = sum(1 for o in verifier_outcomes if o.passed)

        if portals_executed == 0 or verifiers_total == 0:
            transplant_score = 0.0
            status = "FAIL"
        else:
            transplant_score = 0.5 * (portals_passed / portals_executed) + 0.5 * (
                verifiers_passed / verifiers_total
            )
            status = (
                "PASS"
                if (
                    portals_passed == portals_executed
                    and verifiers_passed == verifiers_total
                )
                else "FAIL"
            )
        return (
            portal_outcomes,
            verifier_outcomes,
            status,
            transplant_score,
            portals_executed,
            portals_passed,
            verifiers_passed,
            verifiers_total,
        )

    def run_transplant(
        self,
        capsule: GeniusCapsuleV1 | Mapping[str, Any] | str | Path,
        workspace_dir: str | Path,
        *,
        trust_policy: TabletTrustPolicy,
        keyring: TabletKeyring | None = None,
        action_registry: Mapping[str, Callable[..., Any]] | None = None,
        verifier_registry: Mapping[str, Callable[[Path, Mapping[str, Any]], bool]] | None = None,
        repo_root: str | Path | None = None,
        provenance: str = "live_execution",
        now_utc: str | None = None,
        consent: bool = False,
        expected_sha256: str | None = None,
    ) -> CapsuleTransplantReceipt:
        """Verify, shadow-replay, hydrate, execute portals, and verify outcomes in *workspace_dir*."""
        canonical_prov = _validate_provenance(provenance)
        t0 = time.perf_counter()

        # 0. Explicit consent gate STRICTLY BEFORE parsing or touching workspace_dir.
        if consent is not True:
            latency_ms = _elapsed_ms(t0)
            reason = "consent_required"
            if repo_root is not None:
                _emit_transplant_telemetry(
                    repo_root,
                    capsule_id="",
                    domain_pack="",
                    status="REJECTED",
                    transplant_score=0.0,
                    latency_ms=latency_ms,
                    provenance=canonical_prov,
                    verification_reason=reason,
                    portals_executed=0,
                    portals_passed=0,
                    verifiers_passed=0,
                    verifiers_total=0,
                )
            return CapsuleTransplantReceipt(
                capsule_id="",
                domain_pack="",
                status="REJECTED",
                verified=False,
                verification_reason=reason,
                portals_executed=0,
                portals_passed=0,
                verifiers_passed=0,
                verifiers_total=0,
                transplant_score=0.0,
                total_cost_usd=0.0,
                latency_ms=latency_ms,
                portal_outcomes=(),
                verifier_outcomes=(),
                hydrated_topologies=(),
                provenance=canonical_prov,
                applied=False,
                reason=reason,
                shadow_replay_passed=False,
            )

        # 1. Parse capsule.
        try:
            parsed = self.load_capsule(capsule)
        except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
            latency_ms = _elapsed_ms(t0)
            reason = f"malformed_capsule:{exc}"
            if repo_root is not None:
                _emit_transplant_telemetry(
                    repo_root,
                    capsule_id="",
                    domain_pack="",
                    status="REJECTED",
                    transplant_score=0.0,
                    latency_ms=latency_ms,
                    provenance=canonical_prov,
                    verification_reason=reason,
                    portals_executed=0,
                    portals_passed=0,
                    verifiers_passed=0,
                    verifiers_total=0,
                )
            return CapsuleTransplantReceipt(
                capsule_id="",
                domain_pack="",
                status="REJECTED",
                verified=False,
                verification_reason=reason,
                portals_executed=0,
                portals_passed=0,
                verifiers_passed=0,
                verifiers_total=0,
                transplant_score=0.0,
                total_cost_usd=0.0,
                latency_ms=latency_ms,
                portal_outcomes=(),
                verifier_outcomes=(),
                hydrated_topologies=(),
                provenance=canonical_prov,
                applied=False,
                reason=reason,
                shadow_replay_passed=False,
            )

        # 1b. Optional caller-pinned SHA-256 digest check.
        if expected_sha256 is not None:
            normalized_expected = str(expected_sha256).strip().lower().removeprefix("sha256:")
            actual_sha256 = hashlib.sha256(parsed.canonical_bytes()).hexdigest().lower()
            capsule_id_hex = (
                parsed.capsule_id[len("sha256:") :].lower()
                if parsed.capsule_id.startswith("sha256:")
                else parsed.capsule_id.lower()
            )
            if normalized_expected not in {actual_sha256, capsule_id_hex}:
                latency_ms = _elapsed_ms(t0)
                reason = "digest_mismatch"
                if repo_root is not None:
                    _emit_transplant_telemetry(
                        repo_root,
                        capsule_id=parsed.capsule_id,
                        domain_pack=parsed.domain_pack,
                        status="REJECTED",
                        transplant_score=0.0,
                        latency_ms=latency_ms,
                        provenance=canonical_prov,
                        verification_reason=reason,
                        portals_executed=0,
                        portals_passed=0,
                        verifiers_passed=0,
                        verifiers_total=0,
                    )
                return CapsuleTransplantReceipt(
                    capsule_id=parsed.capsule_id,
                    domain_pack=parsed.domain_pack,
                    status="REJECTED",
                    verified=False,
                    verification_reason=reason,
                    portals_executed=0,
                    portals_passed=0,
                    verifiers_passed=0,
                    verifiers_total=0,
                    transplant_score=0.0,
                    total_cost_usd=0.0,
                    latency_ms=latency_ms,
                    portal_outcomes=(),
                    verifier_outcomes=(),
                    hydrated_topologies=(),
                    provenance=canonical_prov,
                    applied=False,
                    reason=reason,
                    shadow_replay_passed=False,
                )

        # 2. Fail-closed verification.
        vr = verify_genius_capsule(
            parsed,
            trust_policy,
            keyring=keyring,
            now_utc=now_utc,
        )
        if not vr.valid:
            latency_ms = _elapsed_ms(t0)
            if repo_root is not None:
                _emit_transplant_telemetry(
                    repo_root,
                    capsule_id=parsed.capsule_id,
                    domain_pack=parsed.domain_pack,
                    status="REJECTED",
                    transplant_score=0.0,
                    latency_ms=latency_ms,
                    provenance=canonical_prov,
                    verification_reason=vr.reason,
                    portals_executed=0,
                    portals_passed=0,
                    verifiers_passed=0,
                    verifiers_total=0,
                )
            return CapsuleTransplantReceipt(
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                status="REJECTED",
                verified=False,
                verification_reason=vr.reason,
                portals_executed=0,
                portals_passed=0,
                verifiers_passed=0,
                verifiers_total=0,
                transplant_score=0.0,
                total_cost_usd=0.0,
                latency_ms=latency_ms,
                portal_outcomes=(),
                verifier_outcomes=(),
                hydrated_topologies=(),
                provenance=canonical_prov,
                applied=False,
                reason=vr.reason,
                shadow_replay_passed=False,
            )

        # 3. Hydrate squad topologies.
        workspace_path = Path(workspace_dir).resolve()
        topologies = self.hydrate_squad_topologies(parsed)
        hydrated_topologies = tuple(t.topology_id for t in topologies)

        # 4. Dry-run / shadow replay in an isolated temporary workspace first.
        with tempfile.TemporaryDirectory(prefix="capsule_shadow_") as shadow_tmp:
            shadow_ws = Path(shadow_tmp) / "ws"
            if workspace_path.is_dir():
                shutil.copytree(workspace_path, shadow_ws, symlinks=False)
            else:
                shadow_ws.mkdir(parents=True, exist_ok=True)

            (
                shadow_portals,
                shadow_verifiers,
                shadow_status,
                shadow_score,
                shadow_portals_executed,
                shadow_portals_passed,
                shadow_verifiers_passed,
                shadow_verifiers_total,
            ) = self._execute_in_workspace(
                parsed,
                shadow_ws,
                action_registry=action_registry,
                verifier_registry=verifier_registry,
            )

        if shadow_status != "PASS":
            if shadow_portals_executed == 0:
                verification_reason = "empty_executable_portals"
            elif shadow_verifiers_total == 0:
                verification_reason = "empty_verifiers"
            else:
                verification_reason = "shadow_replay_failed"
            total_cost_usd = sum(o.cost_usd for o in shadow_portals)
            total_latency_ms = _elapsed_ms(t0)
            if repo_root is not None:
                _emit_transplant_telemetry(
                    repo_root,
                    capsule_id=parsed.capsule_id,
                    domain_pack=parsed.domain_pack,
                    status="FAIL",
                    transplant_score=shadow_score,
                    latency_ms=total_latency_ms,
                    provenance=canonical_prov,
                    verification_reason=verification_reason,
                    portals_executed=shadow_portals_executed,
                    portals_passed=shadow_portals_passed,
                    verifiers_passed=shadow_verifiers_passed,
                    verifiers_total=shadow_verifiers_total,
                )
            return CapsuleTransplantReceipt(
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                status="FAIL",
                verified=True,
                verification_reason=verification_reason,
                portals_executed=shadow_portals_executed,
                portals_passed=shadow_portals_passed,
                verifiers_passed=shadow_verifiers_passed,
                verifiers_total=shadow_verifiers_total,
                transplant_score=shadow_score,
                total_cost_usd=total_cost_usd,
                latency_ms=total_latency_ms,
                portal_outcomes=tuple(shadow_portals),
                verifier_outcomes=tuple(shadow_verifiers),
                hydrated_topologies=hydrated_topologies,
                provenance=canonical_prov,
                applied=False,
                reason=verification_reason,
                shadow_replay_passed=False,
            )

        # 5. Shadow replay succeeded — apply cleanly to target workspace_dir.
        workspace_path.mkdir(parents=True, exist_ok=True)
        (
            portal_outcomes,
            verifier_outcomes,
            status,
            transplant_score,
            portals_executed,
            portals_passed,
            verifiers_passed,
            verifiers_total,
        ) = self._execute_in_workspace(
            parsed,
            workspace_path,
            action_registry=action_registry,
            verifier_registry=verifier_registry,
        )

        # 6. Aggregate receipt metrics and status.
        verification_reason = vr.reason
        if portals_executed == 0:
            verification_reason = "empty_executable_portals"
        elif verifiers_total == 0:
            verification_reason = "empty_verifiers"
        applied = status == "PASS"
        total_cost_usd = sum(o.cost_usd for o in portal_outcomes)
        total_latency_ms = _elapsed_ms(t0)

        if repo_root is not None:
            _emit_transplant_telemetry(
                repo_root,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                status=status,
                transplant_score=transplant_score,
                latency_ms=total_latency_ms,
                provenance=canonical_prov,
                verification_reason=verification_reason,
                portals_executed=portals_executed,
                portals_passed=portals_passed,
                verifiers_passed=verifiers_passed,
                verifiers_total=verifiers_total,
            )

        return CapsuleTransplantReceipt(
            capsule_id=parsed.capsule_id,
            domain_pack=parsed.domain_pack,
            status=status,
            verified=True,
            verification_reason=verification_reason,
            portals_executed=portals_executed,
            portals_passed=portals_passed,
            verifiers_passed=verifiers_passed,
            verifiers_total=verifiers_total,
            transplant_score=transplant_score,
            total_cost_usd=total_cost_usd,
            latency_ms=total_latency_ms,
            portal_outcomes=tuple(portal_outcomes),
            verifier_outcomes=tuple(verifier_outcomes),
            hydrated_topologies=hydrated_topologies,
            provenance=canonical_prov,
            applied=applied,
            reason="ok" if applied else verification_reason,
            shadow_replay_passed=True,
        )


def transplant_and_verify(
    capsule: GeniusCapsuleV1 | Mapping[str, Any] | str | Path,
    workspace_dir: str | Path,
    *,
    trust_policy: TabletTrustPolicy,
    keyring: TabletKeyring | None = None,
    action_registry: Mapping[str, Callable[..., Any]] | None = None,
    verifier_registry: Mapping[str, Callable[[Path, Mapping[str, Any]], bool]] | None = None,
    repo_root: str | Path | None = None,
    provenance: str = "live_execution",
    now_utc: str | None = None,
    consent: bool = False,
    expected_sha256: str | None = None,
) -> CapsuleTransplantReceipt:
    """Convenience wrapper running :meth:`GeniusCapsuleRunner.run_transplant`."""
    return GeniusCapsuleRunner().run_transplant(
        capsule,
        workspace_dir,
        trust_policy=trust_policy,
        keyring=keyring,
        action_registry=action_registry,
        verifier_registry=verifier_registry,
        repo_root=repo_root,
        provenance=provenance,
        now_utc=now_utc,
        consent=consent,
        expected_sha256=expected_sha256,
    )
