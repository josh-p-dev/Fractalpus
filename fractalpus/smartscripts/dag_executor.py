"""Hybrid ``smartscript.v2`` DAG Executor.

Pure-stdlib + in-package SSOT imports implementing:
- Dependency-resolved parallel wave scheduling (``compute_execution_waves``)
  using OS-RAM-adaptive concurrency (``resolve_adaptive_concurrency``) with
  zero invented hard caps.
- Fail-closed G1–G6 circuit breakers and Tier-B action blocking.
- Tier-0 deterministic execution (callables, argv-list subprocesses without
  shell invocation, ref lookup).
- Tier-1 local control flow (``seq``, ``parallel``, ``branch``, ``map``,
  ``try_fallback``).
- Tier-2 hosted System-1 Jev calls (``ask_s1_pack`` with budget ledger
  accounting and conformal tri-state gating).
- Tier-3 System-2 escalation via dynamic ``resolve_escalate_s2_route``.
- G8 safe-direction verdict reduction and atomic JSONL receipt emission.
- CLI self-probe: ``python -B -m fractalpus.smartscripts.dag_executor --verify-live``.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, is_dataclass
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import types
from typing import Any
import urllib.error
import urllib.request
import uuid

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import (
    TRACE_MAX_ABORTS,
    TraceAbortTracker,
    _utc_now_iso,
)
from fractalpus.smartscripts.breakers import (
    BreakerResult,
    check_g1_preflight,
    check_g2_retry_cause,
    check_g3_freshness_contract,
    check_g4_author_loop,
    check_g5_worktree_hygiene,
    check_g6_payload_merge_gate,
    fingerprint_cause,
    fingerprint_diff,
)
from fractalpus.smartscripts.dag import (
    DEFAULT_EMBEDDED_S2_MODEL,
    DagNode,
    DagPlan,
    DagValidationError,
    canonical_hash,
    canonical_json_dumps,
    compile_dag,
    lift_plan,
    reduce_g8_verdicts,
    resolve_adaptive_concurrency,
    resolve_embedded_s2_default_model,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
    JevS1Decision,
    ask_s1_pack,
    decide_tri_state,
)
from fractalpus.smartscripts.native_portal_bridge import (
    ParityReceipt,
    PortalStepReceipt,
    execute_v2_s0_node,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    HybridNodeAnchor,
    is_tier_b_blocked_step,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "EMBEDDED_S2_INPUT_USD_PER_1M",
    "EMBEDDED_S2_OUTPUT_USD_PER_1M",
    "OPENROUTER_CHAT_COMPLETIONS_URL",
    "estimate_embedded_s2_cost_usd",
    "DagExecutionError",
    "TierBBlockedError",
    "BreakerTrippedError",
    "NodeExecutionReceipt",
    "SmartScriptDagReceipt",
    "compute_execution_waves",
    "HybridDagExecutor",
    "main",
]

EMBEDDED_S2_INPUT_USD_PER_1M: float = 0.02
EMBEDDED_S2_OUTPUT_USD_PER_1M: float = 0.10
OPENROUTER_CHAT_COMPLETIONS_URL: str = "https://openrouter.ai/api/v1/chat/completions"

_EMBEDDED_S2_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
)


def estimate_embedded_s2_cost_usd(
    input_tokens: int,
    output_tokens: int = 0,
    *,
    cache_hit: bool = False,
) -> float:
    """Estimate embedded S2 (OpenRouter DeepSeek V4.1/1214) cost in USD."""
    if cache_hit:
        return 0.0
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    cost = (
        (in_tok * EMBEDDED_S2_INPUT_USD_PER_1M / 1_000_000.0)
        + (out_tok * EMBEDDED_S2_OUTPUT_USD_PER_1M / 1_000_000.0)
    )
    return round(cost, 10)


def _redact_embedded_s2_text(text: str) -> str:
    result = text
    for pat, repl in _EMBEDDED_S2_SECRET_PATTERNS:
        result = pat.sub(repl, result)
    return result


def _load_openrouter_api_key() -> str | None:
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if isinstance(env_key, str) and env_key.strip():
        return env_key.strip()
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if secrets_path.is_file():
        try:
            data = json.loads(secrets_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                for key_name in ("OPENROUTER_API_KEY", "openrouter_api_key"):
                    val = data.get(key_name)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except (OSError, ValueError):
            pass
    return None


def _invoke_openrouter_embedded_s2(
    *,
    prompt: str,
    system_prompt: str | None = None,
    model: str = DEFAULT_EMBEDDED_S2_MODEL,
    max_tokens: int | None = None,
    temperature: float | None = None,
    output_schema: Any = "text",
    base_url: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Call embedded S2 via ``fractalpus.intel.openrouter_client`` if present, else stdlib HTTP."""
    redacted_prompt = _redact_embedded_s2_text(prompt)
    redacted_system = _redact_embedded_s2_text(system_prompt) if system_prompt else None

    # 1. Dynamic delegation to fractalpus.intel.openrouter_client when installed (Y-1 lane)
    if base_url is None and not os.environ.get("OPENROUTER_BASE_URL"):
        try:
            import importlib

            or_mod = importlib.import_module("fractalpus.intel.openrouter_client")
            chat_fn = getattr(or_mod, "chat_completion", None) or getattr(or_mod, "complete", None)
            if callable(chat_fn):
                return dict(
                    chat_fn(
                        prompt=redacted_prompt,
                        system_prompt=redacted_system,
                        model=model,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                )
        except ImportError:
            pass

    # 2. Pure-stdlib OpenRouter HTTP transport fallback
    api_key = _load_openrouter_api_key()
    if not api_key:
        return {
            "status": "unconfigured",
            "reason": "OPENROUTER_API_KEY missing",
            "model": model,
        }

    url = (
        base_url
        or os.environ.get("OPENROUTER_BASE_URL")
        or OPENROUTER_CHAT_COMPLETIONS_URL
    )
    messages: list[dict[str, str]] = []
    if redacted_system:
        messages.append({"role": "system", "content": redacted_system})
    messages.append({"role": "user", "content": redacted_prompt})

    provider_cfg: dict[str, Any] = {"sort": "price", "allow_fallbacks": True}
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if output_schema == "json_object" or isinstance(output_schema, Mapping):
        payload["response_format"] = {"type": "json_object"}
        provider_cfg["require_parameters"] = True
    payload["provider"] = provider_cfg

    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Title": "Fractalpus SmartScripts Embedded-S2",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
            "model": model,
        }

    choices = raw_resp.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], Mapping):
        msg = choices[0].get("message") or {}
        if isinstance(msg, Mapping):
            content = str(msg.get("content") or "")
    usage = raw_resp.get("usage") or {}
    in_tok = int(usage.get("prompt_tokens", 0) or 0)
    out_tok = int(usage.get("completion_tokens", 0) or 0)
    return {
        "status": "ok",
        "content": content,
        "model": str(raw_resp.get("model") or model),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "cache_hit": bool(raw_resp.get("cache_hit", False)),
    }


def _parse_json_output(raw_text: str) -> tuple[bool, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        return True, json.loads(text)
    except ValueError:
        return False, None

# Re-export referenced helpers cleanly so callers can inspect them if needed.
_UNUSED_SSOT_REFS = (
    BreakerResult,
    ConformalGate,
    JevS1Decision,
    compile_dag,
    canonical_hash,
    canonical_json_dumps,
    decide_tri_state,
    fingerprint_cause,
    fingerprint_diff,
)


class DagExecutionError(RuntimeError):
    """Base exception raised when a ``smartscript.v2`` DAG execution fails."""


class TierBBlockedError(DagExecutionError):
    """Raised when a DAG node matches a Tier-B restricted action pattern."""


class BreakerTrippedError(DagExecutionError):
    """Raised when a G1–G6 circuit breaker trips and fail-closed raising is enabled."""

    def __init__(self, message: str, *, breaker_result: BreakerResult) -> None:
        super().__init__(message)
        self.breaker_result = breaker_result


@dataclass
class NodeExecutionReceipt:
    """Structured execution receipt for a single DAG node."""

    node_id: str
    node_kind: str
    wave_index: int
    execution_tier: str
    status: str
    latency_ms: float
    tokens_used: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    jev_call_id: str | None = None
    jev_model_id: str | None = None
    model_id: str | None = None
    tri_state: str | None = None
    breaker_results: list[dict[str, Any]] = field(default_factory=list)
    output: Any = None
    error: str | None = None
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "node_kind": self.node_kind,
            "wave_index": self.wave_index,
            "execution_tier": self.execution_tier,
            "status": self.status,
            "latency_ms": round(float(self.latency_ms), 4),
            "tokens_used": int(self.tokens_used),
            "input_tokens": int(self.input_tokens),
            "output_tokens": int(self.output_tokens),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "jev_call_id": self.jev_call_id,
            "jev_model_id": self.jev_model_id,
            "model_id": self.model_id,
            "tri_state": self.tri_state,
            "breaker_results": list(self.breaker_results),
            "output": self.output,
            "error": self.error,
            "cache_hit": bool(self.cache_hit),
        }


@dataclass
class SmartScriptDagReceipt:
    """Aggregate execution receipt for a full ``smartscript.v2`` DAG run."""

    plan_id: str
    plan_hash: str
    status: str
    started_at_utc: str
    finished_at_utc: str
    total_latency_ms: float
    adaptive_concurrency: dict[str, Any]
    wave_count: int
    node_receipts: list[NodeExecutionReceipt]
    breaker_results: list[dict[str, Any]]
    schema_version: str = "smartscript.dag_receipt.v1"
    g8_verdict: dict[str, Any] | None = None
    total_tokens_used: int = 0
    total_estimated_cost_usd: float = 0.0
    pricing_basis: str = HOSTED_JEV_PRICING_BASIS
    hosted_jev_calls: int = 0
    tier3_escalations: int = 0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "plan_hash": self.plan_hash,
            "status": self.status,
            "started_at_utc": self.started_at_utc,
            "finished_at_utc": self.finished_at_utc,
            "total_latency_ms": round(float(self.total_latency_ms), 4),
            "adaptive_concurrency": dict(self.adaptive_concurrency),
            "wave_count": int(self.wave_count),
            "node_receipts": [r.to_dict() for r in self.node_receipts],
            "breaker_results": list(self.breaker_results),
            "g8_verdict": self.g8_verdict,
            "total_tokens_used": int(self.total_tokens_used),
            "total_estimated_cost_usd": round(float(self.total_estimated_cost_usd), 10),
            "pricing_basis": self.pricing_basis,
            "hosted_jev_calls": int(self.hosted_jev_calls),
            "tier3_escalations": int(self.tier3_escalations),
            "error": self.error,
        }

    def to_jsonl_line(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    def write_jsonl(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(self.to_jsonl_line() + "\n")
        return target


def compute_execution_waves(plan: DagPlan) -> list[tuple[DagNode, ...]]:
    """Group DAG nodes into dependency-resolved parallel execution waves.

    Every dependency of a node appears in a strictly earlier wave.
    Raises ``DagValidationError`` if there is an unresolved dependency or cycle.
    """
    node_map: dict[str, DagNode] = {node.id: node for node in plan.nodes}
    if not node_map:
        return []

    remaining: dict[str, set[str]] = {}
    for node in plan.nodes:
        deps = set(node.depends_on)
        missing = deps - set(node_map.keys())
        if missing:
            raise DagValidationError(
                f"Node {node.id!r} references missing dependencies: {sorted(missing)}"
            )
        remaining[node.id] = deps

    waves: list[tuple[DagNode, ...]] = []
    order_index = {node.id: idx for idx, node in enumerate(plan.nodes)}

    while remaining:
        ready = sorted(
            (nid for nid, deps in remaining.items() if not deps),
            key=lambda nid: order_index[nid],
        )
        if not ready:
            cycle_nodes = sorted(remaining.keys())
            raise DagValidationError(
                f"Unresolved dependency cycle detected among nodes: {cycle_nodes}"
            )
        waves.append(tuple(node_map[nid] for nid in ready))
        ready_set = set(ready)
        for nid in ready:
            del remaining[nid]
        for deps in remaining.values():
            deps.difference_update(ready_set)

    return waves


def _extract_hybrid_anchor(node: DagNode) -> HybridNodeAnchor | None:
    raw = node.spec.get("hybrid_anchor")
    if isinstance(raw, HybridNodeAnchor):
        return raw
    if isinstance(raw, Mapping) and "node_tier" in raw:
        try:
            return HybridNodeAnchor(
                node_tier=str(raw["node_tier"]),
                prompt_template=str(raw.get("prompt_template", "")),
                expected_schema=dict(raw.get("expected_schema", {}))
                if isinstance(raw.get("expected_schema"), Mapping)
                else {},
                confidence_threshold=float(raw.get("confidence_threshold", 0.8)),
                model_id=str(raw.get("model_id", HOSTED_JEV_MODEL_ID)),
                fallback_to_system2=bool(raw.get("fallback_to_system2", True)),
            )
        except Exception:
            return None
    return None


def _build_step_proxy(node: DagNode, hybrid_anchor: HybridNodeAnchor | None) -> types.SimpleNamespace:
    metadata = node.spec.get("metadata", {})
    return types.SimpleNamespace(
        action=node.kind,
        params=node.spec,
        metadata=metadata if isinstance(metadata, Mapping) else {},
        desktop_anchor=None,
        browser_anchor=None,
        cli_anchor=None,
        sub_playbook_anchor=None,
        hybrid_anchor=hybrid_anchor,
    )


def _invoke_callable(fn: Callable[..., Any], context: Mapping[str, Any]) -> Any:
    try:
        return fn(context)
    except TypeError:
        return fn()


def _invoke_portal_verb_handler(
    fn: Callable[..., Any],
    params: Mapping[str, Any],
    context: Mapping[str, Any],
) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(params, context)

    params_list = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params_list):
        return fn(params, context)
    pos_args = [
        p
        for p in params_list
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(pos_args) >= 2:
        return fn(params, context)
    if len(pos_args) == 1:
        return fn(params)
    return fn()


def _extract_portal_verb_params(spec: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    if isinstance(spec.get("inputs"), Mapping):
        params.update(spec["inputs"])
    if isinstance(spec.get("input_bindings"), Mapping):
        params.update(spec["input_bindings"])
    if isinstance(spec.get("params"), Mapping):
        params.update(spec["params"])
    return params


def _extract_g8_verdicts(value: Any) -> list[str]:
    found: list[str] = []
    if isinstance(value, Mapping):
        for key in ("g8_verdict", "verdict"):
            v = value.get(key)
            if isinstance(v, str) and v.lower() in {"proceed", "escalate", "hold", "revise"}:
                found.append(v.lower())
        vs = value.get("verdicts")
        if isinstance(vs, Sequence) and not isinstance(vs, (str, bytes)):
            for item in vs:
                if isinstance(item, str) and item.lower() in {"proceed", "escalate", "hold", "revise"}:
                    found.append(item.lower())
    return found


def _evaluate_condition(cond: Any, context: Mapping[str, Any], outputs: Mapping[str, Any]) -> Any:
    if callable(cond):
        try:
            return cond(context, outputs)
        except TypeError:
            return cond(context)
    if isinstance(cond, str):
        if cond in context:
            return context[cond]
        if cond in outputs:
            return outputs[cond]
        return cond
    if isinstance(cond, bool):
        return cond
    return cond


class HybridDagExecutor:
    """Executes ``smartscript.v2`` Hybrid DAG plans with fail-closed breakers and receipts."""

    def __init__(
        self,
        *,
        callables: Mapping[str, Callable[..., Any]] | None = None,
        subplaybook_executor: Callable[..., Any] | None = None,
        subplaybook_composer: Any | None = None,
        s2_handler: Callable[..., Any] | None = None,
        embedded_s2_fn: Callable[..., dict[str, Any]] | None = None,
        agentic_engine: Any | None = None,
        openrouter_base_url: str | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        budget_ledger: BudgetLedger | None = None,
        conformal_gate: ConformalGate | None = None,
        requested_concurrency: int | None = None,
        receipt_path: str | Path | None = None,
        raise_on_block: bool = False,
        worktree_path: str | Path | None = None,
        required_paths: Sequence[str | Path] = (),
        required_commands: Sequence[str] = ("git",),
        require_python: bool = True,
        min_free_bytes: int | None = None,
        tracker: TraceAbortTracker | None = None,
        cause_counts: Mapping[str, int] | None = None,
        max_aborts: int = TRACE_MAX_ABORTS,
        max_same_cause: int | None = None,
        contract_payload: Mapping[str, Any] | None = None,
        contract_required_keys: Sequence[str] = (),
        contract_timestamp_iso: str | None = None,
        contract_max_age_s: float | None = None,
        cli_path: str | Path | None = None,
        expected_subcommands: Sequence[str] | None = None,
        lock_path: str | Path | None = None,
        lock_pid: int | None = None,
        forbidden_paths: Sequence[str | Path] = (),
        repo_root: str | Path | None = None,
        base_ref: str | None = None,
        head_ref: str | None = None,
        raw_payload: str | bytes | Mapping[str, Any] | None = None,
        payload_required_keys: Sequence[str] = (),
        payload_max_bytes: int | None = None,
        outage_tracker: TraceAbortTracker | None = None,
        branch_name: str | None = None,
        disallowed_branches: Sequence[str] = ("main", "master"),
        conflict_probe: Mapping[str, Any] | None = None,
        gate_exit_codes: Mapping[str, int] | None = None,
        budget_scope: str = "daily_jev",
        cerebellum_dir: str | Path | None = None,
        dry_run: bool = False,
        record_trajectories: bool = True,
    ) -> None:
        self.callables = dict(callables or {})
        self.subplaybook_executor = subplaybook_executor
        self.subplaybook_composer = subplaybook_composer
        self.s2_handler = s2_handler
        self.embedded_s2_fn = embedded_s2_fn
        self.agentic_engine = agentic_engine
        self.openrouter_base_url = openrouter_base_url
        self.ask_pack_fn = ask_pack_fn
        self.budget_ledger = budget_ledger
        self.conformal_gate = conformal_gate
        self.requested_concurrency = requested_concurrency
        self.receipt_path = Path(receipt_path) if receipt_path is not None else None
        self.raise_on_block = bool(raise_on_block)
        self.worktree_path = worktree_path
        self.required_paths = tuple(required_paths)
        self.required_commands = tuple(required_commands)
        self.require_python = bool(require_python)
        self.min_free_bytes = min_free_bytes
        self.tracker = tracker
        self.cause_counts = cause_counts
        self.max_aborts = int(max_aborts)
        self.max_same_cause = max_same_cause
        self.contract_payload = contract_payload
        self.contract_required_keys = tuple(contract_required_keys)
        self.contract_timestamp_iso = contract_timestamp_iso
        self.contract_max_age_s = contract_max_age_s
        self.cli_path = cli_path
        self.expected_subcommands = expected_subcommands
        self.lock_path = lock_path
        self.lock_pid = lock_pid
        self.forbidden_paths = tuple(forbidden_paths)
        self.repo_root = repo_root
        self.base_ref = base_ref
        self.head_ref = head_ref
        self.raw_payload = raw_payload
        self.payload_required_keys = tuple(payload_required_keys)
        self.payload_max_bytes = payload_max_bytes
        self.outage_tracker = outage_tracker
        self.branch_name = branch_name
        self.disallowed_branches = tuple(disallowed_branches)
        self.conflict_probe = conflict_probe
        self.gate_exit_codes = gate_exit_codes
        self.budget_scope = budget_scope
        self.cerebellum_dir = Path(cerebellum_dir) if cerebellum_dir is not None else None
        self.dry_run = bool(dry_run)
        self.record_trajectories = bool(record_trajectories)

    def _run_preflight_breakers(self) -> list[BreakerResult]:
        results: list[BreakerResult] = []
        g1 = check_g1_preflight(
            worktree_path=self.worktree_path,
            required_paths=self.required_paths,
            required_commands=self.required_commands,
            require_python=self.require_python,
            min_free_bytes=self.min_free_bytes,
        )
        results.append(g1)

        if any(
            x is not None
            for x in (
                self.contract_payload,
                self.contract_timestamp_iso,
                self.contract_max_age_s,
                self.cli_path,
                self.expected_subcommands,
            )
        ) or self.contract_required_keys:
            results.append(
                check_g3_freshness_contract(
                    payload=self.contract_payload,
                    required_keys=self.contract_required_keys,
                    timestamp_iso=self.contract_timestamp_iso,
                    max_age_s=self.contract_max_age_s,
                    cli_path=self.cli_path,
                    expected_subcommands=self.expected_subcommands,
                )
            )

        if any(
            x is not None
            for x in (self.lock_path, self.lock_pid, self.repo_root, self.base_ref, self.head_ref)
        ) or self.forbidden_paths:
            results.append(
                check_g5_worktree_hygiene(
                    lock_path=self.lock_path,
                    lock_pid=self.lock_pid,
                    forbidden_paths=self.forbidden_paths,
                    repo_root=self.repo_root,
                    base_ref=self.base_ref,
                    head_ref=self.head_ref,
                )
            )

        if any(
            x is not None
            for x in (
                self.raw_payload,
                self.payload_max_bytes,
                self.outage_tracker,
                self.branch_name,
                self.conflict_probe,
                self.gate_exit_codes,
            )
        ) or self.payload_required_keys:
            results.append(
                check_g6_payload_merge_gate(
                    raw_payload=self.raw_payload,
                    required_keys=self.payload_required_keys,
                    max_bytes=self.payload_max_bytes,
                    outage_tracker=self.outage_tracker,
                    branch_name=self.branch_name,
                    disallowed_branches=self.disallowed_branches,
                    conflict_probe=self.conflict_probe,
                    gate_exit_codes=self.gate_exit_codes,
                )
            )

        return results

    def _finalize_receipt(
        self,
        *,
        plan: DagPlan,
        status: str,
        started_at_utc: str,
        t0: float,
        adaptive_concurrency: dict[str, Any],
        wave_count: int,
        node_receipts: list[NodeExecutionReceipt],
        breaker_results: list[dict[str, Any]],
        g8_verdict: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> SmartScriptDagReceipt:
        total_latency_ms = (time.perf_counter() - t0) * 1000.0
        total_tokens = sum(r.tokens_used for r in node_receipts)
        total_cost = sum(r.estimated_cost_usd for r in node_receipts)
        hosted_jev_calls = sum(1 for r in node_receipts if r.execution_tier == "tier2_jev_s1")
        tier3_escalations = sum(
            1 for r in node_receipts if r.execution_tier == "tier3_escalate_s2" or r.status == "escalated"
        )
        plan_hash = getattr(plan, "plan_hash", None) or canonical_hash(plan.to_dict())
        receipt = SmartScriptDagReceipt(
            plan_id=plan.plan_id,
            plan_hash=str(plan_hash),
            status=status,
            started_at_utc=started_at_utc,
            finished_at_utc=_utc_now_iso(),
            total_latency_ms=total_latency_ms,
            adaptive_concurrency=adaptive_concurrency,
            wave_count=wave_count,
            node_receipts=node_receipts,
            breaker_results=breaker_results,
            g8_verdict=g8_verdict,
            total_tokens_used=total_tokens,
            total_estimated_cost_usd=total_cost,
            pricing_basis=HOSTED_JEV_PRICING_BASIS,
            hosted_jev_calls=hosted_jev_calls,
            tier3_escalations=tier3_escalations,
            error=error,
        )
        if self.receipt_path is not None:
            receipt.write_jsonl(self.receipt_path)
        if not self.dry_run and status == "ok":
            target_dir = self._resolve_private_cerebellum_dir()
            if target_dir is not None:
                if self.receipt_path is None:
                    try:
                        target_dir.mkdir(parents=True, exist_ok=True)
                        with (target_dir / "exec_receipts.jsonl").open("a", encoding="utf-8") as fh:
                            fh.write(receipt.to_jsonl_line() + "\n")
                    except Exception:
                        pass
                if self.record_trajectories:
                    try:
                        from fractalpus.cul.cerebellum_daemon import LiveTrajectoryRecorder
                        from fractalpus.smartscripts.trajectory_cerebellum import (
                            ActionTrajectory,
                            TrajectoryStep,
                        )

                        steps: list[TrajectoryStep] = []
                        for idx, nr in enumerate(node_receipts):
                            if nr.execution_tier == "tier2_jev_s1":
                                modality, action = "system1_judge", "judge"
                            elif nr.execution_tier == "tier3_escalate_s2":
                                modality, action = "system2_escalate", "escalate"
                            elif nr.execution_tier == "tier_2_5_embedded_s2":
                                modality, action = "system2_escalate", "solve"
                            elif nr.execution_tier == "tier_2_5_agentic_explore":
                                modality, action = "system2_escalate", "explore"
                            elif nr.node_kind == "call":
                                modality, action = "smartscript", "call"
                            else:
                                # Align with runtime_cells/executor.py so CerebellumDistillerDaemon
                                # accepts deterministic DAG steps instead of quarantining them.
                                modality, action = "cli", "exec"
                            if isinstance(nr.output, Mapping):
                                outputs_dict = dict(nr.output)
                            elif nr.output is None:
                                outputs_dict = {}
                            else:
                                outputs_dict = {"result": nr.output}
                            steps.append(
                                TrajectoryStep(
                                    step_index=idx,
                                    modality=modality,
                                    action=action,
                                    params={"node_id": nr.node_id, "node_kind": nr.node_kind, "wave_index": nr.wave_index},
                                    outputs=outputs_dict,
                                    latency_ms=float(nr.latency_ms),
                                    tokens_used=int(nr.tokens_used),
                                    succeeded=(nr.status in {"ok", "verified_noop"}),
                                    metadata={"execution_tier": nr.execution_tier},
                                )
                            )
                        traj = ActionTrajectory(
                            trajectory_id=f"{plan.plan_id}:{str(plan_hash)[:12]}:{uuid.uuid4().hex[:8]}",
                            workflow_name=str(plan.plan_id),
                            steps=steps,
                            verified=True,
                            provenance="live_execution",
                            source_tier="hybrid_dag",
                            total_latency_ms=float(total_latency_ms),
                            total_tokens=int(total_tokens),
                            timestamp_utc=receipt.finished_at_utc,
                            metadata={
                                "plan_hash": str(plan_hash),
                                "wave_count": int(wave_count),
                                "status": status,
                            },
                        )
                        recorder = LiveTrajectoryRecorder(
                            state_dir=target_dir,
                            repo_root=self.repo_root,
                        )
                        recorder.record_trajectory(traj)
                    except Exception:
                        pass
        return receipt

    def _resolve_private_cerebellum_dir(self) -> Path | None:
        if self.cerebellum_dir is not None:
            candidate = Path(self.cerebellum_dir)
        elif self.repo_root is not None:
            candidate = Path(self.repo_root) / ".ops" / "cerebellum"
        else:
            candidate = Path(".ops") / "cerebellum"

        try:
            resolved = candidate.resolve()
        except OSError:
            return None

        if ".ops" in resolved.parts:
            return candidate

        repo_base = Path(self.repo_root).resolve() if self.repo_root is not None else Path.cwd().resolve()
        try:
            resolved.relative_to(repo_base)
            return None
        except ValueError:
            return candidate

    def _resolve_portal_verb_handler(self, verb_id: str) -> Callable[..., Any] | None:
        if verb_id in self.callables and callable(self.callables[verb_id]):
            return self.callables[verb_id]
        try:
            from fractalpus.smartscripts.auto_composer import get_portal_verb_handler

            handler = get_portal_verb_handler(verb_id)
            if callable(handler):
                return handler
        except Exception:
            return None
        return None

    def execute(
        self,
        plan: DagPlan | Mapping[str, Any],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> SmartScriptDagReceipt:
        t0 = time.perf_counter()
        started_at_utc = _utc_now_iso()
        dag_plan = lift_plan(plan) if isinstance(plan, Mapping) else plan
        ctx: dict[str, Any] = dict(context or {})

        adaptive_concurrency = resolve_adaptive_concurrency(requested=self.requested_concurrency)
        effective_workers = max(1, int(adaptive_concurrency.get("effective_concurrency", 1)))

        preflight_results = self._run_preflight_breakers()
        all_breaker_dicts = [r.to_dict() for r in preflight_results]
        for br in preflight_results:
            if br.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(
                        f"Preflight breaker {br.breaker} tripped: {br.reason}",
                        breaker_result=br,
                    )
                return self._finalize_receipt(
                    plan=dag_plan,
                    status="blocked",
                    started_at_utc=started_at_utc,
                    t0=t0,
                    adaptive_concurrency=adaptive_concurrency,
                    wave_count=0,
                    node_receipts=[],
                    breaker_results=all_breaker_dicts,
                    error=br.reason,
                )

        waves = compute_execution_waves(dag_plan)
        node_receipts: list[NodeExecutionReceipt] = []
        outputs: dict[str, Any] = {}
        completed_ids: set[str] = set()
        skipped_ids: set[str] = set()
        g8_verdicts_collected: list[str] = []

        for wave_index, wave_nodes in enumerate(waves):
            if len(wave_nodes) == 1:
                wave_results = [
                    self._execute_node(
                        wave_nodes[0],
                        wave_index=wave_index,
                        context=ctx,
                        outputs=outputs,
                        completed_ids=completed_ids,
                        skipped_ids=skipped_ids,
                    )
                ]
            else:
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    futures = [
                        pool.submit(
                            self._execute_node,
                            node,
                            wave_index=wave_index,
                            context=dict(ctx),
                            outputs=dict(outputs),
                            completed_ids=set(completed_ids),
                            skipped_ids=set(skipped_ids),
                        )
                        for node in wave_nodes
                    ]
                    wave_results = [f.result() for f in futures]

            for node, (receipt, new_skips) in zip(wave_nodes, wave_results):
                node_receipts.append(receipt)
                all_breaker_dicts.extend(receipt.breaker_results)
                outputs[node.id] = receipt.output
                if receipt.status in {"ok", "verified_noop"}:
                    completed_ids.add(node.id)
                if new_skips:
                    skipped_ids.update(new_skips)
                g8_verdicts_collected.extend(_extract_g8_verdicts(node.spec))
                g8_verdicts_collected.extend(_extract_g8_verdicts(receipt.output))

        g8_summary: dict[str, Any] | None = None
        if g8_verdicts_collected:
            reduced = reduce_g8_verdicts(g8_verdicts_collected)
            g8_summary = reduced.to_dict() if hasattr(reduced, "to_dict") else dict(reduced)  # type: ignore[arg-type]

        statuses = {r.status for r in node_receipts}
        if "error" in statuses:
            overall = "error"
        elif "blocked" in statuses:
            overall = "blocked"
        elif "escalated" in statuses:
            overall = "escalated"
        else:
            overall = "ok"

        return self._finalize_receipt(
            plan=dag_plan,
            status=overall,
            started_at_utc=started_at_utc,
            t0=t0,
            adaptive_concurrency=adaptive_concurrency,
            wave_count=len(waves),
            node_receipts=node_receipts,
            breaker_results=all_breaker_dicts,
            g8_verdict=g8_summary,
        )

    def _execute_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        outputs: Mapping[str, Any],
        completed_ids: set[str],
        skipped_ids: set[str],
    ) -> tuple[NodeExecutionReceipt, set[str]]:
        t0 = time.perf_counter()
        new_skips: set[str] = set()
        node_breakers: list[dict[str, Any]] = []

        if node.id in skipped_ids:
            return (
                NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier0_det",
                    status="skipped",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                ),
                new_skips,
            )

        hybrid_anchor = _extract_hybrid_anchor(node)
        step_proxy = _build_step_proxy(node, hybrid_anchor)
        blocked, block_reason = is_tier_b_blocked_step(step_proxy)
        if blocked:
            if self.raise_on_block:
                raise TierBBlockedError(
                    f"Node {node.id!r} blocked by Tier-B gate: {block_reason}"
                )
            return (
                NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier0_det",
                    status="blocked",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    error=block_reason,
                ),
                new_skips,
            )

        # G4 author loop check
        diff_hashes = node.spec.get("diff_hashes", context.get("diff_hashes"))
        already_satisfied = bool(
            node.spec.get("already_satisfied", context.get("already_satisfied", False))
        )
        if diff_hashes is not None or already_satisfied:
            g4 = check_g4_author_loop(
                diff_hashes=tuple(diff_hashes) if diff_hashes is not None else (),
                already_satisfied=already_satisfied,
            )
            node_breakers.append(g4.to_dict())
            if g4.status == "VERIFIED_NOOP":
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier0_det",
                        status="verified_noop",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        output={"exit_code": 0, "status": "VERIFIED_NOOP"},
                    ),
                    new_skips,
                )
            if g4.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(
                        f"Node {node.id!r} tripped G4: {g4.reason}",
                        breaker_result=g4,
                    )
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier0_det",
                        status="blocked",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        error=g4.reason,
                    ),
                    new_skips,
                )

        # G2 retry-cause check
        cause_sig = node.spec.get("cause_signature", context.get("cause_signature"))
        if self.tracker is not None or cause_sig is not None or self.cause_counts is not None:
            g2 = check_g2_retry_cause(
                tracker=self.tracker,
                cause_signature=str(cause_sig) if cause_sig is not None else None,
                cause_counts=self.cause_counts,
                max_aborts=self.max_aborts,
                max_same_cause=self.max_same_cause,
            )
            node_breakers.append(g2.to_dict())
            if g2.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(
                        f"Node {node.id!r} tripped G2: {g2.reason}",
                        breaker_result=g2,
                    )
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier0_det",
                        status="blocked",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        error=g2.reason,
                    ),
                    new_skips,
                )

        # Dispatch by node kind / hybrid anchor tier
        try:
            if node.kind == "jev_s1" or (
                hybrid_anchor is not None and hybrid_anchor.node_tier == "system1_jev"
            ):
                receipt = self._run_jev_s1_node(
                    node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0
                )
                return receipt, new_skips

            if node.kind == "embedded_s2":
                receipt = self._run_embedded_s2_node(
                    node,
                    wave_index=wave_index,
                    context=context,
                    outputs=outputs,
                    node_breakers=node_breakers,
                    t0=t0,
                )
                return receipt, new_skips

            if node.kind == "agentic_explore":
                receipt = self._run_agentic_explore_node(
                    node,
                    wave_index=wave_index,
                    context=context,
                    outputs=outputs,
                    node_breakers=node_breakers,
                    t0=t0,
                )
                return receipt, new_skips

            if node.kind == "escalate_s2":
                receipt = self._run_escalate_s2_node(
                    node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0
                )
                return receipt, new_skips

            if node.kind == "det":
                out = self._run_det_node(node, context)
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier0_det",
                        status="ok",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        output=out,
                    ),
                    new_skips,
                )

            if node.kind == "call":
                out, err, meta = self._run_call_node(node, context)
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="subplaybook",
                        status="error" if err else "ok",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        tokens_used=int(meta.get("tokens_used", 0)),
                        estimated_cost_usd=float(meta.get("estimated_cost_usd", 0.0)),
                        breaker_results=node_breakers,
                        output=out,
                        error=err,
                        cache_hit=bool(meta.get("cache_hit", False)),
                    ),
                    new_skips,
                )

            if node.kind == "seq":
                children = list(node.spec.get("children", ()))
                done = [c for c in children if c in completed_ids]
                pending = [c for c in children if c not in completed_ids]
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier1_local",
                        status="ok",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        output={"children": children, "completed": done, "pending": pending},
                    ),
                    new_skips,
                )

            if node.kind == "parallel":
                req = node.spec.get("requested_concurrency", self.requested_concurrency)
                meta = resolve_adaptive_concurrency(requested=req)
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier1_local",
                        status="ok",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        output={"adaptive_concurrency": meta},
                    ),
                    new_skips,
                )

            if node.kind == "branch":
                routes = node.spec.get("routes", {})
                cond = node.spec.get("condition")
                val = _evaluate_condition(cond, context, outputs)
                selected_key = str(val)
                selected_target = routes.get(selected_key) if isinstance(routes, Mapping) else None
                if isinstance(routes, Mapping):
                    for key, target in routes.items():
                        if str(key) != selected_key and isinstance(target, str) and target != selected_target:
                            new_skips.add(target)
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier1_local",
                        status="ok",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        output={"selected_key": selected_key, "selected_target": selected_target},
                    ),
                    new_skips,
                )

            if node.kind == "map":
                items_key = node.spec.get("items_key", "items")
                items = list(node.spec.get("items", context.get(items_key, ())))
                fn_name = node.spec.get("callable")
                fn = self.callables.get(fn_name) if isinstance(fn_name, str) else None
                mapped = [fn(item) if callable(fn) else item for item in items]
                return (
                    NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier1_local",
                        status="ok",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        breaker_results=node_breakers,
                        output={"items": mapped, "count": len(mapped)},
                    ),
                    new_skips,
                )

            if node.kind == "try_fallback":
                has_committed = bool(node.spec.get("has_committed", False))
                post_commit_deopt = bool(node.spec.get("post_commit_deopt", False))
                primary = node.spec.get("primary")
                fallback = node.spec.get("fallback")
                primary_fn = self.callables.get(primary) if isinstance(primary, str) else None
                fallback_fn = self.callables.get(fallback) if isinstance(fallback, str) else None
                try:
                    if not callable(primary_fn):
                        raise DagExecutionError(f"Primary callable {primary!r} not found")
                    out = _invoke_callable(primary_fn, context)
                    return (
                        NodeExecutionReceipt(
                            node_id=node.id,
                            node_kind=node.kind,
                            wave_index=wave_index,
                            execution_tier="tier1_local",
                            status="ok",
                            latency_ms=(time.perf_counter() - t0) * 1000.0,
                            breaker_results=node_breakers,
                            output={"branch": "primary", "value": out},
                        ),
                        new_skips,
                    )
                except Exception as exc:
                    if has_committed and not post_commit_deopt:
                        raise DagExecutionError(
                            f"Node {node.id!r} failed after commit without post_commit_deopt: {exc}"
                        ) from exc
                    if not callable(fallback_fn):
                        raise
                    out = _invoke_callable(fallback_fn, context)
                    return (
                        NodeExecutionReceipt(
                            node_id=node.id,
                            node_kind=node.kind,
                            wave_index=wave_index,
                            execution_tier="tier1_local",
                            status="ok",
                            latency_ms=(time.perf_counter() - t0) * 1000.0,
                            breaker_results=node_breakers,
                            output={"branch": "fallback", "value": out},
                        ),
                        new_skips,
                    )

            return (
                NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier0_det",
                    status="error",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    breaker_results=node_breakers,
                    error=f"Unsupported node kind: {node.kind!r}",
                ),
                new_skips,
            )
        except (TierBBlockedError, BreakerTrippedError):
            raise
        except Exception as exc:
            return (
                NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier0_det",
                    status="error",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    breaker_results=node_breakers,
                    error=f"{type(exc).__name__}: {exc}",
                ),
                new_skips,
            )

    def _run_det_node(self, node: DagNode, context: Mapping[str, Any]) -> Any:
        spec = node.spec
        if spec.get("use_native_portal") or ("command_argv" in spec and spec["command_argv"] is not None):
            raw_inputs: dict[str, Any] = (
                dict(context.get("inputs", {}))
                if isinstance(context.get("inputs"), Mapping)
                else {}
            )
            if isinstance(spec.get("inputs"), Mapping):
                raw_inputs.update(spec["inputs"])
            receipt = execute_v2_s0_node(
                node,
                inputs=raw_inputs,
                native_bin=spec.get("native_bin"),
                dry_run=bool(spec.get("dry_run", False)),
                prefer_native=bool(spec.get("prefer_native", True)),
                verify_parity=bool(spec.get("verify_parity", False)),
            )
            if isinstance(receipt, ParityReceipt):
                if receipt.native.bucket_a_blocked or receipt.python.bucket_a_blocked:
                    raise DagExecutionError(
                        receipt.native.error or receipt.python.error or "bucket_a_blocked"
                    )
                return {
                    "returncode": receipt.native.exit_code,
                    "stdout": receipt.native.stdout,
                    "stderr": receipt.native.stderr,
                    "engine": receipt.native.engine,
                    "differential_match": receipt.differential_match,
                    "parity_receipt": receipt.to_dict(),
                }
            if isinstance(receipt, PortalStepReceipt):
                if receipt.bucket_a_blocked or (not receipt.ok and receipt.engine == "guard"):
                    raise DagExecutionError(receipt.error or "bucket_a_blocked")
                return {
                    "returncode": receipt.exit_code,
                    "stdout": receipt.stdout,
                    "stderr": receipt.stderr,
                    "engine": receipt.engine,
                    "fallback_used": receipt.fallback_used,
                    "fallback_reason": receipt.fallback_reason,
                    "coerced_inputs": receipt.coerced_inputs,
                }

        explicit_verb = spec.get("portal_verb")
        verb_id_raw = explicit_verb if explicit_verb is not None else spec.get("target_id")
        if isinstance(verb_id_raw, str) and verb_id_raw.strip():
            verb_id = verb_id_raw.strip()
            handler = self._resolve_portal_verb_handler(verb_id)
            if handler is not None:
                return _invoke_portal_verb_handler(
                    handler, _extract_portal_verb_params(spec), context
                )
            if explicit_verb is not None:
                raise DagExecutionError(f"Portal verb {verb_id!r} not registered")

        if "callable" in spec and spec["callable"] is not None:
            name = spec["callable"]
            fn = name if callable(name) else self.callables.get(str(name))
            if not callable(fn):
                raise DagExecutionError(f"Deterministic callable {name!r} not registered")
            return _invoke_callable(fn, context)

        if "command" in spec and spec["command"] is not None:
            cmd = spec["command"]
            argv = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd]
            proc = subprocess.run(
                argv,
                shell=False,
                capture_output=True,
                text=True,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return {
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
            }

        if "ref" in spec:
            return {"ref": spec["ref"]}

        return {"node_id": node.id, "kind": "det"}

    def _run_call_node(
        self, node: DagNode, context: Mapping[str, Any]
    ) -> tuple[Any, str | None, dict[str, Any]]:
        spec = node.spec
        explicit_verb = spec.get("portal_verb")
        verb_id_raw = explicit_verb if explicit_verb is not None else spec.get("target_id")
        if isinstance(verb_id_raw, str) and verb_id_raw.strip():
            verb_id = verb_id_raw.strip()
            handler = self._resolve_portal_verb_handler(verb_id)
            if handler is not None:
                return (
                    _invoke_portal_verb_handler(
                        handler, _extract_portal_verb_params(spec), context
                    ),
                    None,
                    {},
                )
            if explicit_verb is not None:
                return None, f"Portal verb {verb_id!r} not registered", {}

        if self.subplaybook_executor is not None:
            return self.subplaybook_executor(node, context), None, {}
        if self.subplaybook_composer is not None:
            from fractalpus.smartscripts.subplaybook import parse_immutable_ref
            from fractalpus.smartscripts.trajectory_cerebellum import SubPlaybookAnchor

            ref = node.spec.get("ref")
            pid, digest = parse_immutable_ref(str(ref or ""))
            raw_bindings = node.spec.get("input_bindings", {})
            bindings = dict(raw_bindings) if isinstance(raw_bindings, Mapping) else {}
            version = node.spec.get("target_version")
            use_cache = bool(node.spec.get("use_cache", True))
            anchor = SubPlaybookAnchor(
                target_playbook_id=pid,
                target_version=version,
                target_sha256=digest,
                input_bindings=bindings,
            )
            receipt = self.subplaybook_composer.invoke(anchor, context, use_cache=use_cache)
            return (
                receipt.to_dict(),
                None,
                {
                    "cache_hit": bool(receipt.cache_hit),
                    "tokens_used": int(receipt.tokens_used),
                    "estimated_cost_usd": float(receipt.estimated_cost_usd),
                },
            )
        return None, "No subplaybook_composer or subplaybook_executor configured", {}

    def _run_jev_s1_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        node_breakers: list[dict[str, Any]],
        t0: float,
    ) -> NodeExecutionReceipt:
        model_id = str(node.spec.get("model_id", HOSTED_JEV_MODEL_ID))
        state = node.spec.get("state", context.get("state", {}))
        questions = node.spec.get("questions", ())
        try:
            decision = ask_s1_pack(
                state,
                questions,
                model=model_id,
                budget_ledger=self.budget_ledger,
                budget_scope=self.budget_scope,
                conformal_gate=self.conformal_gate,
                ask_pack_fn=self.ask_pack_fn,
            )
        except InsufficientBudgetError as exc:
            return NodeExecutionReceipt(
                node_id=node.id,
                node_kind=node.kind,
                wave_index=wave_index,
                execution_tier="tier2_jev_s1",
                status="blocked",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                jev_model_id=model_id,
                breaker_results=node_breakers,
                error=f"InsufficientBudgetError: {exc}",
            )

        in_tok = int(decision.input_tokens or 0)
        out_tok = int(decision.output_tokens or 0)
        est_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0
        status = "ok"
        tri_state = decision.tri_state
        output: Any = {
            "answer": decision.answer,
            "skipped_reason": decision.skipped_reason,
            "answered_model": decision.answered_model,
        }

        if decision.status == "error" or (
            decision.skipped_reason and decision.answer is None
        ):
            status = "escalated"
            tri_state = "escalate"
            if self.s2_handler is not None:
                route_info = resolve_escalate_s2_route(
                    gear=node.spec.get("gear"),
                    tier=str(node.spec.get("tier", "peer_sniper")),
                )
                output["escalation_route"] = route_info
                output["s2_result"] = self.s2_handler(node, context, route_info)

        return NodeExecutionReceipt(
            node_id=node.id,
            node_kind=node.kind,
            wave_index=wave_index,
            execution_tier="tier2_jev_s1",
            status=status,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            tokens_used=in_tok + out_tok,
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=est_cost,
            jev_call_id=decision.call_id,
            jev_model_id=decision.answered_model or model_id,
            tri_state=tri_state,
            breaker_results=node_breakers,
            output=output,
            error=decision.skipped_reason if status == "escalated" else None,
        )

    def _run_embedded_s2_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        outputs: Mapping[str, Any],
        node_breakers: list[dict[str, Any]],
        t0: float,
    ) -> NodeExecutionReceipt:
        spec = node.spec
        model_id = str(spec.get("model") or resolve_embedded_s2_default_model())
        template = str(spec.get("prompt_template") or spec.get("prompt") or "")
        system_prompt = spec.get("system_prompt")
        output_schema = spec.get("output_schema", "text")
        max_tokens = spec.get("max_tokens")
        temperature = spec.get("temperature")
        verify_with_jev_s1 = bool(spec.get("verify_with_jev_s1", False))
        fallback_kind = spec.get("fallback_kind")

        # Resolve input_bindings from upstream outputs and execution context
        render_vars: dict[str, Any] = dict(context)
        render_vars.update(outputs)
        bindings = spec.get("input_bindings")
        if isinstance(bindings, Mapping):
            for var_name, src_key in bindings.items():
                if isinstance(src_key, str):
                    if src_key in outputs:
                        render_vars[str(var_name)] = outputs[src_key]
                    elif src_key in context:
                        render_vars[str(var_name)] = context[src_key]
                    else:
                        render_vars[str(var_name)] = src_key
                else:
                    render_vars[str(var_name)] = src_key

        class _SafeFormatDict(dict[str, Any]):
            def __missing__(self, key: str) -> str:
                return "{" + key + "}"

        rendered_prompt = template.format_map(_SafeFormatDict(render_vars))

        # Budget reservation (fail closed if BudgetLedger cap exceeded)
        est_in_tokens = max(1, len(rendered_prompt) // 4)
        est_out_tokens = int(max_tokens) if isinstance(max_tokens, int) and max_tokens > 0 else 256
        est_usd = estimate_embedded_s2_cost_usd(est_in_tokens, est_out_tokens)
        reservation_id: str | None = None
        if self.budget_ledger is not None:
            try:
                handle = self.budget_ledger.reserve(
                    agent_id=f"embedded_s2:{node.id}",
                    scope_key=self.budget_scope,
                    estimated_usd=est_usd,
                )
                reservation_id = handle.reservation_id
            except InsufficientBudgetError as exc:
                return NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier_2_5_embedded_s2",
                    status="blocked",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    model_id=model_id,
                    breaker_results=node_breakers,
                    error=f"InsufficientBudgetError: {exc}",
                )

        def _rollback_budget(reason: str) -> None:
            if self.budget_ledger is not None and reservation_id is not None:
                try:
                    self.budget_ledger.rollback(reservation_id, reason=reason)
                except Exception:
                    pass

        def _handle_fallback(reason: str, unconfigured: bool = False) -> NodeExecutionReceipt:
            _rollback_budget(reason)
            if fallback_kind == "det":
                fb_callable = spec.get("fallback_callable")
                fn = self.callables.get(fb_callable) if isinstance(fb_callable, str) else None
                fb_val = _invoke_callable(fn, context) if callable(fn) else None
                return NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier_2_5_embedded_s2",
                    status="fallback",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    model_id=model_id,
                    breaker_results=node_breakers,
                    output={"fallback_kind": "det", "value": fb_val, "reason": reason},
                    error=reason,
                )
            if fallback_kind == "escalate_s2":
                route_info = resolve_escalate_s2_route(
                    gear=spec.get("gear"),
                    tier=str(spec.get("tier", "peer_sniper")),
                )
                s2_res = (
                    self.s2_handler(node, context, route_info)
                    if self.s2_handler is not None
                    else None
                )
                return NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier_2_5_embedded_s2",
                    status="fallback",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    model_id=model_id,
                    breaker_results=node_breakers,
                    output={
                        "fallback_kind": "escalate_s2",
                        "route": route_info,
                        "s2_result": s2_res,
                        "reason": reason,
                    },
                    error=reason,
                )
            if fallback_kind == "hold":
                return NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier_2_5_embedded_s2",
                    status="fallback",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    model_id=model_id,
                    breaker_results=node_breakers,
                    output={"fallback_kind": "hold", "verdict": "hold", "reason": reason},
                    error=reason,
                )
            return NodeExecutionReceipt(
                node_id=node.id,
                node_kind=node.kind,
                wave_index=wave_index,
                execution_tier="tier_2_5_embedded_s2",
                status="skipped_unconfigured" if unconfigured else "error",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                model_id=model_id,
                breaker_results=node_breakers,
                error=reason,
            )

        try:
            if self.embedded_s2_fn is not None:
                resp = dict(
                    self.embedded_s2_fn(
                        prompt=rendered_prompt,
                        system_prompt=system_prompt,
                        model=model_id,
                        output_schema=output_schema,
                        max_tokens=max_tokens,
                        temperature=temperature,
                        node=node,
                        context=context,
                    )
                )
            else:
                resp = _invoke_openrouter_embedded_s2(
                    prompt=rendered_prompt,
                    system_prompt=system_prompt,
                    model=model_id,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    output_schema=output_schema,
                    base_url=spec.get("base_url") or self.openrouter_base_url,
                )
        except Exception as exc:
            return _handle_fallback(f"{type(exc).__name__}: {exc}", unconfigured=False)

        resp_status = str(resp.get("status", "ok")).lower()
        if resp_status == "unconfigured":
            return _handle_fallback(
                str(resp.get("reason") or "OPENROUTER_API_KEY missing"),
                unconfigured=True,
            )
        if resp_status == "error":
            return _handle_fallback(
                str(resp.get("error") or "embedded_s2_call_failed"),
                unconfigured=False,
            )

        in_tok = int(resp.get("input_tokens", est_in_tokens) or 0)
        out_tok = int(resp.get("output_tokens", 0) or 0)
        cache_hit = bool(resp.get("cache_hit", False))
        actual_cost = estimate_embedded_s2_cost_usd(in_tok, out_tok, cache_hit=cache_hit)
        used_model = str(resp.get("model") or model_id)

        if self.budget_ledger is not None and reservation_id is not None:
            try:
                self.budget_ledger.commit(reservation_id, actual_usd=actual_cost)
            except Exception:
                pass

        raw_content = resp.get("content", "")
        parsed_content: Any = raw_content

        # S0 output_schema validation
        if output_schema == "json_object" or isinstance(output_schema, Mapping):
            if isinstance(raw_content, Mapping):
                parsed_obj: Any = dict(raw_content)
                ok_json = True
            else:
                ok_json, parsed_obj = _parse_json_output(str(raw_content))
            if not ok_json or not isinstance(parsed_obj, Mapping):
                return NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier_2_5_embedded_s2",
                    status="error",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    tokens_used=in_tok + out_tok,
                    input_tokens=in_tok,
                    output_tokens=out_tok,
                    estimated_cost_usd=actual_cost,
                    model_id=used_model,
                    breaker_results=node_breakers,
                    output={"raw_content": raw_content, "model": used_model},
                    error="output_schema_validation_failed: expected JSON object",
                    cache_hit=cache_hit,
                )
            if isinstance(output_schema, Mapping):
                missing_keys = [k for k in output_schema.keys() if k not in parsed_obj]
                if missing_keys:
                    return NodeExecutionReceipt(
                        node_id=node.id,
                        node_kind=node.kind,
                        wave_index=wave_index,
                        execution_tier="tier_2_5_embedded_s2",
                        status="error",
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        tokens_used=in_tok + out_tok,
                        input_tokens=in_tok,
                        output_tokens=out_tok,
                        estimated_cost_usd=actual_cost,
                        model_id=used_model,
                        breaker_results=node_breakers,
                        output={"parsed": dict(parsed_obj), "model": used_model},
                        error=f"output_schema_validation_failed: missing required keys {sorted(missing_keys)}",
                        cache_hit=cache_hit,
                    )
            parsed_content = dict(parsed_obj)

        output_payload: dict[str, Any] = {
            "content": parsed_content,
            "model": used_model,
        }

        # Optional Jev S1 claims_match_receipts sniff check
        tri_state: str | None = None
        if verify_with_jev_s1:
            jev_decision = ask_s1_pack(
                {"prompt": rendered_prompt, "embedded_s2_output": parsed_content},
                [
                    {
                        "id": "claims_match_receipts",
                        "type": "noul",
                        "prompt": "Do the embedded_s2 output claims match the provided inputs and receipts?",
                    }
                ],
                model=HOSTED_JEV_MODEL_ID,
                budget_ledger=self.budget_ledger,
                budget_scope=self.budget_scope,
                conformal_gate=self.conformal_gate,
                ask_pack_fn=self.ask_pack_fn,
            )
            tri_state = jev_decision.tri_state
            output_payload["jev_s1_verification"] = {
                "status": jev_decision.status,
                "answer": jev_decision.answer,
                "tri_state": jev_decision.tri_state,
                "skipped_reason": jev_decision.skipped_reason,
            }

        return NodeExecutionReceipt(
            node_id=node.id,
            node_kind=node.kind,
            wave_index=wave_index,
            execution_tier="tier_2_5_embedded_s2",
            status="ok",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            tokens_used=in_tok + out_tok,
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=actual_cost,
            model_id=used_model,
            tri_state=tri_state,
            breaker_results=node_breakers,
            output=output_payload,
            cache_hit=cache_hit,
        )

    def _run_agentic_explore_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        outputs: Mapping[str, Any],
        node_breakers: list[dict[str, Any]],
        t0: float,
    ) -> NodeExecutionReceipt:
        spec = node.spec
        engine_context = {**context, **outputs}
        goal = str(spec.get("goal") or spec.get("prompt") or "")
        initial_files = spec.get("initial_files")
        output_schema = spec.get("output_schema")
        system_prompt = spec.get("system_prompt")
        model = spec.get("model")
        jev_pre_gate = spec.get("jev_pre_gate")
        jev_final_check = spec.get("jev_final_check")
        toolset = spec.get("toolset")

        if self.agentic_engine is not None:
            if hasattr(self.agentic_engine, "run") and callable(self.agentic_engine.run):
                raw_result = self.agentic_engine.run(
                    goal,
                    context=engine_context,
                    initial_files=initial_files,
                    output_schema=output_schema,
                )
            else:
                raw_result = self.agentic_engine(
                    goal,
                    context=engine_context,
                    initial_files=initial_files,
                    output_schema=output_schema,
                    node=node,
                )
        else:
            try:
                from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
            except ImportError as exc:
                return NodeExecutionReceipt(
                    node_id=node.id,
                    node_kind=node.kind,
                    wave_index=wave_index,
                    execution_tier="tier_2_5_agentic_explore",
                    status="escalated",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    tri_state="escalate",
                    breaker_results=node_breakers,
                    output={
                        "g8_verdict": "escalate",
                        "status": "intelligence_unavailable",
                        "error": str(exc),
                    },
                    error=f"agentic_engine_unavailable: {exc}",
                )

            engine_kwargs: dict[str, Any] = {
                "repo_root": self.repo_root if self.repo_root is not None else "."
            }
            for key, val in (
                ("toolset", toolset),
                ("system_prompt", system_prompt),
                ("model", model),
                ("jev_pre_gate", jev_pre_gate),
                ("jev_final_check", jev_final_check),
            ):
                if val is not None:
                    engine_kwargs[key] = val
            engine = SmartScriptAgenticEngine(**engine_kwargs)
            raw_result = engine.run(
                goal,
                context=engine_context,
                initial_files=initial_files,
                output_schema=output_schema,
            )

        if hasattr(raw_result, "to_dict") and callable(raw_result.to_dict):
            receipt_dict = dict(raw_result.to_dict())
        elif is_dataclass(raw_result) and not isinstance(raw_result, type):
            receipt_dict = asdict(raw_result)
        elif isinstance(raw_result, Mapping):
            receipt_dict = dict(raw_result)
        else:
            receipt_dict = {"status": "error", "result": str(raw_result)}

        rec_status = str(receipt_dict.get("status") or "")
        if rec_status == "ok":
            node_status = "ok"
            g8_verdict = "proceed"
            tri_state = "proceed"
            err: str | None = None
        elif rec_status in {"intelligence_unavailable", "escalated"}:
            node_status = "escalated"
            g8_verdict = "escalate"
            tri_state = "escalate"
            err = str(receipt_dict.get("error") or receipt_dict.get("reason") or rec_status)
        else:
            node_status = "escalated"
            g8_verdict = "hold"
            tri_state = "hold"
            err = str(receipt_dict.get("error") or receipt_dict.get("reason") or rec_status or "non_ok_status")

        in_tok = int(receipt_dict.get("input_tokens") or 0)
        out_tok = int(receipt_dict.get("output_tokens") or 0)
        raw_total_tok = receipt_dict.get("tokens_used")
        tokens_used = int(raw_total_tok) if raw_total_tok is not None else (in_tok + out_tok)
        est_cost = float(receipt_dict.get("estimated_cost_usd") or 0.0)
        model_id_val = receipt_dict.get("served_model") or receipt_dict.get("model")
        model_id = str(model_id_val) if model_id_val is not None else None

        jev_call_ids = receipt_dict.get("jev_call_ids")
        if isinstance(jev_call_ids, Sequence) and not isinstance(jev_call_ids, (str, bytes)) and len(jev_call_ids) > 0:
            jev_call_id = str(jev_call_ids[0]) if jev_call_ids[0] is not None else None
        else:
            raw_jev_id = receipt_dict.get("jev_call_id")
            jev_call_id = str(raw_jev_id) if raw_jev_id is not None else None

        return NodeExecutionReceipt(
            node_id=node.id,
            node_kind=node.kind,
            wave_index=wave_index,
            execution_tier="tier_2_5_agentic_explore",
            status=node_status,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            tokens_used=tokens_used,
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=est_cost,
            jev_call_id=jev_call_id,
            model_id=model_id,
            tri_state=tri_state,
            breaker_results=node_breakers,
            output={
                "g8_verdict": g8_verdict,
                "status": rec_status,
                "model": model_id,
                "agentic_receipt": receipt_dict,
            },
            error=err,
        )

    def _run_escalate_s2_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        node_breakers: list[dict[str, Any]],
        t0: float,
    ) -> NodeExecutionReceipt:
        route_info = resolve_escalate_s2_route(
            gear=node.spec.get("gear"),
            tier=str(node.spec.get("tier", "peer_sniper")),
        )
        if self.s2_handler is not None:
            result = self.s2_handler(node, context, route_info)
            return NodeExecutionReceipt(
                node_id=node.id,
                node_kind=node.kind,
                wave_index=wave_index,
                execution_tier="tier3_escalate_s2",
                status="ok",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                breaker_results=node_breakers,
                output={"route": route_info, "result": result},
            )
        return NodeExecutionReceipt(
            node_id=node.id,
            node_kind=node.kind,
            wave_index=wave_index,
            execution_tier="tier3_escalate_s2",
            status="escalated",
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            breaker_results=node_breakers,
            output={"route": route_info},
        )


def _run_verify_live() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        receipt_file = tmp_path / "dag_receipts.jsonl"

        plan = lift_plan(
            {
                "schema_version": "smartscript.v2",
                "plan_id": "verify-live-dag",
                "nodes": [
                    {"id": "det_a", "kind": "det", "depends_on": [], "spec": {"callable": "fn_a"}},
                    {"id": "det_b", "kind": "det", "depends_on": [], "spec": {"callable": "fn_b"}},
                    {
                        "id": "jev_check",
                        "kind": "jev_s1",
                        "depends_on": ["det_a", "det_b"],
                        "spec": {
                            "wire_type": "noul",
                            "questions": [{"id": "ok", "type": "noul", "prompt": "Is output valid?"}],
                        },
                    },
                    {
                        "id": "s2_esc",
                        "kind": "escalate_s2",
                        "depends_on": ["jev_check"],
                        "spec": {"tier": "peer_sniper"},
                    },
                ],
            }
        )

        executor = HybridDagExecutor(
            callables={
                "fn_a": lambda: {"branch": "a", "ok": True},
                "fn_b": lambda: {"branch": "b", "ok": True},
            },
            receipt_path=receipt_file,
        )
        receipt = executor.execute(plan, context={"state": {"probe": True}})

        # Breaker self-checks
        g1_trip = check_g1_preflight(worktree_path=tmp_path / "does-not-exist-worktree")
        tier_b_blocked, _ = is_tier_b_blocked_step(
            types.SimpleNamespace(
                action="cli",
                params={"command": "git push --force origin main"},
                metadata={},
                desktop_anchor=None,
                browser_anchor=None,
                cli_anchor=None,
                sub_playbook_anchor=None,
                hybrid_anchor=None,
            )
        )
        g4_trip = check_g4_author_loop(diff_hashes=["aaa", "aaa", "aaa"], max_repeats=2)

        parsed_lines = [
            json.loads(line)
            for line in receipt_file.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        checks = {
            "wave_count_ge_3": receipt.wave_count >= 3,
            "receipt_jsonl_roundtrip": len(parsed_lines) == 1
            and parsed_lines[0]["plan_id"] == "verify-live-dag",
            "g1_missing_worktree_trips": g1_trip.status == "TRIP",
            "tier_b_blocks_force_push": bool(tier_b_blocked),
            "g4_loop_trips": g4_trip.status == "TRIP",
        }
        return {
            "ok": all(checks.values()),
            "checks": checks,
            "receipt": receipt.to_dict(),
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hybrid smartscript.v2 DAG Executor")
    parser.add_argument(
        "--verify-live",
        action="store_true",
        help="Run the live multi-wave DAG self-probe and emit JSON receipt.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.verify_live:
        result = _run_verify_live()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
