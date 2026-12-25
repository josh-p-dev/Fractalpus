"""Compositional sub-playbook execution, typed I/O contracts, and cycle guards.

Provides immutable reference parsing, ``{{var}}`` / ``{{a.b.c}}`` parameter
binding, typed input/output contract validation, deterministic DFS cycle
detection, thread-safe content-addressed caching, and recursive composition via
:class:`SubPlaybookComposer`.

Honesty note: local deterministic sub-playbook runs record ``tokens_used=0``
and ``estimated_cost_usd=0.0`` (cache hits also use the SSOT pricing helper
:func:`estimate_hosted_jev_cost_usd` with ``cache_hit=True``).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
import hmac
import inspect
import json
import re
import sys
import threading
import time
from typing import Any

from fractalpus.budget.ledger import estimate_hosted_jev_cost_usd
from fractalpus.smartscripts._primitives import (
    InputParamSpec,
    _canonical_json,
    _matches_param_type,
    _sha256_hex,
    _utc_now_iso,
)
from fractalpus.smartscripts.dag import canonical_hash
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    CompiledPlaybook,
    PlaybookIntegrityError,
    PlaybookRegistry,
    SubPlaybookAnchor,
)

__all__ = [
    "SubPlaybookCache",
    "SubPlaybookComposer",
    "SubPlaybookContract",
    "SubPlaybookContractError",
    "SubPlaybookCycleError",
    "SubPlaybookDepthError",
    "SubPlaybookError",
    "SubPlaybookReceipt",
    "apply_output_namespace",
    "bind_parameters",
    "compute_acyclic_depth",
    "detect_call_graph_cycles",
    "parse_immutable_ref",
    "validate_contract_values",
]

_TEMPLATE_TOKEN_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_FULL_TOKEN_RE = re.compile(r"^\{\{\s*([^{}]+?)\s*\}\}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MISSING = object()


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SubPlaybookError(CerebellumError):
    """Base exception for sub-playbook composition errors."""


class SubPlaybookCycleError(SubPlaybookError):
    """Raised when a static or runtime sub-playbook cycle is detected."""

    def __init__(self, call_chain: Sequence[str], message: str | None = None) -> None:
        self.call_chain: tuple[str, ...] = tuple(str(node) for node in call_chain)
        chain_str = " -> ".join(self.call_chain)
        super().__init__(message or f"sub-playbook cycle detected: {chain_str}")


class SubPlaybookContractError(SubPlaybookError):
    """Raised when input binding or typed I/O contract validation fails."""

    def __init__(
        self,
        *,
        field_name: str,
        direction: str,
        detail: str,
        message: str | None = None,
    ) -> None:
        if direction not in ("input", "output"):
            raise ValueError(f"direction must be 'input' or 'output', got {direction!r}")
        self.field_name = str(field_name)
        self.direction = direction
        self.detail = str(detail)
        super().__init__(
            message or f"sub-playbook {direction} contract error for '{self.field_name}': {self.detail}"
        )


class SubPlaybookDepthError(SubPlaybookError):
    """Raised only when an explicit caller/anchor max_recursion_depth is exceeded."""

    def __init__(self, depth: int, max_depth: int, call_chain: Sequence[str] = ()) -> None:
        self.depth = int(depth)
        self.max_depth = int(max_depth)
        self.call_chain: tuple[str, ...] = tuple(str(node) for node in call_chain)
        chain_str = f" ({' -> '.join(self.call_chain)})" if self.call_chain else ""
        super().__init__(
            f"sub-playbook recursion depth {self.depth} exceeds explicit max_depth {self.max_depth}{chain_str}"
        )


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SubPlaybookContract:
    """Typed input/output contract metadata for a registered sub-playbook."""

    playbook_id: str
    version: int = 1
    sha256: str = ""
    inputs: tuple[InputParamSpec, ...] = ()
    outputs: tuple[InputParamSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": self.playbook_id,
            "version": self.version,
            "sha256": self.sha256,
            "inputs": [spec.to_dict() for spec in self.inputs],
            "outputs": [spec.to_dict() for spec in self.outputs],
        }


@dataclass(frozen=True)
class SubPlaybookReceipt:
    """Execution receipt emitted for every sub-playbook invocation."""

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
        return {
            "playbook_id": self.playbook_id,
            "version": self.version,
            "sha256": self.sha256,
            "status": self.status,
            "cache_hit": self.cache_hit,
            "cache_key": self.cache_key,
            "call_chain": list(self.call_chain),
            "depth": self.depth,
            "bound_inputs": deepcopy(self.bound_inputs),
            "outputs": deepcopy(self.outputs),
            "latency_ms": self.latency_ms,
            "tokens_used": self.tokens_used,
            "estimated_cost_usd": self.estimated_cost_usd,
            "child_receipts": [child.to_dict() for child in self.child_receipts],
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _normalize_sha256(value: str) -> str:
    raw = str(value or "").strip()
    if raw.lower().startswith("sha256:"):
        raw = raw[7:].strip()
    return raw.lower()


def _resolve_dotted_path(expr: str, context: Mapping[str, Any]) -> Any:
    """Resolve ``a.b.0.c`` against nested mappings and sequences."""
    segments = [seg.strip() for seg in expr.split(".") if seg.strip()]
    if not segments:
        return _MISSING
    current: Any = context
    for seg in segments:
        if isinstance(current, Mapping):
            if seg in current:
                current = current[seg]
            else:
                return _MISSING
        elif isinstance(current, (list, tuple)) and seg.isdigit():
            idx = int(seg)
            if 0 <= idx < len(current):
                current = current[idx]
            else:
                return _MISSING
        else:
            return _MISSING
    return current


def _bind_value(
    value: Any,
    parent_context: Mapping[str, Any],
    *,
    field_name: str,
    strict: bool,
) -> Any:
    if isinstance(value, str):
        full_match = _FULL_TOKEN_RE.match(value.strip())
        if full_match and value == value.strip():
            expr = full_match.group(1).strip()
            resolved = _resolve_dotted_path(expr, parent_context)
            if resolved is _MISSING:
                if strict:
                    raise SubPlaybookContractError(
                        field_name=field_name,
                        direction="input",
                        detail=f"missing context variable '{expr}'",
                    )
                return value
            return deepcopy(resolved)

        if "{{" not in value:
            return value

        def _replace(match: re.Match[str]) -> str:
            expr = match.group(1).strip()
            resolved = _resolve_dotted_path(expr, parent_context)
            if resolved is _MISSING:
                if strict:
                    raise SubPlaybookContractError(
                        field_name=field_name,
                        direction="input",
                        detail=f"missing context variable '{expr}'",
                    )
                return match.group(0)
            return f"{resolved}"

        return _TEMPLATE_TOKEN_RE.sub(_replace, value)

    if isinstance(value, Mapping):
        return {
            str(k): _bind_value(v, parent_context, field_name=f"{field_name}.{k}", strict=strict)
            for k, v in value.items()
        }

    if isinstance(value, list):
        return [
            _bind_value(item, parent_context, field_name=f"{field_name}[{idx}]", strict=strict)
            for idx, item in enumerate(value)
        ]

    return deepcopy(value)


def _normalize_cycle(cycle: list[str]) -> tuple[str, ...]:
    """Rotate a closed cycle ``(a, b, a)`` to its lexicographically smallest start."""
    core = cycle[:-1]
    if not core:
        return tuple(cycle)
    min_idx = min(range(len(core)), key=lambda i: core[i])
    rotated = core[min_idx:] + core[:min_idx]
    return tuple(rotated) + (rotated[0],)


def _runner_accepts_child_invoker(runner: Callable[..., Any]) -> bool:
    """Return True when ``runner`` accepts at least 2 positional args or ``*args``."""
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return False
    positional = 0
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
        ):
            positional += 1
    return positional >= 2


# ---------------------------------------------------------------------------
# Parameter binding & typed I/O validation
# ---------------------------------------------------------------------------


def bind_parameters(
    bindings: Mapping[str, Any],
    parent_context: Mapping[str, Any],
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Resolve ``{{var}}`` and ``{{a.b.c}}`` templates from ``parent_context``.

    Preserves native Python types when a string value is a single ``{{expr}}``
    token (deepcopying mutable values). Interpolates strings otherwise.
    Recursively resolves nested dicts and lists.
    """
    return {
        str(key): _bind_value(val, parent_context, field_name=str(key), strict=strict)
        for key, val in bindings.items()
    }


def validate_contract_values(
    specs: Sequence[InputParamSpec],
    values: Mapping[str, Any],
    *,
    direction: str,
    apply_defaults: bool = False,
) -> dict[str, Any]:
    """Validate a mapping of input/output values against typed ``InputParamSpec``s."""
    if direction not in ("input", "output"):
        raise ValueError(f"direction must be 'input' or 'output', got {direction!r}")

    validated: dict[str, Any] = {}
    spec_names: set[str] = set()

    for spec in specs:
        spec_names.add(spec.name)
        if spec.name in values:
            val = deepcopy(values[spec.name])
        elif apply_defaults and (spec.default is not None or not spec.required):
            if spec.default is None and spec.required:
                raise SubPlaybookContractError(
                    field_name=spec.name,
                    direction=direction,
                    detail="required field is missing",
                )
            if spec.default is None:
                continue
            val = deepcopy(spec.default)
        elif spec.required:
            raise SubPlaybookContractError(
                field_name=spec.name,
                direction=direction,
                detail="required field is missing",
            )
        else:
            continue

        if not _matches_param_type(val, spec.param_type):
            raise SubPlaybookContractError(
                field_name=spec.name,
                direction=direction,
                detail=f"expected type '{spec.param_type}', got '{type(val).__name__}'",
            )

        if spec.allowed_values is not None and val not in spec.allowed_values:
            raise SubPlaybookContractError(
                field_name=spec.name,
                direction=direction,
                detail=f"value {val!r} not in allowed values {spec.allowed_values!r}",
            )

        validated[spec.name] = val

    for key, val in values.items():
        if key not in spec_names:
            validated[key] = deepcopy(val)

    return validated


# ---------------------------------------------------------------------------
# Static & runtime cycle detection
# ---------------------------------------------------------------------------


def detect_call_graph_cycles(edges: Mapping[str, Sequence[str]]) -> list[tuple[str, ...]]:
    """Deterministically detect all unique cycles in a directed call graph."""
    nodes = sorted(set(edges.keys()) | {dst for dsts in edges.values() for dst in dsts})
    seen_cycles: set[tuple[str, ...]] = set()
    cycles: list[tuple[str, ...]] = []
    # 0 = unvisited, 1 = on stack, 2 = done
    state: dict[str, int] = {node: 0 for node in nodes}
    stack: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for neighbor in sorted(edges.get(node, ())):
            if state.get(neighbor, 0) == 1:
                idx = stack.index(neighbor)
                raw_cycle = stack[idx:] + [neighbor]
                norm = _normalize_cycle(raw_cycle)
                if norm not in seen_cycles:
                    seen_cycles.add(norm)
                    cycles.append(norm)
            elif state.get(neighbor, 0) == 0:
                _dfs(neighbor)
        stack.pop()
        state[node] = 2

    for node in nodes:
        if state[node] == 0:
            _dfs(node)

    return cycles


def compute_acyclic_depth(root_id: str, edges: Mapping[str, Sequence[str]]) -> int:
    """Compute the true maximum DAG depth from ``root_id`` (``0`` for a leaf).

    Raises :class:`SubPlaybookCycleError` if a cycle is reachable from ``root_id``.
    """
    memo: dict[str, int] = {}
    visiting: list[str] = []

    def _depth(node: str) -> int:
        if node in visiting:
            idx = visiting.index(node)
            raise SubPlaybookCycleError(visiting[idx:] + [node])
        if node in memo:
            return memo[node]
        visiting.append(node)
        neighbors = edges.get(node, ())
        if not neighbors:
            result = 0
        else:
            result = 1 + max(_depth(neighbor) for neighbor in neighbors)
        visiting.pop()
        memo[node] = result
        return result

    return _depth(root_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def parse_immutable_ref(ref: str) -> tuple[str, str]:
    """Parse ``<id>@sha256:<64-hex>`` or ``<id>@<64-hex>`` into ``(playbook_id, hex_lower)``."""
    raw = str(ref or "").strip()
    if "@" not in raw:
        raise SubPlaybookError(f"malformed immutable playbook ref (missing '@'): {ref!r}")
    playbook_id, digest_part = raw.rsplit("@", 1)
    playbook_id = playbook_id.strip()
    digest = _normalize_sha256(digest_part)
    if not playbook_id:
        raise SubPlaybookError(f"malformed immutable playbook ref (empty playbook_id): {ref!r}")
    if not _SHA256_HEX_RE.match(digest):
        raise SubPlaybookError(f"malformed immutable playbook ref (invalid sha256 hex): {ref!r}")
    return playbook_id, digest


def apply_output_namespace(receipt: SubPlaybookReceipt, namespace: str) -> dict[str, Any]:
    """Wrap ``receipt.outputs`` under ``namespace`` when non-empty, else return a deepcopy."""
    ns = str(namespace or "").strip()
    if ns:
        return {ns: deepcopy(receipt.outputs)}
    return deepcopy(receipt.outputs)


# ---------------------------------------------------------------------------
# Compositional Cache
# ---------------------------------------------------------------------------


class SubPlaybookCache:
    """Thread-safe content-addressed cache for sub-playbook execution receipts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, SubPlaybookReceipt] = {}
        self._hits = 0
        self._misses = 0

    @staticmethod
    def make_cache_key(
        target_playbook_id: str,
        target_sha256: str,
        bound_inputs: Mapping[str, Any],
    ) -> str:
        payload = {
            "playbook_id": str(target_playbook_id),
            "sha256": _normalize_sha256(target_sha256),
            "inputs": dict(bound_inputs),
        }
        try:
            return canonical_hash(payload)
        except Exception:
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
                count = len(self._entries)
                self._entries.clear()
                return count
            keys_to_remove = [
                k for k, r in self._entries.items() if r.playbook_id == playbook_id
            ]
            for k in keys_to_remove:
                del self._entries[k]
            return len(keys_to_remove)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "entries": len(self._entries),
            }


# ---------------------------------------------------------------------------
# Composer / Executor
# ---------------------------------------------------------------------------


@dataclass
class _RegisteredEntry:
    playbook_id: str
    runner: Callable[..., Any]
    contract: SubPlaybookContract
    version: int
    sha256: str
    child_refs: tuple[str, ...]


class SubPlaybookComposer:
    """Registers, validates, caches, and recursively invokes sub-playbooks."""

    def __init__(
        self,
        *,
        playbook_registry: PlaybookRegistry | None = None,
        cache: SubPlaybookCache | None = None,
    ) -> None:
        self._playbook_registry = playbook_registry
        self._cache = cache if cache is not None else SubPlaybookCache()
        self._entries: dict[str, _RegisteredEntry] = {}

    def register(
        self,
        playbook_id: str,
        runner: Callable[..., Any],
        *,
        contract: SubPlaybookContract | None = None,
        version: int = 1,
        sha256: str = "",
        child_refs: Sequence[str] = (),
    ) -> None:
        pid = str(playbook_id).strip()
        if not pid:
            raise SubPlaybookError("playbook_id must be non-empty")
        norm_sha = _normalize_sha256(sha256)
        resolved_contract = (
            contract
            if contract is not None
            else SubPlaybookContract(playbook_id=pid, version=version, sha256=norm_sha)
        )
        self._entries[pid] = _RegisteredEntry(
            playbook_id=pid,
            runner=runner,
            contract=resolved_contract,
            version=int(version),
            sha256=norm_sha,
            child_refs=tuple(str(ref) for ref in child_refs),
        )

    def register_compiled(
        self,
        playbook: CompiledPlaybook,
        runner: Callable[..., Any] | None = None,
        *,
        contract: SubPlaybookContract | None = None,
    ) -> None:
        if playbook.playbook_sha256:
            ok, reason = playbook.verify_seal()
            if not ok:
                raise PlaybookIntegrityError(
                    f"compiled playbook '{playbook.playbook_id}' failed seal verification: {reason}"
                )
            norm_sha = _normalize_sha256(playbook.playbook_sha256)
        else:
            norm_sha = _normalize_sha256(playbook.compute_sha256())

        resolved_contract = (
            contract
            if contract is not None
            else SubPlaybookContract(
                playbook_id=playbook.playbook_id,
                version=playbook.version,
                sha256=norm_sha,
                inputs=tuple(playbook.input_schema),
            )
        )

        def _default_runner(bound_inputs: Mapping[str, Any]) -> dict[str, Any]:
            return {
                "playbook_id": playbook.playbook_id,
                "workflow_name": playbook.workflow_name,
                "version": playbook.version,
                "inputs": dict(bound_inputs),
                "executed_at": _utc_now_iso(),
            }

        self.register(
            playbook.playbook_id,
            runner if runner is not None else _default_runner,
            contract=resolved_contract,
            version=playbook.version,
            sha256=norm_sha,
        )

    def _build_edges(self) -> dict[str, list[str]]:
        return {pid: list(entry.child_refs) for pid, entry in sorted(self._entries.items())}

    def validate_graph(self) -> dict[str, Any]:
        """Verify the registered call graph is acyclic and return max DAG depths."""
        edges = self._build_edges()
        cycles = detect_call_graph_cycles(edges)
        if cycles:
            raise SubPlaybookCycleError(cycles[0])
        depths = {pid: compute_acyclic_depth(pid, edges) for pid in sorted(edges.keys())}
        return {
            "acyclic": True,
            "depths": depths,
            "edges": {k: list(v) for k, v in sorted(edges.items())},
        }

    def _resolve_target(self, anchor: SubPlaybookAnchor) -> _RegisteredEntry:
        pid = anchor.target_playbook_id
        if pid in self._entries:
            return self._entries[pid]

        if self._playbook_registry is not None:
            playbook: CompiledPlaybook | None = None
            if callable(self._playbook_registry):
                playbook = self._playbook_registry(pid, anchor.target_version)
            elif isinstance(self._playbook_registry, Mapping):
                playbook = self._playbook_registry.get(pid)
            if playbook is not None:
                if playbook.playbook_sha256:
                    ok, reason = playbook.verify_seal()
                    if not ok:
                        raise PlaybookIntegrityError(
                            f"playbook '{pid}' from registry failed seal verification: {reason}"
                        )
                    norm_sha = _normalize_sha256(playbook.playbook_sha256)
                else:
                    norm_sha = _normalize_sha256(playbook.compute_sha256())
                contract = SubPlaybookContract(
                    playbook_id=playbook.playbook_id,
                    version=playbook.version,
                    sha256=norm_sha,
                    inputs=tuple(playbook.input_schema),
                )

                def _registry_runner(bound_inputs: Mapping[str, Any]) -> dict[str, Any]:
                    return {
                        "playbook_id": playbook.playbook_id,
                        "workflow_name": playbook.workflow_name,
                        "version": playbook.version,
                        "inputs": dict(bound_inputs),
                    }

                return _RegisteredEntry(
                    playbook_id=playbook.playbook_id,
                    runner=_registry_runner,
                    contract=contract,
                    version=playbook.version,
                    sha256=norm_sha,
                    child_refs=(),
                )

        raise SubPlaybookError(f"sub-playbook '{pid}' is not registered")

    def invoke(
        self,
        anchor: SubPlaybookAnchor,
        parent_context: Mapping[str, Any],
        *,
        active_stack: tuple[str, ...] = (),
        use_cache: bool = True,
        max_depth: int | None = None,
        enforce_anchor_depth: bool = False,
    ) -> SubPlaybookReceipt:
        """Invoke ``anchor`` against ``parent_context`` with fail-closed guards.

        Depth is only bounded when the caller explicitly passes ``max_depth`` or
        sets ``enforce_anchor_depth=True`` (which uses ``anchor.max_recursion_depth``).
        Otherwise, graph acyclicity prevents infinite recursion.
        """
        pid = anchor.target_playbook_id
        if pid in active_stack:
            raise SubPlaybookCycleError(active_stack + (pid,))

        effective_max_depth = (
            max_depth
            if max_depth is not None
            else (anchor.max_recursion_depth if enforce_anchor_depth else None)
        )
        if effective_max_depth is not None and len(active_stack) >= effective_max_depth:
            raise SubPlaybookDepthError(
                depth=len(active_stack),
                max_depth=effective_max_depth,
                call_chain=active_stack + (pid,),
            )

        entry = self._resolve_target(anchor)

        if anchor.target_sha256:
            expected_sha = _normalize_sha256(anchor.target_sha256)
            actual_sha = _normalize_sha256(entry.sha256)
            if not hmac.compare_digest(expected_sha, actual_sha):
                raise PlaybookIntegrityError(
                    f"sub-playbook '{pid}' sha256 mismatch: expected {expected_sha}, got {actual_sha}"
                )

        if anchor.target_version is not None and entry.version != anchor.target_version:
            raise SubPlaybookError(
                f"sub-playbook '{pid}' version mismatch: expected {anchor.target_version}, got {entry.version}"
            )

        raw_bound = bind_parameters(anchor.input_bindings, parent_context, strict=True)
        bound_inputs = validate_contract_values(
            entry.contract.inputs,
            raw_bound,
            direction="input",
            apply_defaults=True,
        )

        new_stack = active_stack + (pid,)
        cache_key = SubPlaybookCache.make_cache_key(pid, entry.sha256, bound_inputs)

        if use_cache:
            cached = self._cache.get(cache_key)
            if cached is not None:
                cache_cost = estimate_hosted_jev_cost_usd(0, 0, cache_hit=True)
                return SubPlaybookReceipt(
                    playbook_id=cached.playbook_id,
                    version=cached.version,
                    sha256=cached.sha256,
                    status=cached.status,
                    cache_hit=True,
                    cache_key=cache_key,
                    call_chain=new_stack,
                    depth=len(active_stack),
                    bound_inputs=deepcopy(bound_inputs),
                    outputs=deepcopy(cached.outputs),
                    latency_ms=0.0,
                    tokens_used=0,
                    estimated_cost_usd=0.0 if cache_cost is None else cache_cost,
                    child_receipts=cached.child_receipts,
                    error=cached.error,
                )

        child_receipts: list[SubPlaybookReceipt] = []

        def _child_invoker(
            child_anchor: SubPlaybookAnchor,
            child_context: Mapping[str, Any] | None = None,
        ) -> SubPlaybookReceipt:
            receipt = self.invoke(
                child_anchor,
                child_context if child_context is not None else bound_inputs,
                active_stack=new_stack,
                use_cache=use_cache,
                max_depth=max_depth,
                enforce_anchor_depth=enforce_anchor_depth,
            )
            child_receipts.append(receipt)
            return receipt

        t0 = time.perf_counter()
        if _runner_accepts_child_invoker(entry.runner):
            raw_outputs = entry.runner(bound_inputs, _child_invoker)
        else:
            raw_outputs = entry.runner(bound_inputs)
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        if not isinstance(raw_outputs, Mapping):
            raise SubPlaybookContractError(
                field_name="outputs",
                direction="output",
                detail=f"runner must return a mapping, got '{type(raw_outputs).__name__}'",
            )

        validated_outputs = validate_contract_values(
            entry.contract.outputs,
            raw_outputs,
            direction="output",
            apply_defaults=False,
        )

        total_child_cost = sum(r.estimated_cost_usd for r in child_receipts)
        receipt = SubPlaybookReceipt(
            playbook_id=entry.playbook_id,
            version=entry.version,
            sha256=entry.sha256,
            status="ok",
            cache_hit=False,
            cache_key=cache_key,
            call_chain=new_stack,
            depth=len(active_stack),
            bound_inputs=deepcopy(bound_inputs),
            outputs=validated_outputs,
            latency_ms=latency_ms,
            tokens_used=0,
            estimated_cost_usd=total_child_cost,
            child_receipts=tuple(child_receipts),
            error="",
        )

        if use_cache:
            self._cache.put(cache_key, receipt)

        return receipt


# ---------------------------------------------------------------------------
# CLI Self-Probe
# ---------------------------------------------------------------------------


def _run_verify_live() -> dict[str, Any]:
    composer = SubPlaybookComposer()
    leaf_sha = _sha256_hex("leaf-v1")
    mid_sha = _sha256_hex("mid-v1")
    macro_sha = _sha256_hex("macro-v1")

    leaf_contract = SubPlaybookContract(
        playbook_id="leaf",
        version=1,
        sha256=leaf_sha,
        inputs=(InputParamSpec(name="x", param_type="int", required=True),),
        outputs=(InputParamSpec(name="doubled", param_type="int", required=True),),
    )
    mid_contract = SubPlaybookContract(
        playbook_id="mid",
        version=1,
        sha256=mid_sha,
        inputs=(InputParamSpec(name="value", param_type="int", required=True),),
        outputs=(InputParamSpec(name="result", param_type="int", required=True),),
    )
    macro_contract = SubPlaybookContract(
        playbook_id="macro",
        version=1,
        sha256=macro_sha,
        inputs=(InputParamSpec(name="seed", param_type="int", required=True),),
        outputs=(InputParamSpec(name="final", param_type="int", required=True),),
    )

    composer.register(
        "leaf",
        lambda inputs: {"doubled": inputs["x"] * 2},
        contract=leaf_contract,
        version=1,
        sha256=leaf_sha,
    )

    def _mid_runner(inputs: Mapping[str, Any], invoke_child: Callable[..., SubPlaybookReceipt]) -> dict[str, Any]:
        child = invoke_child(
            SubPlaybookAnchor(
                target_playbook_id="leaf",
                target_version=1,
                target_sha256=leaf_sha,
                input_bindings={"x": "{{value}}"},
            )
        )
        return {"result": child.outputs["doubled"] + 1}

    composer.register(
        "mid",
        _mid_runner,
        contract=mid_contract,
        version=1,
        sha256=mid_sha,
        child_refs=("leaf",),
    )

    def _macro_runner(inputs: Mapping[str, Any], invoke_child: Callable[..., SubPlaybookReceipt]) -> dict[str, Any]:
        child = invoke_child(
            SubPlaybookAnchor(
                target_playbook_id="mid",
                target_version=1,
                target_sha256=mid_sha,
                input_bindings={"value": "{{seed}}"},
            )
        )
        return {"final": child.outputs["result"] * 10}

    composer.register(
        "macro",
        _macro_runner,
        contract=macro_contract,
        version=1,
        sha256=macro_sha,
        child_refs=("mid",),
    )

    # 1. Graph validation
    graph_info = composer.validate_graph()
    assert graph_info["acyclic"] is True
    assert graph_info["depths"] == {"leaf": 0, "macro": 2, "mid": 1}

    # 2. First invocation (cache miss)
    macro_anchor = SubPlaybookAnchor(
        target_playbook_id="macro",
        target_version=1,
        target_sha256=macro_sha,
        input_bindings={"seed": "{{input.seed}}"},
    )
    r1 = composer.invoke(macro_anchor, {"input": {"seed": 5}})
    assert r1.status == "ok"
    assert r1.cache_hit is False
    assert r1.outputs["final"] == 110  # ((5 * 2) + 1) * 10

    # 3. Second invocation (cache hit)
    r2 = composer.invoke(macro_anchor, {"input": {"seed": 5}})
    assert r2.cache_hit is True
    assert r2.estimated_cost_usd == 0.0
    assert r2.outputs["final"] == 110

    # 4. Cycle rejection
    cycle_rejected = False
    cyc_composer = SubPlaybookComposer()
    cyc_composer.register("a", lambda _: {}, child_refs=("b",))
    cyc_composer.register("b", lambda _: {}, child_refs=("a",))
    try:
        cyc_composer.validate_graph()
    except SubPlaybookCycleError:
        cycle_rejected = True
    assert cycle_rejected

    # 5. SHA-256 integrity mismatch rejection
    integrity_rejected = False
    bad_anchor = SubPlaybookAnchor(
        target_playbook_id="leaf",
        target_version=1,
        target_sha256="0" * 64,
        input_bindings={"x": 3},
    )
    try:
        composer.invoke(bad_anchor, {})
    except PlaybookIntegrityError:
        integrity_rejected = True
    assert integrity_rejected

    # 6. parse_immutable_ref roundtrip
    ref_hex = "a" * 64
    p1, d1 = parse_immutable_ref(f"demo@sha256:{ref_hex}")
    p2, d2 = parse_immutable_ref(f"demo@{ref_hex}")
    assert (p1, d1) == ("demo", ref_hex)
    assert (p2, d2) == ("demo", ref_hex)

    return {
        "ok": True,
        "graph": graph_info,
        "binding_output_final": r1.outputs["final"],
        "cache_miss_hit": [r1.cache_hit, r2.cache_hit],
        "cache_hit_cost_usd": r2.estimated_cost_usd,
        "cycle_rejected": cycle_rejected,
        "integrity_mismatch_rejected": integrity_rejected,
        "parse_immutable_ref_ok": True,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sub-playbook composition self-probe")
    parser.add_argument("--verify-live", action="store_true", help="Run live self-verification")
    args = parser.parse_args(argv)
    if args.verify_live:
        try:
            receipt = _run_verify_live()
        except Exception as exc:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, indent=2))
            return 1
        print(json.dumps(receipt, indent=2))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
