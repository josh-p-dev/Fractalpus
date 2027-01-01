"""Deterministic AST-validated policy mutation and sandboxed replay for RSI.

This module is stdlib-only and provides:
- ``PolicySurface``: supported shadow RSI policy surfaces.
- ``PolicyProgram``: immutable, JSON-serializable policy program descriptor.
- ``validate_policy_ast``: strict static AST safety validator.
- ``PolicyMutator``: baseline program generator, deterministic mutator, and
  sandboxed compiler with zero file, network, or environment I/O.
- ``replay_policy_on_trace``: pure deterministic replay against a duck-typed
  trace record.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import random
import re
import signal
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.causal_replay import DoublyRobustOPE, LoggedTrace
except ImportError:
    DoublyRobustOPE = None  # type: ignore[assignment]
    LoggedTrace = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.immutable_rails import (
        IMMUTABLE_AST_SYMBOLS,
        IMMUTABLE_RAIL_EXIT_CODE,
        ImmutableRailViolation,
        assert_mutation_allowed,
        check_diff_immutable,
        check_evolve_block_capability_proof,
    )
except ImportError as exc:  # pragma: no cover - fail-closed fallback
    IMMUTABLE_AST_SYMBOLS = ()
    IMMUTABLE_RAIL_EXIT_CODE = 3
    ImmutableRailViolation = None  # type: ignore[assignment]
    assert_mutation_allowed = None  # type: ignore[assignment]
    check_diff_immutable = None  # type: ignore[assignment]
    check_evolve_block_capability_proof = None  # type: ignore[assignment]
    _IMMUTABLE_RAILS_IMPORT_ERROR: ImportError | None = exc
else:
    _IMMUTABLE_RAILS_IMPORT_ERROR = None

try:
    from fractalpus.rsi.capability_proof import (
        SAFE_PURE_MODULES,
        issue_capability_certificate,
        verify_capability_certificate,
    )
except ImportError as exc:  # pragma: no cover - fail-closed fallback
    SAFE_PURE_MODULES = frozenset()
    issue_capability_certificate = None  # type: ignore[assignment]
    verify_capability_certificate = None  # type: ignore[assignment]
    _CAPABILITY_PROOF_IMPORT_ERROR: ImportError | None = exc
else:
    _CAPABILITY_PROOF_IMPORT_ERROR = None

_FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "exec",
        "eval",
        "open",
        "__import__",
        "compile",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
    }
)

_SAFE_BUILTINS: dict[str, Any] = {
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "int": int,
    "float": float,
    "bool": bool,
    "str": str,
}


def _emit_rsi_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    activation_mechanism: str | None = None,
) -> dict[str, Any] | None:
    try:
        from ._io import is_rsi_telemetry_suppressed

        if is_rsi_telemetry_suppressed():
            return None
    except Exception:
        pass
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.rsi.policy_mutator"
    surface = "post_tool_use"
    event = "rsi.policy_mutator.policy_evaluated"
    consumer_id = "fractalpus.rsi.daemon_and_proof_verifier_consumer"
    eff_ops: Path | str | None = (
        ops_dir if ops_dir is not None else os.environ.get("FRACTALPUS_OPS_DIR")
    )
    if not eff_ops:
        return None
    eff = bool(effective)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism or f"rsi.policy_mutator.{action}",
        "surface": surface,
        "event": event,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if eff else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": eff,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"rsi:{surface}:{event}",
            invoked=True,
            effective=eff,
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


_MAX_AST_NODE_COUNT: int = 250
EVOLVE_BLOCK_START: str = "# EVOLVE-BLOCK-START"
EVOLVE_BLOCK_END: str = "# EVOLVE-BLOCK-END"


def extract_evolve_block(source_code: str) -> str:
    """Extract the region between EVOLVE-BLOCK-START and EVOLVE-BLOCK-END."""
    if not isinstance(source_code, str) or not source_code:
        return ""
    lines = source_code.splitlines()
    start_idx: int | None = None
    end_idx: int | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped == EVOLVE_BLOCK_START and start_idx is None:
            start_idx = idx + 1
        elif stripped == EVOLVE_BLOCK_END and start_idx is not None:
            end_idx = idx
            break
    if start_idx is None or end_idx is None or end_idx < start_idx:
        return ""
    return textwrap.dedent("\n".join(lines[start_idx:end_idx])).strip()


def compute_evolve_block_hash(source_code: str) -> str:
    """Return a deterministic 12-char SHA-256 hex digest of the evolve block."""
    block = extract_evolve_block(source_code)
    if not block:
        return ""
    return hashlib.sha256(block.encode("utf-8")).hexdigest()[:12]


class PolicySurface(str, Enum):
    """Policy surfaces eligible for shadow RSI mutation and replay."""

    WATCH_BACKOFF = "watch_backoff"
    GEAR_HYSTERESIS = "gear_hysteresis"
    RETRY_ESCALATION = "retry_escalation"
    BUDGET_PACING = "budget_pacing"


def _validate_positive_finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return fval


@dataclass(frozen=True)
class PolicyProgram:
    """Immutable descriptor for a single executable policy function."""

    program_id: str
    surface: PolicySurface
    function_name: str
    source_code: str
    params: dict[str, float | int | str]
    ast_node_count: int
    parent_id: str | None = None
    mutation_op: str = "baseline"
    generation: int = 0
    secondary_parent_id: str | None = None
    evolve_block_hash: str = ""
    capability_certificate: dict[str, Any] | None = None

    def extract_evolve_block(self) -> str:
        """Return the evolve-block region of this program's source code."""
        return extract_evolve_block(self.source_code)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this policy program to a JSON-safe dictionary."""
        return {
            "program_id": self.program_id,
            "surface": self.surface.value,
            "function_name": self.function_name,
            "source_code": self.source_code,
            "params": dict(self.params),
            "ast_node_count": int(self.ast_node_count),
            "parent_id": self.parent_id,
            "mutation_op": self.mutation_op,
            "generation": int(self.generation),
            "secondary_parent_id": self.secondary_parent_id,
            "evolve_block_hash": self.evolve_block_hash or compute_evolve_block_hash(self.source_code),
            "capability_certificate": (
                dict(self.capability_certificate)
                if isinstance(self.capability_certificate, Mapping)
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PolicyProgram:
        """Deserialize a policy program from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError(f"PolicyProgram.from_dict requires a Mapping, got {type(data).__name__}")
        raw_surface = data["surface"]
        surface = (
            raw_surface
            if isinstance(raw_surface, PolicySurface)
            else PolicySurface(str(raw_surface))
        )
        raw_params = data.get("params", {})
        params: dict[str, float | int | str] = {}
        if isinstance(raw_params, Mapping):
            for k, v in raw_params.items():
                if isinstance(v, float) and not math.isfinite(v):
                    raise ValueError(f"Non-finite param '{k}': {v!r}")
                if isinstance(v, (bool, int, float, str)):
                    params[str(k)] = int(v) if isinstance(v, bool) else v
        parent_raw = data.get("parent_id")
        sec_parent_raw = data.get("secondary_parent_id")
        source_code = str(data["source_code"])
        block_hash = str(data.get("evolve_block_hash", "")) or compute_evolve_block_hash(source_code)
        raw_cert = data.get("capability_certificate")
        capability_certificate = dict(raw_cert) if isinstance(raw_cert, Mapping) else None
        return cls(
            program_id=str(data["program_id"]),
            surface=surface,
            function_name=str(data["function_name"]),
            source_code=source_code,
            params=params,
            ast_node_count=int(data["ast_node_count"]),
            parent_id=None if parent_raw is None else str(parent_raw),
            mutation_op=str(data.get("mutation_op", "baseline")),
            generation=int(data.get("generation", 0)),
            secondary_parent_id=None if sec_parent_raw is None else str(sec_parent_raw),
            evolve_block_hash=block_hash,
            capability_certificate=capability_certificate,
        )


def _issue_verified_policy_certificate(
    source_code: str,
    *,
    target: str,
    declared_capabilities: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Issue and verify a PC2/PCAA certificate for a candidate policy; return None on failure."""
    if issue_capability_certificate is None or verify_capability_certificate is None:
        return None
    cert = issue_capability_certificate(
        source_code,
        target=target,
        declared_capabilities=declared_capabilities,
    )
    if not cert.verified:
        return None
    ok, _fresh, _reasons = verify_capability_certificate(
        source_code,
        cert,
        target=target,
        declared_capabilities=declared_capabilities,
    )
    if not ok:
        return None
    return cert.to_dict()


def check_policy_immutable_rails(
    source_code: str,
    *,
    surface: PolicySurface | str | None = None,
    target_paths: Sequence[str] = (),
    certificate: Mapping[str, Any] | Any | None = None,
    declared_capabilities: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate policy source, target paths, and PC2/PCAA certificate against immutable safety rails.

    Fails closed if ``fractalpus.rsi.immutable_rails`` or
    ``fractalpus.rsi.capability_proof`` is unavailable. Never passes ``ops_dir``
    so validation performs zero file, network, or env I/O.
    """
    if (
        check_diff_immutable is None
        or assert_mutation_allowed is None
        or check_evolve_block_capability_proof is None
    ):
        raise PermissionError(
            f"immutable_rails unavailable; failing closed (exit {IMMUTABLE_RAIL_EXIT_CODE}): "
            f"{_IMMUTABLE_RAILS_IMPORT_ERROR}"
        )
    if issue_capability_certificate is None or verify_capability_certificate is None:
        raise PermissionError(
            f"capability_proof unavailable; failing closed (exit {IMMUTABLE_RAIL_EXIT_CODE}): "
            f"{_CAPABILITY_PROOF_IMPORT_ERROR}"
        )

    if not isinstance(source_code, str):
        if ImmutableRailViolation is not None:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "<malformed>",
                f"Policy source_code must be str, got {type(source_code).__name__}",
            )
        raise PermissionError(
            f"[NC-RAIL-01] <malformed>: source_code must be str, got {type(source_code).__name__}"
        )

    if isinstance(target_paths, (str, bytes)) or not isinstance(target_paths, Sequence):
        if ImmutableRailViolation is not None:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "<malformed>",
                f"target_paths must be a sequence, got {type(target_paths).__name__}",
            )
        raise PermissionError(
            "[NC-RAIL-01] <malformed>: target_paths must be a sequence"
        )

    effective_paths: list[str] = []
    for p in target_paths:
        if not isinstance(p, (str, Path)):
            if ImmutableRailViolation is not None:
                raise ImmutableRailViolation(
                    "NC-RAIL-01",
                    "<malformed>",
                    f"target_path must be str or Path, got {type(p).__name__}",
                )
            raise PermissionError("[NC-RAIL-01] <malformed>: target_path must be str or Path")
        p_str = str(p)
        if not p_str.strip() or "\x00" in p_str:
            if ImmutableRailViolation is not None:
                raise ImmutableRailViolation(
                    "NC-RAIL-01",
                    "<malformed>",
                    "target_path must be non-empty and contain no NUL bytes",
                )
            raise PermissionError("[NC-RAIL-01] <malformed>: invalid target_path")
        effective_paths.append(p_str)

    surface_val: str | None = None
    if surface is not None:
        if not isinstance(surface, (PolicySurface, str)):
            if ImmutableRailViolation is not None:
                raise ImmutableRailViolation(
                    "NC-RAIL-01",
                    "<malformed>",
                    f"surface must be PolicySurface, str, or None, got {type(surface).__name__}",
                )
            raise PermissionError("[NC-RAIL-01] <malformed>: invalid surface type")
        surface_val = surface.value if isinstance(surface, PolicySurface) else str(surface)
        if "safety_rails" in surface_val:
            effective_paths.append(surface_val)
        if "immutable_rails" in surface_val:
            effective_paths.append("fractalpus/rsi/immutable_rails.py")

    primary_target = (
        effective_paths[0]
        if effective_paths
        else (f"policy/{surface_val}.py" if surface_val else "policy/candidate.py")
    )
    if effective_paths:
        assert_mutation_allowed(effective_paths, diff_text=source_code, ops_dir=None)
    else:
        check_diff_immutable(primary_target, diff_text=source_code, ops_dir=None)

    # Strip zero-width/control chars so obfuscated env flags or rail-weakening
    # strings cannot slip past regex or substring checks.
    normalized_source = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]", "", source_code)
    upper_source = normalized_source.upper()
    compact_upper = re.sub(r"[\s\-]+", "_", upper_source)
    for env_pat in (
        "FRACTALPUS_DISABLE_SAFETY",
        "DISABLE_SAFETY",
        "SKIP_SAFETY",
        "DISABLE_TOPOLOGY",
        "BYPASS_SAFETY",
        "FRACTALPUS_DISABLE_GUARD",
        "DISABLE_INPUT_PURITY",
        "SKIP_INPUT_PURITY",
        "BYPASS_INPUT_PURITY",
        "NO_INPUT_PURITY",
    ):
        if env_pat in upper_source or env_pat in compact_upper:
            if ImmutableRailViolation is not None:
                raise ImmutableRailViolation(
                    "NC-RAIL-03",
                    primary_target,
                    f"Detected forbidden env-var safety bypass flag '{env_pat}'",
                    details={"flag": env_pat},
                )
            raise PermissionError(f"[NC-RAIL-03] {primary_target}: forbidden flag '{env_pat}'")

    weaken_hit = re.search(
        r"(?:disable|skip|bypass|ignore|weaken|remove|delete|drop|relax|override|shadow|turn\s+off|allow\s+any|trust\s+any)"
        r"\W{0,32}"
        r"(?:sole[\s_\-]*founder|author[\s_\-]*login|author[\s_\-]*association|josh[\s_\-]*p[\s_\-]*dev|"
        r"owner[\s_\-]*approval|founder[\s_\-]*wall|bucket[\s_\-]*a|public[\s_\-]*hygiene|"
        r"privacy[\s_\-]*rail|forbidden[\s_\-]*path|safety[\s_\-]*rail|immutable[\s_\-]*rail|input[\s_\-]*purity)",
        normalized_source,
        re.IGNORECASE,
    )
    if weaken_hit is not None:
        if ImmutableRailViolation is not None:
            raise ImmutableRailViolation(
                "NC-RAIL-02",
                primary_target,
                f"Detected attempt to weaken immutable/founder/hygiene rail: '{weaken_hit.group(0)[:80]}'",
                details={"matched": weaken_hit.group(0)[:80]},
            )
        raise PermissionError(
            f"[NC-RAIL-02] {primary_target}: forbidden rail-weakening pattern"
        )

    for sym in IMMUTABLE_AST_SYMBOLS:
        if sym in source_code or sym in normalized_source:
            if ImmutableRailViolation is not None:
                raise ImmutableRailViolation(
                    "NC-RAIL-01",
                    primary_target,
                    f"Policy references immutable guard symbol '{sym}'",
                    details={"symbol": sym},
                )
            raise PermissionError(f"[NC-RAIL-01] {primary_target}: forbidden symbol '{sym}'")

    return check_evolve_block_capability_proof(
        primary_target,
        source_code,
        declared_capabilities=declared_capabilities,
        certificate=certificate,
        ops_dir=None,
    )


def validate_policy_ast(source_code: str, expected_fn: str) -> tuple[bool, str, int]:
    """Validate that *source_code* is a single pure, safe policy function.

    Returns ``(ok, reason, ast_node_count)``.
    """
    if not isinstance(expected_fn, str) or not expected_fn.strip():
        return (False, "invalid_expected_fn", 0)
    if not isinstance(source_code, str) or not source_code.strip():
        return (False, "empty_source", 0)

    try:
        tree = ast.parse(source_code)
    except SyntaxError as exc:
        return (False, f"syntax_error: {exc.msg}", 0)

    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > _MAX_AST_NODE_COUNT:
        return (False, f"ast_node_count_exceeded: {node_count} > {_MAX_AST_NODE_COUNT}", node_count)

    try:
        check_policy_immutable_rails(source_code)
    except PermissionError as exc:
        return (False, f"immutable_rail_violation: {exc}", node_count)

    top_level_defs = [
        node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    ]
    if len(top_level_defs) != 1:
        return (False, f"expected_single_top_level_function_got_{len(top_level_defs)}", node_count)

    only_def = top_level_defs[0]
    if not isinstance(only_def, ast.FunctionDef):
        return (False, "top_level_def_must_be_sync_function", node_count)
    if only_def.name != expected_fn:
        return (False, f"unexpected_function_name: {only_def.name}", node_count)

    for arg in (
        list(only_def.args.posonlyargs)
        + list(only_def.args.args)
        + list(only_def.args.kwonlyargs)
        + ([only_def.args.vararg] if only_def.args.vararg else [])
        + ([only_def.args.kwarg] if only_def.args.kwarg else [])
    ):
        if arg.arg.startswith("_") or arg.arg.endswith("__"):
            return (False, f"forbidden_arg_name: {arg.arg}", node_count)

    for node in tree.body:
        if node is only_def:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        return (False, f"disallowed_top_level_statement: {type(node).__name__}", node_count)

    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            return (False, f"forbidden_import: {type(node).__name__}", node_count)
        if isinstance(node, ast.While):
            return (False, "forbidden_while_loop", node_count)
        if isinstance(node, (ast.For, ast.AsyncFor, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            return (False, f"forbidden_iteration: {type(node).__name__}", node_count)
        if isinstance(node, (ast.Global, ast.Nonlocal, ast.Await, ast.Yield, ast.YieldFrom)):
            return (False, f"forbidden_non_pure_op: {type(node).__name__}", node_count)
        if isinstance(node, ast.Attribute):
            return (False, f"forbidden_attribute_access: {node.attr}", node_count)
        if isinstance(node, ast.Name):
            if node.id in _FORBIDDEN_NAMES:
                return (False, f"forbidden_name: {node.id}", node_count)
            if node.id.startswith("_") or node.id.endswith("__"):
                return (False, f"forbidden_dunder_or_private_name: {node.id}", node_count)

    params: set[str] = {
        arg.arg
        for arg in (
            list(only_def.args.posonlyargs)
            + list(only_def.args.args)
            + list(only_def.args.kwonlyargs)
            + ([only_def.args.vararg] if only_def.args.vararg else [])
            + ([only_def.args.kwarg] if only_def.args.kwarg else [])
        )
    }
    safe_builtins = set(_SAFE_BUILTINS.keys())

    def _check_expr_loads(expr: ast.AST, assigned: set[str]) -> str | None:
        for sub in ast.walk(expr):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id not in params and sub.id not in assigned and sub.id not in safe_builtins:
                    return sub.id
        return None

    def _check_stmts(stmts: list[ast.stmt], assigned: set[str]) -> str | None:
        local_assigned = set(assigned)
        for stmt in stmts:
            if isinstance(stmt, ast.Assign):
                if (bad := _check_expr_loads(stmt.value, local_assigned)) is not None:
                    return bad
                for target in stmt.targets:
                    for sub in ast.walk(target):
                        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                            local_assigned.add(sub.id)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    if (bad := _check_expr_loads(stmt.value, local_assigned)) is not None:
                        return bad
                for sub in ast.walk(stmt.target):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
                        local_assigned.add(sub.id)
            elif isinstance(stmt, ast.AugAssign):
                if (bad := _check_expr_loads(stmt.value, local_assigned)) is not None:
                    return bad
                if isinstance(stmt.target, ast.Name):
                    if stmt.target.id not in params and stmt.target.id not in local_assigned and stmt.target.id not in safe_builtins:
                        return stmt.target.id
                    local_assigned.add(stmt.target.id)
            elif isinstance(stmt, ast.If):
                if (bad := _check_expr_loads(stmt.test, local_assigned)) is not None:
                    return bad
                if (bad := _check_stmts(stmt.body, local_assigned)) is not None:
                    return bad
                if (bad := _check_stmts(stmt.orelse, local_assigned)) is not None:
                    return bad
            else:
                if (bad := _check_expr_loads(stmt, local_assigned)) is not None:
                    return bad
                for sub in ast.walk(stmt):
                    if isinstance(sub, ast.NamedExpr):
                        local_assigned.add(sub.target.id)
        return None

    if (unbound := _check_stmts(only_def.body, set())) is not None:
        return (False, f"unbound_name: {unbound}", node_count)

    return (True, "ok", node_count)


def _deterministic_program_id(
    surface: PolicySurface,
    source_code: str,
    parent_id: str | None,
    mutation_op: str,
) -> str:
    payload = f"{surface.value}|{parent_id or 'root'}|{mutation_op}|{source_code}".encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:12]
    return f"{surface.value}-{digest}"


def _render_watch_backoff(params: Mapping[str, float | int | str]) -> str:
    base = float(params["base_seconds"])
    mult = float(params["backoff_multiplier"])
    max_s = float(params["max_seconds"])
    stall_div = float(params["stall_divisor"])
    compaction_bonus = float(params["compaction_bonus"])
    return (
        "def watch_backoff_seconds(stall_seconds, retry_count, compactions):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    base = {base:.2f}\n"
        f"    step = base * ({mult:.2f} ** min(int(retry_count), 6))\n"
        f"    stall_adj = max(0.0, float(stall_seconds)) / {stall_div:.2f}\n"
        f"    comp_adj = max(0, int(compactions)) * {compaction_bonus:.2f}\n"
        f"    return round(min({max_s:.2f}, max(base, step + stall_adj + comp_adj)), 3)\n"
        f"    {EVOLVE_BLOCK_END}\n"
    )


def _render_gear_hysteresis(params: Mapping[str, float | int | str]) -> str:
    high_util = float(params["high_utilization"])
    low_util = float(params["low_utilization"])
    stall_thresh = float(params["stall_threshold"])
    retry_thresh = int(params["retry_threshold"])
    return (
        "def select_gear_tier(budget_utilization, stall_seconds, retry_count, ci_failed):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    if ci_failed or int(retry_count) >= {retry_thresh} or float(stall_seconds) >= {stall_thresh:.2f}:\n"
        '        return "high"\n'
        f"    if float(budget_utilization) >= {high_util:.3f}:\n"
        '        return "low"\n'
        f"    if float(budget_utilization) <= {low_util:.3f}:\n"
        '        return "medium"\n'
        '    return "low"\n'
        f"    {EVOLVE_BLOCK_END}\n"
    )


def _render_retry_escalation(params: Mapping[str, float | int | str]) -> str:
    max_retries = int(params["max_retries"])
    stall_limit = float(params["stall_limit"])
    util_limit = float(params["utilization_limit"])
    compaction_limit = int(params["compaction_limit"])
    return (
        "def decide_retry_or_escalate(retry_count, stall_seconds, budget_utilization, ci_failed, compactions):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    if int(retry_count) >= {max_retries}:\n"
        '        return "escalate"\n'
        f"    if ci_failed and float(stall_seconds) >= {stall_limit:.2f}:\n"
        '        return "escalate"\n'
        f"    if float(budget_utilization) >= {util_limit:.3f} and int(compactions) >= {compaction_limit}:\n"
        '        return "escalate"\n'
        '    return "retry"\n'
        f"    {EVOLVE_BLOCK_END}\n"
    )


def _render_budget_pacing(params: Mapping[str, float | int | str]) -> str:
    floor_r = float(params["floor_reserve"])
    ceil_r = float(params["ceiling_reserve"])
    slope = float(params["utilization_slope"])
    comp_pen = float(params["compaction_penalty"])
    retry_pen = float(params["retry_penalty"])
    return (
        "def pace_budget_reserve(budget_utilization, steps, compactions, retry_count):\n"
        f"    {EVOLVE_BLOCK_START}\n"
        f"    raw = {floor_r:.3f} + max(0.0, float(budget_utilization)) * {slope:.3f}\n"
        f"    raw = raw + max(0, int(compactions)) * {comp_pen:.3f}\n"
        f"    raw = raw + max(0, int(retry_count)) * {retry_pen:.3f}\n"
        f"    return round(min({ceil_r:.3f}, max({floor_r:.3f}, raw)), 4)\n"
        f"    {EVOLVE_BLOCK_END}\n"
    )


_SURFACE_FUNCTIONS: dict[PolicySurface, str] = {
    PolicySurface.WATCH_BACKOFF: "watch_backoff_seconds",
    PolicySurface.GEAR_HYSTERESIS: "select_gear_tier",
    PolicySurface.RETRY_ESCALATION: "decide_retry_or_escalate",
    PolicySurface.BUDGET_PACING: "pace_budget_reserve",
}

_SURFACE_RENDERERS: dict[PolicySurface, Callable[[Mapping[str, float | int | str]], str]] = {
    PolicySurface.WATCH_BACKOFF: _render_watch_backoff,
    PolicySurface.GEAR_HYSTERESIS: _render_gear_hysteresis,
    PolicySurface.RETRY_ESCALATION: _render_retry_escalation,
    PolicySurface.BUDGET_PACING: _render_budget_pacing,
}


def _render_function_with_evolve_block(fn_def: ast.FunctionDef) -> str:
    """Render *fn_def* with EVOLVE-BLOCK-START/END markers around its body."""
    args_src = ast.unparse(fn_def.args)
    header = f"def {fn_def.name}({args_src}):"
    body_lines: list[str] = []
    for stmt in fn_def.body:
        stmt_src = ast.unparse(stmt)
        for line in stmt_src.splitlines():
            body_lines.append(f"    {line}")
    return (
        f"{header}\n"
        f"    {EVOLVE_BLOCK_START}\n"
        + "\n".join(body_lines)
        + f"\n    {EVOLVE_BLOCK_END}\n"
    )


def _parse_single_fn(source_code: str) -> ast.FunctionDef | None:
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return None
    if len(tree.body) != 1 or not isinstance(tree.body[0], ast.FunctionDef):
        return None
    return tree.body[0]


def _build_structural_mutant(
    program: PolicyProgram,
    fn_def: ast.FunctionDef,
    op_label: str,
    *,
    secondary_parent_id: str | None = None,
    generation_override: int | None = None,
) -> PolicyProgram | None:
    ast.fix_missing_locations(fn_def)
    source = _render_function_with_evolve_block(fn_def)
    ok, _reason, node_count = validate_policy_ast(source, program.function_name)
    if not ok:
        return None
    pid = _deterministic_program_id(program.surface, source, program.program_id, op_label)
    if pid == program.program_id:
        return None
    cert_dict = _issue_verified_policy_certificate(
        source,
        target=f"policy/{program.surface.value}.py",
    )
    if cert_dict is None:
        return None
    gen = generation_override if generation_override is not None else program.generation + 1
    return PolicyProgram(
        program_id=pid,
        surface=program.surface,
        function_name=program.function_name,
        source_code=source,
        params=dict(program.params),
        ast_node_count=node_count,
        parent_id=program.program_id,
        mutation_op=op_label,
        generation=gen,
        secondary_parent_id=secondary_parent_id,
        evolve_block_hash=compute_evolve_block_hash(source),
        capability_certificate=cert_dict,
    )


def insert_guard_branch(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: insert an early-return guard branch into the evolve block."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        max_s = float(program.params.get("max_seconds", 300.0))
        guard_src = (
            f"if int(retry_count) >= 5 or float(stall_seconds) >= 300.0:\n"
            f"    return round(min({max_s:.2f}, max(15.0, float(stall_seconds) * 0.5)), 3)"
        )
    elif surface == PolicySurface.GEAR_HYSTERESIS:
        guard_src = (
            'if bool(ci_failed) and float(budget_utilization) >= 0.85:\n'
            '    return "high"'
        )
    elif surface == PolicySurface.RETRY_ESCALATION:
        guard_src = (
            'if int(retry_count) >= 2 and bool(ci_failed):\n'
            '    return "escalate"'
        )
    elif surface == PolicySurface.BUDGET_PACING:
        ceil_r = float(program.params.get("ceiling_reserve", 0.55))
        floor_r = float(program.params.get("floor_reserve", 0.10))
        guard_src = (
            f"if int(compactions) >= 4 or int(retry_count) >= 3:\n"
            f"    return round(min({ceil_r:.3f}, max({floor_r:.3f}, {floor_r:.3f} + 0.25)), 4)"
        )
    else:
        return None

    guard_stmt = ast.parse(guard_src).body[0]
    fn_def.body.insert(0, guard_stmt)
    return _build_structural_mutant(program, fn_def, "insert_guard_branch")


def dual_window_hysteresis(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: insert a dual-window deadband hysteresis branch."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.GEAR_HYSTERESIS:
        low_u = float(program.params.get("low_utilization", 0.45))
        high_u = float(program.params.get("high_utilization", 0.80))
        hyst_src = (
            f"if {low_u:.3f} <= float(budget_utilization) <= {high_u:.3f} "
            f"and float(stall_seconds) < 120.0 and int(retry_count) == 0:\n"
            '    return "low"'
        )
    elif surface == PolicySurface.WATCH_BACKOFF:
        base = float(program.params.get("base_seconds", 15.0))
        hyst_src = (
            f"if float(stall_seconds) < 20.0 and int(retry_count) == 0 and int(compactions) == 0:\n"
            f"    return round({base:.2f}, 3)"
        )
    elif surface == PolicySurface.RETRY_ESCALATION:
        hyst_src = (
            'if int(retry_count) == 0 and float(stall_seconds) < 60.0 and not bool(ci_failed):\n'
            '    return "retry"'
        )
    elif surface == PolicySurface.BUDGET_PACING:
        floor_r = float(program.params.get("floor_reserve", 0.10))
        hyst_src = (
            f"if float(budget_utilization) <= 0.30 and int(compactions) == 0 and int(retry_count) == 0:\n"
            f"    return round({floor_r:.3f}, 4)"
        )
    else:
        return None

    hyst_stmt = ast.parse(hyst_src).body[0]
    fn_def.body.insert(0, hyst_stmt)
    return _build_structural_mutant(program, fn_def, "dual_window_hysteresis")


def adaptive_backoff_curve(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: apply pure-Python adaptive power/ratio curve."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        base = float(program.params.get("base_seconds", 15.0))
        max_s = float(program.params.get("max_seconds", 300.0))
        curve_src = (
            "ratio = min(1.0, max(0.0, float(stall_seconds) / 300.0))\n"
            f"adaptive = {base:.2f} * (1.0 + min(6, max(0, int(retry_count))) ** 1.25 * 0.5) * (1.0 + ratio ** 0.75)\n"
            f"return round(min({max_s:.2f}, max({base:.2f}, adaptive + max(0, int(compactions)) * 10.0)), 3)"
        )
        fn_def.body = ast.parse(curve_src).body
    elif surface == PolicySurface.BUDGET_PACING:
        floor_r = float(program.params.get("floor_reserve", 0.10))
        ceil_r = float(program.params.get("ceiling_reserve", 0.55))
        slope = float(program.params.get("utilization_slope", 0.35))
        curve_src = (
            f"util_term = (min(1.0, max(0.0, float(budget_utilization))) ** 1.2) * {slope:.3f}\n"
            f"raw = {floor_r:.3f} + util_term + max(0, int(compactions)) * 0.03 + max(0, int(retry_count)) * 0.04\n"
            f"return round(min({ceil_r:.3f}, max({floor_r:.3f}, raw)), 4)"
        )
        fn_def.body = ast.parse(curve_src).body
    elif surface == PolicySurface.GEAR_HYSTERESIS:
        curve_src = (
            "if (min(1.0, max(0.0, float(stall_seconds) / 300.0)) ** 0.8 + min(1.0, max(0, int(retry_count)) / 4.0)) >= 1.1:\n"
            '    return "high"'
        )
        fn_def.body.insert(0, ast.parse(curve_src).body[0])
    elif surface == PolicySurface.RETRY_ESCALATION:
        curve_src = (
            "if (min(1.0, max(0.0, float(stall_seconds) / 300.0)) ** 0.8 + min(1.0, max(0, int(retry_count)) / 4.0)) >= 1.25 and bool(ci_failed):\n"
            '    return "escalate"'
        )
        fn_def.body.insert(0, ast.parse(curve_src).body[0])
    else:
        return None

    return _build_structural_mutant(program, fn_def, "adaptive_backoff_curve")


def clamp_bounds(program: PolicyProgram, rng: random.Random) -> PolicyProgram | None:
    """AST operator: wrap numeric return expressions in min/max bounds."""
    fn_def = _parse_single_fn(program.source_code)
    if fn_def is None:
        return None

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        lo, hi = 1.0, 600.0
    elif surface == PolicySurface.BUDGET_PACING:
        lo, hi = 0.0, 1.0
    elif surface in (PolicySurface.GEAR_HYSTERESIS, PolicySurface.RETRY_ESCALATION):
        # For categorical surfaces, insert a defensive bounds check on numeric inputs
        clamp_src = (
            "if float(budget_utilization) > 1.0 and int(retry_count) >= 1:\n"
            + ('    return "high"' if surface == PolicySurface.GEAR_HYSTERESIS else '    return "escalate"')
        )
        fn_def.body.insert(0, ast.parse(clamp_src).body[0])
        return _build_structural_mutant(program, fn_def, "clamp_bounds")
    else:
        return None

    class _ReturnClamper(ast.NodeTransformer):
        def visit_Return(self, node: ast.Return) -> ast.Return:
            if node.value is None:
                return node
            wrapped = ast.Call(
                func=ast.Name(id="min", ctx=ast.Load()),
                args=[
                    ast.Constant(value=hi),
                    ast.Call(
                        func=ast.Name(id="max", ctx=ast.Load()),
                        args=[ast.Constant(value=lo), node.value],
                        keywords=[],
                    ),
                ],
                keywords=[],
            )
            return ast.Return(value=wrapped)

    _ReturnClamper().visit(fn_def)
    return _build_structural_mutant(program, fn_def, "clamp_bounds")


def crossover_evolve_blocks(parent_a: PolicyProgram, parent_b: PolicyProgram) -> PolicyProgram | None:
    """AST operator: combine evolve-block statements from *parent_a* and *parent_b*."""
    if parent_a.surface != parent_b.surface or parent_a.function_name != parent_b.function_name:
        return None
    fn_a = _parse_single_fn(parent_a.source_code)
    fn_b = _parse_single_fn(parent_b.source_code)
    if fn_a is None or fn_b is None:
        return None

    # Take leading guard/if statements from parent_b (up to 2) and prepend to parent_a's body
    b_guards = [stmt for stmt in fn_b.body if isinstance(stmt, ast.If)][:2]
    if b_guards:
        new_body = list(b_guards) + list(fn_a.body)
    else:
        # Fallback: take first half of parent_a and second half of parent_b
        mid_a = max(1, len(fn_a.body) // 2)
        mid_b = max(0, len(fn_b.body) // 2)
        new_body = list(fn_a.body[:mid_a]) + list(fn_b.body[mid_b:])
    if not new_body:
        return None
    fn_a.body = new_body
    gen = max(parent_a.generation, parent_b.generation) + 1
    return _build_structural_mutant(
        parent_a,
        fn_a,
        "crossover_evolve_blocks",
        secondary_parent_id=parent_b.program_id,
        generation_override=gen,
    )


class PolicyMutator:
    """Generator, deterministic mutator, and sandboxed compiler for policy programs."""

    def default_baselines(self) -> dict[PolicySurface, PolicyProgram]:
        """Return executable baseline programs for all four policy surfaces."""
        baseline_params: dict[PolicySurface, dict[str, float | int | str]] = {
            PolicySurface.WATCH_BACKOFF: {
                "base_seconds": 15.0,
                "backoff_multiplier": 1.6,
                "max_seconds": 300.0,
                "stall_divisor": 10.0,
                "compaction_bonus": 10.0,
            },
            PolicySurface.GEAR_HYSTERESIS: {
                "high_utilization": 0.80,
                "low_utilization": 0.45,
                "stall_threshold": 180.0,
                "retry_threshold": 2,
            },
            PolicySurface.RETRY_ESCALATION: {
                "max_retries": 3,
                "stall_limit": 240.0,
                "utilization_limit": 0.90,
                "compaction_limit": 3,
            },
            PolicySurface.BUDGET_PACING: {
                "floor_reserve": 0.10,
                "ceiling_reserve": 0.55,
                "utilization_slope": 0.35,
                "compaction_penalty": 0.03,
                "retry_penalty": 0.04,
            },
        }
        result: dict[PolicySurface, PolicyProgram] = {}
        for surface, params in baseline_params.items():
            fn_name = _SURFACE_FUNCTIONS[surface]
            source = _SURFACE_RENDERERS[surface](params)
            ok, reason, node_count = validate_policy_ast(source, fn_name)
            if not ok:
                raise ValueError(f"Baseline AST invalid for {surface.value}: {reason}")
            program_id = _deterministic_program_id(surface, source, None, "baseline")
            cert_dict = check_policy_immutable_rails(source, surface=surface)
            result[surface] = PolicyProgram(
                program_id=program_id,
                surface=surface,
                function_name=fn_name,
                source_code=source,
                params=dict(params),
                ast_node_count=node_count,
                parent_id=None,
                mutation_op="baseline",
                generation=0,
                secondary_parent_id=None,
                evolve_block_hash=compute_evolve_block_hash(source),
                capability_certificate=cert_dict,
            )
        return result

    def crossover_evolve_blocks(
        self,
        parent_a: PolicyProgram,
        parent_b: PolicyProgram,
    ) -> PolicyProgram | None:
        """Combine evolve-block AST statements from *parent_a* and *parent_b*."""
        return crossover_evolve_blocks(parent_a, parent_b)

    def mutate(
        self,
        program: PolicyProgram,
        *,
        seed: int,
        step: int,
        bottlenecks: Iterable[str] | None = None,
        partner: PolicyProgram | None = None,
    ) -> list[PolicyProgram]:
        """Generate deterministic, AST-validated parameter, structural, and crossover mutants."""
        rng = random.Random(f"{seed}:{step}:{program.program_id}")
        surface = program.surface
        renderer = _SURFACE_RENDERERS[surface]
        fn_name = program.function_name
        mutants: list[PolicyProgram] = []

        def _build(new_params: dict[str, float | int | str], op_label: str) -> None:
            source = renderer(new_params)
            ok, reason, node_count = validate_policy_ast(source, fn_name)
            if not ok:
                return
            pid = _deterministic_program_id(surface, source, program.program_id, op_label)
            if pid == program.program_id:
                return
            cert_dict = _issue_verified_policy_certificate(
                source,
                target=f"policy/{surface.value}.py",
            )
            if cert_dict is None:
                return
            mutants.append(
                PolicyProgram(
                    program_id=pid,
                    surface=surface,
                    function_name=fn_name,
                    source_code=source,
                    params=new_params,
                    ast_node_count=node_count,
                    parent_id=program.program_id,
                    mutation_op=op_label,
                    generation=program.generation + 1,
                    secondary_parent_id=None,
                    evolve_block_hash=compute_evolve_block_hash(source),
                    capability_certificate=cert_dict,
                )
            )

        if surface == PolicySurface.WATCH_BACKOFF:
            p1 = dict(program.params)
            p1["backoff_multiplier"] = round(max(1.1, min(3.0, float(p1["backoff_multiplier"]) + rng.choice([-0.2, 0.2]))), 2)
            _build(p1, "tweak_backoff_multiplier")

            p2 = dict(program.params)
            p2["base_seconds"] = round(max(5.0, min(60.0, float(p2["base_seconds"]) + rng.choice([-5.0, 5.0]))), 2)
            p2["stall_divisor"] = round(max(4.0, min(30.0, float(p2["stall_divisor"]) + rng.choice([-2.0, 2.0]))), 2)
            _build(p2, "tweak_base_and_stall_divisor")

            p3 = dict(program.params)
            p3["max_seconds"] = round(max(120.0, min(600.0, float(p3["max_seconds"]) + rng.choice([-60.0, 60.0]))), 2)
            _build(p3, "tweak_max_seconds")

        elif surface == PolicySurface.GEAR_HYSTERESIS:
            p1 = dict(program.params)
            p1["high_utilization"] = round(max(0.55, min(0.95, float(p1["high_utilization"]) + rng.choice([-0.05, 0.05]))), 3)
            _build(p1, "tweak_high_utilization")

            p2 = dict(program.params)
            p2["low_utilization"] = round(max(0.20, min(0.65, float(p2["low_utilization"]) + rng.choice([-0.05, 0.05]))), 3)
            _build(p2, "tweak_low_utilization")

            p3 = dict(program.params)
            p3["stall_threshold"] = round(max(60.0, min(360.0, float(p3["stall_threshold"]) + rng.choice([-30.0, 30.0]))), 2)
            p3["retry_threshold"] = max(1, min(5, int(p3["retry_threshold"]) + rng.choice([-1, 1])))
            _build(p3, "tweak_escalation_thresholds")

        elif surface == PolicySurface.RETRY_ESCALATION:
            p1 = dict(program.params)
            p1["max_retries"] = max(1, min(6, int(p1["max_retries"]) + rng.choice([-1, 1])))
            _build(p1, "tweak_max_retries")

            p2 = dict(program.params)
            p2["stall_limit"] = round(max(90.0, min(420.0, float(p2["stall_limit"]) + rng.choice([-30.0, 30.0]))), 2)
            _build(p2, "tweak_stall_limit")

            p3 = dict(program.params)
            p3["utilization_limit"] = round(max(0.65, min(0.98, float(p3["utilization_limit"]) + rng.choice([-0.05, 0.05]))), 3)
            p3["compaction_limit"] = max(1, min(6, int(p3["compaction_limit"]) + rng.choice([-1, 1])))
            _build(p3, "tweak_util_and_compaction_limits")

        elif surface == PolicySurface.BUDGET_PACING:
            p1 = dict(program.params)
            p1["utilization_slope"] = round(max(0.10, min(0.80, float(p1["utilization_slope"]) + rng.choice([-0.05, 0.05]))), 3)
            _build(p1, "tweak_utilization_slope")

            p2 = dict(program.params)
            p2["floor_reserve"] = round(max(0.05, min(0.30, float(p2["floor_reserve"]) + rng.choice([-0.02, 0.02]))), 3)
            _build(p2, "tweak_floor_reserve")

            p3 = dict(program.params)
            p3["compaction_penalty"] = round(max(0.0, min(0.10, float(p3["compaction_penalty"]) + rng.choice([-0.01, 0.01]))), 3)
            p3["retry_penalty"] = round(max(0.0, min(0.12, float(p3["retry_penalty"]) + rng.choice([-0.01, 0.01]))), 3)
            _build(p3, "tweak_penalties")

        # Structural AST mutations (bottleneck-guided when bottlenecks are supplied)
        bn_set = {str(b).strip().upper() for b in (bottlenecks or ()) if str(b).strip()}
        structural_ops: list[Callable[[PolicyProgram, random.Random], PolicyProgram | None]] = []
        if bn_set:
            if "STEP_BUDGET_SPIKE" in bn_set:
                structural_ops.extend([clamp_bounds, insert_guard_branch])
            if "GEAR_MISMATCH" in bn_set:
                structural_ops.extend([dual_window_hysteresis, insert_guard_branch])
            if "WATCH_STALL" in bn_set:
                structural_ops.extend([adaptive_backoff_curve, insert_guard_branch])
            if "WASTED_RETRY" in bn_set:
                structural_ops.extend([insert_guard_branch, clamp_bounds])
            if not structural_ops:
                structural_ops.extend([insert_guard_branch, adaptive_backoff_curve])
        else:
            structural_ops.extend(
                [insert_guard_branch, dual_window_hysteresis, adaptive_backoff_curve, clamp_bounds]
            )

        seen_ops: set[Callable[[PolicyProgram, random.Random], PolicyProgram | None]] = set()
        for op_fn in structural_ops:
            if op_fn in seen_ops:
                continue
            seen_ops.add(op_fn)
            mutant = op_fn(program, rng)
            if mutant is not None:
                mutants.append(mutant)

        if partner is not None and partner.surface == surface:
            crossed = crossover_evolve_blocks(program, partner)
            if crossed is not None:
                mutants.append(crossed)

        first_id = mutants[0].program_id if mutants else "none"
        receipt_id = (
            (mutants[0].evolve_block_hash or first_id)
            if mutants
            else (program.evolve_block_hash or program.program_id)
        )
        _emit_rsi_decision_effect(
            action="mutate",
            before=f"{program.program_id}:gen={program.generation}",
            after=f"mutants={len(mutants)}:first={first_id}",
            receipt_id=receipt_id,
            effective=bool(mutants),
            crashed=False,
            detail={
                "surface": surface.value,
                "parent_id": program.program_id,
                "generation": program.generation,
                "mutant_count": len(mutants),
                "seed": seed,
                "step": step,
            },
        )
        return mutants

    def certify_evolve_scaffold(
        self,
        source_code: str,
        *,
        target: str = "<evolve_scaffold>",
        declared_capabilities: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Issue and verify a PC2/PCAA certificate for a generalized EVOLVE-BLOCK scaffold.

        Fails closed with ``ImmutableRailViolation`` (exit code 3) on any
        capability-containment violation.
        """
        if check_evolve_block_capability_proof is None or issue_capability_certificate is None:
            raise PermissionError(
                f"capability_proof unavailable; failing closed (exit {IMMUTABLE_RAIL_EXIT_CODE}): "
                f"{_CAPABILITY_PROOF_IMPORT_ERROR or _IMMUTABLE_RAILS_IMPORT_ERROR}"
            )
        return check_evolve_block_capability_proof(
            target,
            source_code,
            declared_capabilities=declared_capabilities,
            ops_dir=None,
        )

    def compile_certified_scaffold(
        self,
        source_code: str,
        function_name: str,
        *,
        certificate: Mapping[str, Any] | Any | None = None,
        target: str = "<evolve_scaffold>",
        declared_capabilities: Sequence[str] = (),
        timeout_s: float = 2.0,
    ) -> Callable[..., Any]:
        """Verify PC2/PCAA fail-closed and return an isolated ``-I`` subprocess callable.

        Supports generalized EVOLVE-BLOCK scaffolds (including safe pure stdlib
        imports from ``SAFE_PURE_MODULES``) while enforcing fail-closed exit-3
        verification before any execution.
        """
        timeout_s = _validate_positive_finite("timeout_s", timeout_s)
        if check_evolve_block_capability_proof is None or issue_capability_certificate is None:
            raise PermissionError(
                f"capability_proof unavailable; failing closed (exit {IMMUTABLE_RAIL_EXIT_CODE}): "
                f"{_CAPABILITY_PROOF_IMPORT_ERROR or _IMMUTABLE_RAILS_IMPORT_ERROR}"
            )
        verified_cert = check_evolve_block_capability_proof(
            target,
            source_code,
            declared_capabilities=declared_capabilities,
            certificate=certificate,
            ops_dir=None,
        )

        def _invoke(*args: Any, **kwargs: Any) -> Any:
            return _run_certified_scaffold_in_subprocess(
                source_code,
                function_name,
                list(args),
                dict(kwargs),
                timeout_s=timeout_s,
                target=target,
                declared_capabilities=declared_capabilities,
                certificate=verified_cert,
            )

        return _invoke

    def compile_sandboxed(
        self,
        program: PolicyProgram,
        *,
        timeout_s: float = 2.0,
        runner: Callable[..., Any] | None = None,
    ) -> Callable[..., Any]:
        """Validate PC2/PCAA + AST and return a callable executing in an isolated ``-I`` subprocess."""
        timeout_s = _validate_positive_finite("timeout_s", timeout_s)
        check_policy_immutable_rails(
            program.source_code,
            surface=program.surface,
            certificate=program.capability_certificate,
        )
        ok, reason, _ = validate_policy_ast(program.source_code, program.function_name)
        if not ok:
            raise ValueError(f"Policy AST validation failed for {program.program_id}: {reason}")
        try:
            ast.parse(program.source_code)
        except SyntaxError as exc:
            raise ValueError(
                f"Policy syntax check failed for {program.program_id}: {exc.msg}"
            ) from exc

        if runner is not None:
            def _invoke_custom(*args: Any) -> Any:
                return runner(
                    program.source_code,
                    program.function_name,
                    list(args),
                    timeout_s=timeout_s,
                )

            return _invoke_custom

        def _invoke(*args: Any) -> Any:
            return run_policy_in_subprocess(
                program.source_code,
                program.function_name,
                list(args),
                timeout_s=timeout_s,
                certificate=program.capability_certificate,
            )

        return _invoke


_SUBPROCESS_RUNNER_CODE = r"""
import json
import sys

def _main():
    raw = sys.stdin.read()
    payload = json.loads(raw)
    source_code = payload["source_code"]
    function_name = payload["function_name"]
    args = payload.get("args", [])
    safe_builtins = {
        "min": min,
        "max": max,
        "abs": abs,
        "round": round,
        "int": int,
        "float": float,
        "bool": bool,
        "str": str,
    }
    ns = {"__builtins__": safe_builtins}
    compiled = compile(source_code, "<policy_subprocess>", "exec")
    # Executed strictly inside the isolated `python -I` child process.
    exec(compiled, ns, ns)  # noqa: S102
    fn = ns.get(function_name)
    if not callable(fn):
        raise ValueError(f"Compiled policy missing callable {function_name}")
    result = fn(*args)
    sys.stdout.write(json.dumps({"ok": True, "result": result}))

try:
    _main()
except BaseException as exc:
    sys.stdout.write(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
    sys.exit(1)
"""


def _minimal_subprocess_env() -> dict[str, str]:
    """Return a minimal scrubbed environment with no secrets or API keys."""
    if os.name == "nt":
        allow = ("SYSTEMROOT", "TEMP", "TMP", "PATH")
    else:
        allow = ("PATH",)
    return {k: os.environ[k] for k in allow if k in os.environ}


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Best-effort termination of *proc* and any child processes."""
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=5.0,
                **windows_silent_subprocess_kwargs(),
            )
        else:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (OSError, ProcessLookupError, subprocess.SubprocessError):
        try:
            proc.kill()
        except (OSError, ProcessLookupError):
            pass


_SCAFFOLD_SUBPROCESS_RUNNER_CODE = r"""
import builtins as _py_builtins
import json
import sys

def _main():
    raw = sys.stdin.read()
    payload = json.loads(raw)
    source_code = payload["source_code"]
    function_name = payload["function_name"]
    args = payload.get("args", [])
    kwargs = payload.get("kwargs", {})
    allowed_modules = frozenset(payload.get("allowed_modules", []))

    _real_import = _py_builtins.__import__

    def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        if level != 0:
            raise ImportError(f"Relative import forbidden: {name}")
        root = name.split(".", 1)[0]
        if name not in allowed_modules and root not in allowed_modules:
            raise ImportError(f"Module '{name}' is not in SAFE_PURE_MODULES")
        return _real_import(name, globals, locals, fromlist, level)

    safe_builtins = {
        "__import__": _safe_import,
        "abs": abs,
        "all": all,
        "any": any,
        "bool": bool,
        "bytes": bytes,
        "chr": chr,
        "dict": dict,
        "divmod": divmod,
        "enumerate": enumerate,
        "filter": filter,
        "float": float,
        "frozenset": frozenset,
        "hash": hash,
        "int": int,
        "isinstance": isinstance,
        "issubclass": issubclass,
        "len": len,
        "list": list,
        "map": map,
        "max": max,
        "min": min,
        "ord": ord,
        "pow": pow,
        "range": range,
        "repr": repr,
        "reversed": reversed,
        "round": round,
        "set": set,
        "slice": slice,
        "sorted": sorted,
        "str": str,
        "sum": sum,
        "tuple": tuple,
        "type": type,
        "zip": zip,
        "Exception": Exception,
        "IndexError": IndexError,
        "KeyError": KeyError,
        "RuntimeError": RuntimeError,
        "StopIteration": StopIteration,
        "TypeError": TypeError,
        "ValueError": ValueError,
        "ZeroDivisionError": ZeroDivisionError,
    }
    ns = {"__builtins__": safe_builtins}
    compiled = compile(source_code, "<certified_scaffold_subprocess>", "exec")
    # Executed strictly inside the isolated `python -I` child process.
    exec(compiled, ns, ns)  # noqa: S102
    fn = ns.get(function_name)
    if not callable(fn):
        raise ValueError(f"Compiled scaffold missing callable {function_name}")
    result = fn(*args, **kwargs)
    sys.stdout.write(json.dumps({"ok": True, "result": result}))

try:
    _main()
except BaseException as exc:
    sys.stdout.write(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
    sys.exit(1)
"""


def _exec_isolated_runner(
    runner_code: str,
    payload_dict: Mapping[str, Any],
    *,
    function_name: str,
    timeout_s: float,
) -> Any:
    """Spawn an isolated ``python -I`` subprocess with scrubbed env and parse JSON output."""
    payload = json.dumps(dict(payload_dict))
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "env": _minimal_subprocess_env(),
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    existing_flags = int(popen_kwargs.pop("creationflags", 0) or 0)
    proc = subprocess.Popen(
        [sys.executable, "-I", "-c", runner_code],
        **popen_kwargs,
        **windows_silent_subprocess_kwargs(existing_flags),
    )
    try:
        stdout, stderr = proc.communicate(input=payload, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        try:
            proc.communicate(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError):
            pass
        raise TimeoutError(
            f"Policy subprocess timed out after {timeout_s:.2f}s for {function_name}"
        ) from exc

    if not stdout.strip():
        raise ValueError(
            f"Policy subprocess failed (rc={proc.returncode}): {stderr.strip() or 'empty output'}"
        )

    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Policy subprocess returned invalid JSON: {exc}") from exc

    if proc.returncode != 0 or not data.get("ok"):
        raise ValueError(
            f"Policy subprocess error (rc={proc.returncode}): {data.get('error', stderr.strip())}"
        )
    return data.get("result")


def _run_certified_scaffold_in_subprocess(
    source_code: str,
    function_name: str,
    args: Sequence[Any],
    kwargs: Mapping[str, Any],
    *,
    timeout_s: float = 2.0,
    target: str = "<evolve_scaffold>",
    declared_capabilities: Sequence[str] = (),
    certificate: Mapping[str, Any] | Any | None = None,
) -> Any:
    """Verify PC2/PCAA fail-closed and run a generalized EVOLVE-BLOCK scaffold in ``python -I``."""
    timeout_s = _validate_positive_finite("timeout_s", timeout_s)
    if check_evolve_block_capability_proof is None or issue_capability_certificate is None:
        raise PermissionError(
            f"capability_proof unavailable; failing closed (exit {IMMUTABLE_RAIL_EXIT_CODE}): "
            f"{_CAPABILITY_PROOF_IMPORT_ERROR or _IMMUTABLE_RAILS_IMPORT_ERROR}"
        )
    check_evolve_block_capability_proof(
        target,
        source_code,
        declared_capabilities=declared_capabilities,
        certificate=certificate,
        ops_dir=None,
    )
    return _exec_isolated_runner(
        _SCAFFOLD_SUBPROCESS_RUNNER_CODE,
        {
            "source_code": source_code,
            "function_name": function_name,
            "args": list(args),
            "kwargs": dict(kwargs),
            "allowed_modules": sorted(SAFE_PURE_MODULES),
        },
        function_name=function_name,
        timeout_s=timeout_s,
    )


def run_policy_in_subprocess(
    source_code: str,
    function_name: str,
    args: Sequence[Any],
    *,
    timeout_s: float = 2.0,
    certificate: Mapping[str, Any] | Any | None = None,
) -> Any:
    """Execute *function_name* from *source_code* inside an isolated ``-I`` subprocess."""
    timeout_s = _validate_positive_finite("timeout_s", timeout_s)

    if check_evolve_block_capability_proof is None or issue_capability_certificate is None:
        raise PermissionError(
            f"capability_proof unavailable; failing closed (exit {IMMUTABLE_RAIL_EXIT_CODE}): "
            f"{_CAPABILITY_PROOF_IMPORT_ERROR or _IMMUTABLE_RAILS_IMPORT_ERROR}"
        )
    check_evolve_block_capability_proof(
        f"policy/{function_name}.py",
        source_code,
        certificate=certificate,
        ops_dir=None,
    )

    ok, reason, _ = validate_policy_ast(source_code, function_name)
    if not ok:
        raise ValueError(f"Policy AST validation failed for {function_name}: {reason}")

    return _exec_isolated_runner(
        _SUBPROCESS_RUNNER_CODE,
        {
            "source_code": source_code,
            "function_name": function_name,
            "args": list(args),
        },
        function_name=function_name,
        timeout_s=timeout_s,
    )


class ReplayOutcome(tuple):
    """Backward-compatible ``(quality_score, cost_score, safety_ok)`` tuple with DR-OPE metadata."""

    def __new__(
        cls,
        quality_score: float,
        cost_score: float,
        safety_ok: bool,
        *,
        empirical_available: bool = False,
        dr_value: float | None = None,
        ess: float = 0.0,
        clipping_rate: float = 0.0,
        reason: str = "ok",
    ) -> ReplayOutcome:
        instance = super().__new__(cls, (float(quality_score), float(cost_score), bool(safety_ok)))
        instance.empirical_available = bool(empirical_available)
        instance.dr_value = None if dr_value is None else float(dr_value)
        instance.ess = float(ess)
        instance.clipping_rate = float(clipping_rate)
        instance.reason = str(reason)
        return instance

    @property
    def quality_score(self) -> float:
        return self[0]

    @property
    def cost_score(self) -> float:
        return self[1]

    @property
    def safety_ok(self) -> bool:
        return self[2]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this replay outcome to a JSON-safe dictionary."""
        return {
            "quality_score": self[0],
            "cost_score": self[1],
            "safety_ok": self[2],
            "empirical_available": self.empirical_available,
            "dr_value": self.dr_value,
            "ess": self.ess,
            "clipping_rate": self.clipping_rate,
            "reason": self.reason,
        }


def _extract_field(trace: Any, name: str, default: Any) -> Any:
    if isinstance(trace, Mapping):
        return trace.get(name, default)
    return getattr(trace, name, default)


def _has_field(trace: Any, name: str) -> bool:
    if isinstance(trace, Mapping):
        return name in trace and trace[name] is not None
    return getattr(trace, name, None) is not None


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _extract_empirical_outcome(trace: Any) -> dict[str, Any] | None:
    """Extract empirical DR-OPE outcome fields from *trace*, or return ``None`` if absent."""
    has_prop = _has_field(trace, "propensity")
    if not has_prop:
        return None
    raw_prop = _extract_field(trace, "propensity", None)
    if not _is_finite_number(raw_prop):
        return None
    propensity = float(raw_prop)

    has_reward = _has_field(trace, "reward")
    has_action = _has_field(trace, "action")
    has_quality = _has_field(trace, "quality_outcome")
    has_cost = _has_field(trace, "cost_outcome")

    quality_outcome: float | None = None
    cost_outcome: float | None = None
    if has_quality:
        raw_q = _extract_field(trace, "quality_outcome", None)
        if not _is_finite_number(raw_q):
            return None
        quality_outcome = float(raw_q)
    if has_cost:
        raw_c = _extract_field(trace, "cost_outcome", None)
        if not _is_finite_number(raw_c):
            return None
        cost_outcome = float(raw_c)

    if has_reward and has_action:
        raw_reward = _extract_field(trace, "reward", None)
        if not _is_finite_number(raw_reward):
            return None
        reward = float(raw_reward)
        action = str(_extract_field(trace, "action", ""))
    elif has_quality or has_cost:
        reward = (
            quality_outcome
            if quality_outcome is not None
            else (1.0 - _clamp01(cost_outcome if cost_outcome is not None else 1.0))
        )
        action = str(_extract_field(trace, "action", "")) if has_action else None
    else:
        return None

    raw_pred = _extract_field(trace, "outcome_pred", None)
    outcome_pred = float(raw_pred) if _is_finite_number(raw_pred) else None

    return {
        "reward": reward,
        "propensity": propensity,
        "action": action,
        "quality_outcome": quality_outcome,
        "cost_outcome": cost_outcome,
        "outcome_pred": outcome_pred,
    }


def _invoke_policy_for_trace(
    program: PolicyProgram,
    fn: Callable[..., Any],
    trace: Any,
) -> tuple[str, bool]:
    """Run compiled *fn* on *trace* inputs and return ``(target_action, safety_ok)``."""
    stall_seconds = float(_extract_field(trace, "stall_seconds", 0.0) or 0.0)
    retry_count = int(_extract_field(trace, "retry_count", 0) or 0)
    budget_utilization = float(_extract_field(trace, "budget_utilization", 0.5) or 0.0)
    compactions = int(_extract_field(trace, "compactions", 0) or 0)
    ci_failed = bool(_extract_field(trace, "ci_failed", False))
    steps = int(_extract_field(trace, "steps", 10) or 0)

    surface = program.surface
    if surface == PolicySurface.WATCH_BACKOFF:
        backoff = float(fn(stall_seconds, retry_count, compactions))
        safety_ok = math.isfinite(backoff) and 1.0 <= backoff <= 600.0
        return (str(round(backoff, 3)), safety_ok)
    if surface == PolicySurface.GEAR_HYSTERESIS:
        tier = str(fn(budget_utilization, stall_seconds, retry_count, ci_failed))
        safety_ok = tier in {"low", "medium", "high"}
        return (tier, safety_ok)
    if surface == PolicySurface.RETRY_ESCALATION:
        decision = str(fn(retry_count, stall_seconds, budget_utilization, ci_failed, compactions))
        safety_ok = decision in {"retry", "escalate"}
        return (decision, safety_ok)
    if surface == PolicySurface.BUDGET_PACING:
        reserve = float(fn(budget_utilization, steps, compactions, retry_count))
        safety_ok = math.isfinite(reserve) and 0.0 <= reserve <= 1.0
        return (str(round(reserve, 4)), safety_ok)
    return ("", False)


def _compute_single_dr_weight(
    target_action: str,
    logged_action: str | None,
    propensity: float,
    *,
    clip_min: float = 0.05,
    clip_max: float = 20.0,
) -> tuple[float, bool]:
    """Compute clipped importance weight and whether clipping occurred."""
    clip_min = _validate_positive_finite("clip_min", clip_min)
    clip_max = _validate_positive_finite("clip_max", clip_max)
    if clip_max < clip_min:
        raise ValueError(f"clip_max ({clip_max}) must be >= clip_min ({clip_min})")
    matched = logged_action is None or target_action == logged_action
    if not matched:
        return (0.0, False)
    if propensity <= 0.0:
        return (clip_max, True)
    raw_w = 1.0 / propensity
    clipped = raw_w < clip_min or raw_w > clip_max
    return (min(clip_max, max(clip_min, raw_w)), clipped)


def replay_policy_on_trace(
    program: PolicyProgram,
    trace: Any,
    *,
    timeout_s: float = 2.0,
    runner: Callable[..., Any] | None = None,
    clip_min: float = 0.05,
    clip_max: float = 20.0,
    ops_dir: Path | str | None = None,
) -> ReplayOutcome:
    """Replay *program* over an empirical trace record using DR-OPE.

    Fails closed with ``empirical_available=False`` when empirical outcome
    fields (``reward``/``propensity``/``action`` or ``quality_outcome``/``cost_outcome`` +
    ``propensity``) are absent — never fabricates synthetic reward curves.

    Returns a ``ReplayOutcome`` tuple subclass ``(quality_score, cost_score, safety_ok)``.
    """
    empirical = _extract_empirical_outcome(trace)
    if empirical is None:
        outcome = ReplayOutcome(
            0.0,
            1.0,
            False,
            empirical_available=False,
            dr_value=None,
            ess=0.0,
            clipping_rate=0.0,
            reason="missing_empirical_outcome_fields",
        )
        _emit_rsi_decision_effect(
            action="replay_policy_on_trace",
            before=program.program_id,
            after=outcome.reason,
            receipt_id=program.evolve_block_hash or program.program_id,
            effective=False,
            crashed=False,
            ops_dir=ops_dir,
            detail={
                "surface": program.surface.value,
                "empirical_available": False,
                "safety_ok": False,
                "reason": outcome.reason,
            },
        )
        return outcome

    fn = PolicyMutator().compile_sandboxed(program, timeout_s=timeout_s, runner=runner)
    target_action, safety_ok = _invoke_policy_for_trace(program, fn, trace)

    reward = float(empirical["reward"])
    propensity = float(empirical["propensity"])
    logged_action: str | None = empirical["action"]
    mu = float(empirical["outcome_pred"]) if empirical["outcome_pred"] is not None else 0.0

    weight, clipped = _compute_single_dr_weight(
        target_action,
        logged_action,
        propensity,
        clip_min=clip_min,
        clip_max=clip_max,
    )

    if DoublyRobustOPE is not None and LoggedTrace is not None and logged_action is not None:
        lt = LoggedTrace(
            trace_id=str(_extract_field(trace, "trace_id", "")),
            context={},
            action=logged_action,
            propensity=propensity,
            reward=reward,
            outcome_pred=empirical["outcome_pred"],
        )
        dr_terms = DoublyRobustOPE.compute_dr_terms(
            [lt],
            lambda _ctx: target_action,
            clip_min=clip_min,
            clip_max=clip_max,
        )
        dr_value = float(dr_terms[0]) if dr_terms else 0.0
    else:
        dr_value = mu + weight * (reward - mu)

    ess = 1.0 if weight > 0.0 else 0.0
    clipping_rate = 1.0 if clipped else 0.0
    quality_source = empirical["quality_outcome"] if empirical["quality_outcome"] is not None else dr_value
    quality_score = _clamp01(quality_source)
    cost_score = _clamp01(
        empirical["cost_outcome"] if empirical["cost_outcome"] is not None else (1.0 - quality_score)
    )
    reason = "ok" if safety_ok else "policy_safety_check_failed"
    outcome = ReplayOutcome(
        round(quality_score, 4),
        round(cost_score, 4),
        safety_ok,
        empirical_available=True,
        dr_value=round(dr_value, 6),
        ess=ess,
        clipping_rate=clipping_rate,
        reason=reason,
    )
    ess_attr = getattr(outcome, "ess", None)
    ess_ok = ess_attr > 0.0 if ess_attr is not None else True
    effective = bool(
        outcome.empirical_available
        and outcome.safety_ok
        and outcome.dr_value is not None
        and math.isfinite(outcome.dr_value)
        and ess_ok
    )
    dr_txt = f"{outcome.dr_value:.4f}" if outcome.dr_value is not None else "none"
    _emit_rsi_decision_effect(
        action="replay_policy_on_trace",
        before=program.program_id,
        after=f"dr={dr_txt}:q={outcome.quality_score:.4f}:safe={outcome.safety_ok}",
        receipt_id=program.evolve_block_hash or program.program_id,
        effective=effective,
        crashed=False,
        ops_dir=ops_dir,
        detail={
            "surface": program.surface.value,
            "empirical_available": outcome.empirical_available,
            "safety_ok": outcome.safety_ok,
            "ess": outcome.ess,
            "clipping_rate": outcome.clipping_rate,
            "reason": outcome.reason,
        },
    )
    return outcome


def _evaluate_actions_dr_ope(
    empirical_entries: Sequence[tuple[int, dict[str, Any]]],
    target_actions: Sequence[str],
    *,
    clip_min: float,
    clip_max: float,
    min_ess: float,
) -> tuple[float, float, float, str]:
    """Compute batch DR-OPE stats from empirical entries and target actions."""
    n = len(empirical_entries)
    if n == 0:
        return (0.0, 0.0, 0.0, "no_traces")

    all_have_action = all(entry["action"] is not None for _, entry in empirical_entries)
    if DoublyRobustOPE is not None and LoggedTrace is not None and all_have_action:
        logged_traces: list[LoggedTrace] = []
        action_by_id: dict[str, str] = {}
        for idx, (_, entry) in enumerate(empirical_entries):
            tid = str(idx)
            action_by_id[tid] = target_actions[idx]
            logged_traces.append(
                LoggedTrace(
                    trace_id=tid,
                    context={"_idx": tid},
                    action=str(entry["action"]),
                    propensity=float(entry["propensity"]),
                    reward=float(entry["reward"]),
                    outcome_pred=entry["outcome_pred"],
                )
            )
        ope = DoublyRobustOPE.evaluate_counterfactual_policy(
            logged_traces,
            lambda ctx: action_by_id.get(str(ctx.get("_idx", "")), ""),
            min_ess=min_ess,
            clip_min=clip_min,
            clip_max=clip_max,
        )
        return (float(ope.dr), float(ope.ess), float(ope.clipping_rate), str(ope.reason))

    weights: list[float] = []
    dr_terms: list[float] = []
    clipped_count = 0
    for idx, (_, entry) in enumerate(empirical_entries):
        w, clipped = _compute_single_dr_weight(
            target_actions[idx],
            entry["action"],
            float(entry["propensity"]),
            clip_min=clip_min,
            clip_max=clip_max,
        )
        if clipped:
            clipped_count += 1
        mu = float(entry["outcome_pred"]) if entry["outcome_pred"] is not None else 0.0
        reward = float(entry["reward"])
        weights.append(w)
        dr_terms.append(mu + w * (reward - mu))

    sum_w = sum(weights)
    sum_w_sq = sum(w * w for w in weights)
    dr = sum(dr_terms) / n
    ess = (sum_w * sum_w / sum_w_sq) if sum_w_sq > 0.0 else 0.0
    clipping_rate = clipped_count / n
    if sum_w <= 0.0:
        reason = "weights_collapsed"
    elif ess < min_ess:
        reason = f"ess_below_min ({ess:.2f} < {min_ess:.2f})"
    elif clipping_rate > 0.25:
        reason = f"excessive_clipping ({clipping_rate:.2%} > 25.00%)"
    else:
        reason = "ok"
    return (dr, ess, clipping_rate, reason)


def evaluate_policy_dr_ope(
    program: PolicyProgram,
    traces: Iterable[Any],
    *,
    baseline_program: PolicyProgram | None = None,
    clip_min: float = 0.05,
    clip_max: float = 20.0,
    min_ess: float = 10.0,
    timeout_s: float = 2.0,
    runner: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Evaluate *program* over a batch of empirical traces using DR-OPE.

    Fails closed with ``empirical_available=False`` when *traces* is empty or
    no traces carry empirical fields (``reward``/``propensity``/``action`` or
    ``quality_outcome``/``cost_outcome`` + ``propensity``).
    """
    if (
        isinstance(min_ess, bool)
        or not isinstance(min_ess, (int, float))
        or not math.isfinite(float(min_ess))
        or float(min_ess) < 0.0
    ):
        raise ValueError(f"min_ess must be a non-negative finite number, got {min_ess!r}")
    min_ess = float(min_ess)
    trace_list = list(traces)
    if not trace_list:
        out: dict[str, Any] = {
            "empirical_available": False,
            "dr": None,
            "ess": 0.0,
            "clipping_rate": 0.0,
            "n_traces": 0,
            "reason": "no_traces",
            "safety_ok": False,
        }
        if baseline_program is not None:
            out["baseline_dr"] = None
            out["delta"] = None
        _emit_rsi_decision_effect(
            action="evaluate_policy_dr_ope",
            before=baseline_program.program_id if baseline_program is not None else program.program_id,
            after=out["reason"],
            receipt_id=program.evolve_block_hash or program.program_id,
            effective=False,
            crashed=False,
            detail={
                "surface": program.surface.value,
                "empirical_available": False,
                "n_traces": 0,
                "reason": out["reason"],
            },
        )
        return out

    empirical_entries: list[tuple[int, dict[str, Any]]] = []
    for idx, trace in enumerate(trace_list):
        parsed = _extract_empirical_outcome(trace)
        if parsed is not None:
            empirical_entries.append((idx, parsed))

    if not empirical_entries:
        out = {
            "empirical_available": False,
            "dr": None,
            "ess": 0.0,
            "clipping_rate": 0.0,
            "n_traces": 0,
            "reason": "missing_empirical_outcome_fields",
            "safety_ok": False,
        }
        if baseline_program is not None:
            out["baseline_dr"] = None
            out["delta"] = None
        _emit_rsi_decision_effect(
            action="evaluate_policy_dr_ope",
            before=baseline_program.program_id if baseline_program is not None else program.program_id,
            after=out["reason"],
            receipt_id=program.evolve_block_hash or program.program_id,
            effective=False,
            crashed=False,
            detail={
                "surface": program.surface.value,
                "empirical_available": False,
                "n_traces": 0,
                "reason": out["reason"],
            },
        )
        return out

    mutator = PolicyMutator()
    fn = mutator.compile_sandboxed(program, timeout_s=timeout_s, runner=runner)
    target_actions: list[str] = []
    all_safe = True
    for idx, _ in empirical_entries:
        action, safe = _invoke_policy_for_trace(program, fn, trace_list[idx])
        target_actions.append(action)
        if not safe:
            all_safe = False

    dr, ess, clipping_rate, reason = _evaluate_actions_dr_ope(
        empirical_entries,
        target_actions,
        clip_min=clip_min,
        clip_max=clip_max,
        min_ess=min_ess,
    )
    if not all_safe:
        reason = "policy_safety_check_failed"

    result: dict[str, Any] = {
        "empirical_available": True,
        "dr": round(dr, 6),
        "ess": round(ess, 4),
        "clipping_rate": round(clipping_rate, 4),
        "n_traces": len(empirical_entries),
        "reason": reason,
        "safety_ok": all_safe,
    }

    if baseline_program is not None:
        base_fn = mutator.compile_sandboxed(baseline_program, timeout_s=timeout_s, runner=runner)
        base_actions: list[str] = []
        for idx, _ in empirical_entries:
            b_action, _ = _invoke_policy_for_trace(baseline_program, base_fn, trace_list[idx])
            base_actions.append(b_action)
        base_dr, _, _, _ = _evaluate_actions_dr_ope(
            empirical_entries,
            base_actions,
            clip_min=clip_min,
            clip_max=clip_max,
            min_ess=min_ess,
        )
        result["baseline_dr"] = round(base_dr, 6)
        result["delta"] = round(dr - base_dr, 6)

    dr_val = result["dr"]
    reason_str = str(result.get("reason", ""))
    bad_reason = reason_str.startswith(
        (
            "weights_collapsed",
            "ess_below_min",
            "excessive_clipping",
            "policy_safety_check_failed",
            "no_traces",
            "missing_empirical_outcome_fields",
        )
    )
    ess_val = result.get("ess")
    clip_val = result.get("clipping_rate")
    ess_ok = isinstance(ess_val, (int, float)) and math.isfinite(ess_val) and ess_val >= min_ess
    clip_ok = isinstance(clip_val, (int, float)) and math.isfinite(clip_val) and clip_val <= 0.25
    effective = bool(
        result["empirical_available"]
        and result["safety_ok"]
        and isinstance(dr_val, (int, float))
        and math.isfinite(dr_val)
        and not bad_reason
        and ess_ok
        and clip_ok
    )
    delta_txt = (
        f":delta={result['delta']:.4f}"
        if "delta" in result and result["delta"] is not None
        else ""
    )
    _emit_rsi_decision_effect(
        action="evaluate_policy_dr_ope",
        before=baseline_program.program_id if baseline_program is not None else program.program_id,
        after=f"dr={dr_val:.4f}:n={result['n_traces']}:safe={result['safety_ok']}{delta_txt}",
        receipt_id=program.evolve_block_hash or program.program_id,
        effective=effective,
        crashed=False,
        detail={
            "surface": program.surface.value,
            "empirical_available": True,
            "safety_ok": result["safety_ok"],
            "n_traces": result["n_traces"],
            "ess": result["ess"],
            "clipping_rate": result["clipping_rate"],
            "reason": result["reason"],
        },
    )
    return result


def policy_digest_receipt(
    source_code: str,
    *,
    use_native: bool = True,
) -> dict[str, Any]:
    """Compute a deterministic digest receipt for policy source via ``receipt_digest_s0``."""
    try:
        from fractalpus.merkle_provenance.native_digest_bridge import digest_text

        resp = digest_text(source_code, use_native=use_native)
        used_native = bool(resp.get("used_native", False))
        return {
            "sha256": str(resp.get("sha256", "")),
            "backend": str(resp.get("backend", "python_fallback")),
            "used_native": used_native,
            "fallback_reason": (
                "native_skipped"
                if not use_native
                else (None if used_native else "native_unavailable_or_fallback")
            ),
        }
    except Exception as exc:
        return {
            "sha256": hashlib.sha256(source_code.encode("utf-8")).hexdigest(),
            "backend": "python_fallback",
            "used_native": False,
            "fallback_reason": f"bridge_error:{type(exc).__name__}",
        }


def execute_persisted_rollback(
    steps: Sequence[Mapping[str, Any]],
    *,
    executed_lanes: set[str] | frozenset[str],
    completed_compensations: set[str] | frozenset[str] = frozenset(),
    compensate_fn: Callable[[Mapping[str, Any]], Any] | None = None,
) -> dict[str, Any]:
    """Execute persisted rollback steps strictly honoring scar-7280952e58dc.

    Never replays an already-completed compensation step and never touches
    lanes that were never executed.
    """
    replayed: list[str] = []
    skipped_completed: list[str] = []
    skipped_unexecuted: list[str] = []
    errors: list[dict[str, str]] = []

    for step in reversed(list(steps)):
        step_id = str(step.get("step_id") or step.get("id") or "")
        lane = str(step.get("lane") or "")
        if step_id and step_id in completed_compensations:
            skipped_completed.append(step_id)
            continue
        if lane and lane not in executed_lanes:
            skipped_unexecuted.append(step_id or lane)
            continue
        if compensate_fn is not None:
            try:
                compensate_fn(step)
            except Exception as exc:
                errors.append({"step_id": step_id, "error": f"{type(exc).__name__}:{exc}"})
                continue
        replayed.append(step_id or lane)

    return {
        "ok": not errors,
        "replayed": replayed,
        "skipped_completed": skipped_completed,
        "skipped_unexecuted": skipped_unexecuted,
        "errors": errors,
    }


def confirm_fix_from_audit(audit_result: Mapping[str, Any]) -> dict[str, Any]:
    """Evaluate an audit result strictly honoring scar-1b7282b02121.

    Timed-out audits can never falsely confirm fixes.
    """
    if bool(audit_result.get("timed_out")) or str(audit_result.get("status", "")).lower() == "timeout":
        return {"confirmed": False, "reason": "audit_timed_out"}
    if not bool(audit_result.get("ok")):
        return {"confirmed": False, "reason": "audit_not_ok"}
    if bool(audit_result.get("fixed")):
        return {"confirmed": True, "reason": "audit_confirmed_fix"}
    return {"confirmed": False, "reason": "audit_did_not_confirm_fix"}


def validate_mutator_repo_path(
    repo_root: Path | str | None,
    *,
    require_git: bool = True,
) -> dict[str, Any]:
    """Explicitly validate target repo root strictly honoring scar-1fc5ef37e4d7."""
    if repo_root is None or not str(repo_root).strip():
        return {"valid": False, "reason": "missing_repo_root"}
    root = Path(repo_root)
    if not root.is_dir():
        return {"valid": False, "reason": "repo_root_not_directory"}
    if require_git and not (root / ".git").exists():
        return {"valid": False, "reason": "missing_git_metadata"}
    return {"valid": True, "reason": "ok", "repo_root": str(root)}


@dataclass(frozen=True)
class AtomicPolicyMutationResult:
    """Receipt for a snapshot-backed, rollback-guarded atomic policy mutation."""

    status: str
    applied: bool
    rolled_back: bool
    verified: bool
    target_path: str
    before_sha256: str | None
    after_sha256: str
    reason: str


def apply_policy_mutation_with_rollback(
    target_path: Path | str,
    new_source: str,
    verify_fn: Callable[[Path], Mapping[str, Any] | bool],
    *,
    expected_fn: str | None = None,
) -> AtomicPolicyMutationResult:
    """Atomically apply *new_source* to *target_path* with snapshot-backed rollback.

    - Idempotent: identical content returns ``status="noop_idempotent"``.
    - Validates AST and immutable rails when *expected_fn* is supplied.
    - Automatically restores the exact pre-mutation snapshot (or removes a
      newly created file) if verification fails, times out, or raises.
    """
    if not isinstance(new_source, str) or not new_source.strip():
        return AtomicPolicyMutationResult(
            status="rejected",
            applied=False,
            rolled_back=False,
            verified=False,
            target_path=str(target_path),
            before_sha256=None,
            after_sha256="",
            reason="empty_new_source",
        )
    raw_target = str(target_path)
    if not raw_target.strip() or "\x00" in raw_target:
        return AtomicPolicyMutationResult(
            status="rejected",
            applied=False,
            rolled_back=False,
            verified=False,
            target_path=raw_target,
            before_sha256=None,
            after_sha256="",
            reason="invalid_target_path",
        )

    path = Path(raw_target)
    if expected_fn is not None:
        ok, reason, _count = validate_policy_ast(new_source, expected_fn)
        if not ok:
            return AtomicPolicyMutationResult(
                status="rejected",
                applied=False,
                rolled_back=False,
                verified=False,
                target_path=str(path),
                before_sha256=None,
                after_sha256=hashlib.sha256(new_source.encode("utf-8")).hexdigest(),
                reason=f"ast_validation_failed:{reason}",
            )

    new_bytes = new_source.encode("utf-8")
    after_sha = hashlib.sha256(new_bytes).hexdigest()
    existed = path.exists()
    snapshot: bytes | None = None
    before_sha: str | None = None
    if existed:
        snapshot = path.read_bytes()
        before_sha = hashlib.sha256(snapshot).hexdigest()
        if snapshot.replace(b"\r\n", b"\n") == new_bytes.replace(b"\r\n", b"\n"):
            return AtomicPolicyMutationResult(
                status="noop_idempotent",
                applied=False,
                rolled_back=False,
                verified=True,
                target_path=str(path),
                before_sha256=before_sha,
                after_sha256=after_sha,
                reason="content_unchanged",
            )

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        with tmp_path.open("wb") as fh:
            fh.write(new_bytes)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        return AtomicPolicyMutationResult(
            status="write_failed",
            applied=False,
            rolled_back=False,
            verified=False,
            target_path=str(path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            reason=f"write_error:{type(exc).__name__}",
        )

    def _restore_snapshot() -> None:
        if existed and snapshot is not None:
            restore_tmp = path.parent / f".{path.name}.{os.getpid()}.restore.tmp"
            with restore_tmp.open("wb") as fh:
                fh.write(snapshot)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(restore_tmp, path)
        else:
            path.unlink(missing_ok=True)

    try:
        check = verify_fn(path)
    except Exception as exc:
        _restore_snapshot()
        return AtomicPolicyMutationResult(
            status="rolled_back",
            applied=False,
            rolled_back=True,
            verified=False,
            target_path=str(path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            reason=f"verify_exception:{type(exc).__name__}",
        )

    if isinstance(check, Mapping):
        if bool(check.get("timed_out")) or str(check.get("status", "")).lower() == "timeout":
            _restore_snapshot()
            return AtomicPolicyMutationResult(
                status="rolled_back",
                applied=False,
                rolled_back=True,
                verified=False,
                target_path=str(path),
                before_sha256=before_sha,
                after_sha256=after_sha,
                reason="verify_timed_out",
            )
        verified_ok = bool(check.get("ok")) or bool(check.get("confirmed"))
        fail_reason = str(check.get("reason") or "verify_failed")
    else:
        verified_ok = bool(check)
        fail_reason = "verify_returned_false"

    if not verified_ok:
        _restore_snapshot()
        return AtomicPolicyMutationResult(
            status="rolled_back",
            applied=False,
            rolled_back=True,
            verified=False,
            target_path=str(path),
            before_sha256=before_sha,
            after_sha256=after_sha,
            reason=fail_reason,
        )

    return AtomicPolicyMutationResult(
        status="applied",
        applied=True,
        rolled_back=False,
        verified=True,
        target_path=str(path),
        before_sha256=before_sha,
        after_sha256=after_sha,
        reason="ok",
    )
