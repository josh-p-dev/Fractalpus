"""Hybrid ``smartscript.v2`` DAG Executor (Strangler-Fig over ``smartscript-depot``).

Delegates core DAG topological validation/ordering, ``Pipe >>`` / ``FanOut |``
algebra, speculative ``Race``/``Speculate``, verdict folding, SmartScript factory
composition, and ASCII/Mermaid visualization to ``smartscript_depot`` when
installed, with a clean stdlib fallback for isolated wheel environments.

Fractalpus-specific domain adapters remain thin and local:
- Fail-closed G1–G6 circuit breakers and Tier-B action blocking
- OpenRouter ``:floor`` embedded S2 transport with secret redaction & budget accounting
- Hosted System-1 Jev calls (``ask_s1_pack``) & conformal tri-state gating
- Native portal S0 bridge, Sub-Playbook composer, & legacy SmartScriptRuntime helpers
- CLI self-probe: ``python -B -m fractalpus.smartscripts.dag_executor --verify-live``
"""

from __future__ import annotations

import argparse
import hmac
import importlib
import inspect
import json
import logging
import math
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
import types
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, dataclass, field, is_dataclass
from functools import partial
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import (
    TRACE_MAX_ABORTS,
    InputParamSpec,
    SkillCondition,
    TraceAbortTracker,
    _canonical_json,
    _matches_param_type,
    _sha256_hex,
    _strict_equal,
    _utc_now_iso,
    classify_step_effect,
    compute_commit_point_index,
)
from fractalpus.smartscripts._primitives import (
    _evaluate_condition as _evaluate_skill_condition,
)
from fractalpus.smartscripts.breakers import (
    BreakerResult,
    check_g1_preflight,
    check_g2_retry_cause,
    check_g3_freshness_contract,
    check_g4_author_loop,
    check_g5_worktree_hygiene,
    check_g6_payload_merge_gate,
)
from fractalpus.smartscripts.cross_project_compounding import (
    measure_compounding_delta,
)
from fractalpus.smartscripts.dag import (
    DEFAULT_EMBEDDED_S2_MODEL,
    DagNode,
    DagPlan,
    DagValidationError,
    canonical_hash,
    lift_plan,
    reduce_g8_verdicts,
    resolve_adaptive_concurrency,
    resolve_embedded_s2_default_model,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
    JevQuestionPack,
    ask_s1_pack,
)
from fractalpus.smartscripts.native_executor_bridge import (
    NATIVE_BACKEND as _NATIVE_BLOOD_BACKEND,
)
from fractalpus.smartscripts.native_executor_bridge import execute_smartscript_v2_dag
from fractalpus.smartscripts.native_portal_bridge import (
    ParityReceipt,
    PortalStepReceipt,
    execute_v2_s0_node,
)
from fractalpus.smartscripts.parallel_fanout_executor import (
    FanoutExecutionReceipt,
    HeadroomSample,
    compute_dynamic_fanout_width,
    execute_parallel_fanout_wave,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    CerebellumError,
    CompiledPlaybook,
    HybridNodeAnchor,
    PlaybookIntegrityError,
    PlaybookRegistry,
    SubPlaybookAnchor,
    is_tier_b_blocked_step,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

# ---------------------------------------------------------------------------
# Guarded smartscript-depot imports (graceful fallback for isolated wheels)
# ---------------------------------------------------------------------------

try:
    import smartscript_depot as _depot_pkg
    from smartscript_depot.core.algebra import AlgebraicResult as _DepotAlgebraicResult
    from smartscript_depot.core.algebra import Branch as _DepotBranch
    from smartscript_depot.core.algebra import Comb as _DepotComb
    from smartscript_depot.core.algebra import ExecContext as _DepotExecContext
    from smartscript_depot.core.algebra import FanOut as _DepotFanOut
    from smartscript_depot.core.algebra import Invoke as _DepotInvoke
    from smartscript_depot.core.algebra import Map as _DepotMap
    from smartscript_depot.core.algebra import Pipe as _DepotPipe
    from smartscript_depot.core.base import SmartScript as _DepotSmartScript
    from smartscript_depot.core.dag import DagManifest as _DepotDagManifest
    from smartscript_depot.core.dag import DagNode as _DepotDagNode
    from smartscript_depot.core.dag import (
        DagValidationError as _DepotDagValidationError,
    )
    from smartscript_depot.core.dag import topological_sort_steps as _depot_topo_sort
    from smartscript_depot.core.executor import DagExecutor as _DepotDagExecutor
    from smartscript_depot.core.factory import (
        SmartScriptFactory as _DepotSmartScriptFactory,
    )
    from smartscript_depot.core.verdicts import (
        AlignmentVerdict as _DepotAlignmentVerdict,
    )
    from smartscript_depot.core.verdicts import (
        ConstitutionalVerdictV1 as _DepotConstitutionalVerdictV1,
    )
    from smartscript_depot.core.verdicts import (
        SmartScriptRunReceipt as _DepotRunReceipt,
    )
    from smartscript_depot.core.verdicts import (
        canonical_json_dumps as _depot_canonical_json_dumps,
    )

    HAS_SMARTSCRIPT_DEPOT: bool = True
    SMARTSCRIPT_DEPOT_VERSION: str | None = str(getattr(_depot_pkg, "__version__", "unknown"))
except ImportError:
    _depot_pkg = None  # type: ignore[assignment]
    _DepotAlgebraicResult = None  # type: ignore[assignment,misc]
    _DepotBranch = None  # type: ignore[assignment,misc]
    _DepotComb = None  # type: ignore[assignment,misc]
    _DepotExecContext = None  # type: ignore[assignment,misc]
    _DepotFanOut = None  # type: ignore[assignment,misc]
    _DepotInvoke = None  # type: ignore[assignment,misc]
    _DepotMap = None  # type: ignore[assignment,misc]
    _DepotPipe = None  # type: ignore[assignment,misc]
    _DepotSmartScript = None  # type: ignore[assignment,misc]
    _DepotDagManifest = None  # type: ignore[assignment,misc]
    _DepotDagNode = None  # type: ignore[assignment,misc]
    _DepotDagValidationError = ValueError  # type: ignore[assignment,misc]
    _depot_topo_sort = None  # type: ignore[assignment]
    _DepotDagExecutor = None  # type: ignore[assignment,misc]
    _DepotSmartScriptFactory = None  # type: ignore[assignment,misc]
    _DepotAlignmentVerdict = None  # type: ignore[assignment,misc]
    _DepotConstitutionalVerdictV1 = None  # type: ignore[assignment,misc]
    _DepotRunReceipt = None  # type: ignore[assignment,misc]
    _depot_canonical_json_dumps = None  # type: ignore[assignment]

    HAS_SMARTSCRIPT_DEPOT = False
    SMARTSCRIPT_DEPOT_VERSION = None

# Optional / pruned v0.3.x namespaces (tracked separately so missing frontier/
# visualize/ledger modules never disable core smartscript_depot 0.7.0+).
try:
    from smartscript_depot.frontier.speculative import ArmOutcome as _DepotArmOutcome
    from smartscript_depot.frontier.speculative import Race as _DepotRace
    from smartscript_depot.frontier.speculative import Speculate as _DepotSpeculate
    from smartscript_depot.frontier.speculative import (
        TournamentReceiptV1 as _DepotTournamentReceipt,
    )
    from smartscript_depot.frontier.speculative import (
        verdict_rank as _depot_verdict_rank,
    )

    HAS_SMARTSCRIPT_DEPOT_FRONTIER: bool = True
except ImportError:
    _DepotArmOutcome = None  # type: ignore[assignment,misc]
    _DepotRace = None  # type: ignore[assignment,misc]
    _DepotSpeculate = None  # type: ignore[assignment,misc]
    _DepotTournamentReceipt = None  # type: ignore[assignment,misc]
    _depot_verdict_rank = None  # type: ignore[assignment]

    HAS_SMARTSCRIPT_DEPOT_FRONTIER = False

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

try:
    import smartscript_depot.ledger as _depot_ledger_mod  # type: ignore[import-not-found]

    HAS_SMARTSCRIPT_DEPOT_LEDGER: bool = _depot_ledger_mod is not None
except ImportError:
    _depot_ledger_mod = None
    HAS_SMARTSCRIPT_DEPOT_LEDGER = False

_ACTIVE_BACKEND: str = "smartscript_depot" if HAS_SMARTSCRIPT_DEPOT else "fallback"

logger = logging.getLogger("fractalpus.smartscripts.runtime")

__all__ = [
    "EMBEDDED_S2_INPUT_USD_PER_1M",
    "EMBEDDED_S2_OUTPUT_USD_PER_1M",
    "HAS_SMARTSCRIPT_DEPOT",
    "HAS_SMARTSCRIPT_DEPOT_FRONTIER",
    "HAS_SMARTSCRIPT_DEPOT_LEDGER",
    "HAS_SMARTSCRIPT_DEPOT_VISUALIZE",
    "OPENROUTER_CHAT_COMPLETIONS_URL",
    "SMARTSCRIPT_DEPOT_VERSION",
    "BreakerTrippedError",
    "DagExecutionError",
    "FanoutExecutionReceipt",
    "HeadroomSample",
    "HybridDagExecutor",
    "NodeExecutionReceipt",
    "SmartScriptDagReceipt",
    "SubPlaybookCache",
    "SubPlaybookComposer",
    "SubPlaybookContract",
    "SubPlaybookContractError",
    "SubPlaybookCycleError",
    "SubPlaybookDepthError",
    "SubPlaybookError",
    "SubPlaybookReceipt",
    "TierBBlockedError",
    "apply_output_namespace",
    "bind_parameters",
    "compose_dag_smartscript",
    "compute_acyclic_depth",
    "compute_dynamic_fanout_width",
    "compute_execution_waves",
    "detect_call_graph_cycles",
    "estimate_embedded_s2_cost_usd",
    "execute_dag_wave_with_backpressure",
    "execute_depot_manifest",
    "execute_parallel_fanout_wave",
    "execute_step",
    "execute_step_once",
    "get_skill_status",
    "get_stats",
    "main",
    "parse_immutable_ref",
    "render_dag_ascii",
    "render_dag_mermaid",
    "render_step_params",
    "retire_skill",
    "run_canary_recovery",
    "run_skill",
    "run_speculative_pair",
    "run_speculative_race",
    "shadow_verify_skill",
    "update_capability_index",
    "validate_contract_values",
    "validate_inputs",
    "verify_deterministic_replay",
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
    in_tok, out_tok = max(0, int(input_tokens)), max(0, int(output_tokens))
    return round(
        (in_tok * EMBEDDED_S2_INPUT_USD_PER_1M + out_tok * EMBEDDED_S2_OUTPUT_USD_PER_1M)
        / 1_000_000.0,
        10,
    )


def _redact_embedded_s2_text(text: str) -> str:
    for pat, repl in _EMBEDDED_S2_SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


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


def _validate_node_output(value: Any, *, path: str = "output") -> None:
    """Recursively reject non-finite float values (NaN, inf, -inf) in outputs/receipts."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DagValidationError(f"Non-finite float detected in {path}: {value!r}")
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            _validate_node_output(v, path=f"{path}.{k}")
        return
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_node_output(item, path=f"{path}[{idx}]")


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
    _validate_finite_non_negative_number(timeout_s, "timeout_s")
    _validate_non_negative_int(max_tokens, "max_tokens", allow_none=True)
    _validate_finite_non_negative_number(temperature, "temperature", allow_none=True)
    redacted_prompt = _redact_embedded_s2_text(prompt)
    redacted_system = _redact_embedded_s2_text(system_prompt) if system_prompt else None

    if base_url is None and not os.environ.get("OPENROUTER_BASE_URL"):
        try:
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

    api_key = _load_openrouter_api_key()
    if not api_key:
        return {"status": "unconfigured", "reason": "OPENROUTER_API_KEY missing", "model": model}

    url = base_url or os.environ.get("OPENROUTER_BASE_URL") or OPENROUTER_CHAT_COMPLETIONS_URL
    messages: list[dict[str, str]] = []
    if redacted_system:
        messages.append({"role": "system", "content": redacted_system})
    messages.append({"role": "user", "content": redacted_prompt})

    provider_cfg: dict[str, Any] = {"sort": "price", "allow_fallbacks": True}
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if output_schema == "json_object" or isinstance(output_schema, Mapping):
        payload["response_format"] = {"type": "json_object"}
        provider_cfg["require_parameters"] = True
    payload["provider"] = provider_cfg

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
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
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}", "model": model}

    choices = raw_resp.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], Mapping):
        msg = choices[0].get("message") or {}
        if isinstance(msg, Mapping):
            content = str(msg.get("content") or "")
    usage = raw_resp.get("usage") or {}
    return {
        "status": "ok",
        "content": content,
        "model": str(raw_resp.get("model") or model),
        "input_tokens": int(usage.get("prompt_tokens", 0) or 0),
        "output_tokens": int(usage.get("completion_tokens", 0) or 0),
        "cache_hit": bool(raw_resp.get("cache_hit", False)),
    }


def _parse_json_output(raw_text: str) -> tuple[bool, Any]:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = lines[1:] if lines and lines[0].startswith("```") else lines
        lines = lines[:-1] if lines and lines[-1].strip() == "```" else lines
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
        _validate_node_output(parsed, path="json_output")
        return True, parsed
    except (ValueError, DagValidationError):
        return False, None


# ---------------------------------------------------------------------------
# Exceptions & Receipts
# ---------------------------------------------------------------------------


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
    backend: str = _ACTIVE_BACKEND

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["latency_ms"] = round(float(self.latency_ms), 4)
        data["tokens_used"] = int(self.tokens_used)
        data["input_tokens"] = int(self.input_tokens)
        data["output_tokens"] = int(self.output_tokens)
        data["estimated_cost_usd"] = float(self.estimated_cost_usd)
        data["cache_hit"] = bool(self.cache_hit)
        return data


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
    backend: str = _ACTIVE_BACKEND
    native_blood: bool = False
    native_fallback_reason: str | None = None
    frontier_verification: dict[str, Any] | None = None
    merkle_ledger: dict[str, Any] | None = None
    causal_blame: dict[str, Any] | None = None
    skill_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        resolved_skill_id = str(self.skill_id or self.plan_id or "").strip() or "unknown"
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "skill_id": resolved_skill_id,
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
            "backend": self.backend,
            "native_blood": bool(self.native_blood),
            "native_fallback_reason": self.native_fallback_reason,
            "frontier_verification": self.frontier_verification,
            "merkle_ledger": self.merkle_ledger,
            "causal_blame": self.causal_blame,
        }

    def to_jsonl_line(self) -> str:
        payload = self.to_dict()
        if HAS_SMARTSCRIPT_DEPOT and _depot_canonical_json_dumps is not None:
            return _depot_canonical_json_dumps(payload)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

    def write_jsonl(self, path: str | Path) -> Path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(self.to_jsonl_line() + "\n")
        return target


# ---------------------------------------------------------------------------
# smartscript-depot delegation bridges (wave sort, viz, speculative, factory)
# ---------------------------------------------------------------------------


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


def execute_dag_wave_with_backpressure(
    wave: Sequence[DagNode],
    runner: Callable[[DagNode], Any],
    *,
    wave_id: str = "wave-0",
    sample: HeadroomSample | None = None,
    requested_width: int | None = None,
    receipt_path: str | Path | None = None,
) -> FanoutExecutionReceipt:
    """Execute a dependency-resolved DAG wave using RAM/CPU-governed parallel fanout."""
    tasks: list[Callable[[], Any]] = [partial(runner, node) for node in wave]
    node_ids = [node.id for node in wave]
    eff_requested = max(1, int(requested_width if requested_width is not None else max(1, len(wave))))
    if sample is not None:
        compute_dynamic_fanout_width(sample, eff_requested)
    return execute_parallel_fanout_wave(
        tasks,
        wave_id=wave_id,
        node_ids=node_ids,
        sample=sample,
        requested_width=eff_requested,
        receipt_path=receipt_path,
    )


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


def run_speculative_race(
    arms: Mapping[str, Callable[..., Any]] | Sequence[Callable[..., Any]],
    payload: Any = None,
    *,
    judge: Callable[..., bool] | None = None,
    quorum: int = 1,
    timeout_s: float | None = None,
    cancel_losers: bool = True,
) -> dict[str, Any]:
    """Run concurrent hedged arms via ``smartscript_depot.frontier.speculative.Race``."""
    _validate_non_negative_int(quorum, "quorum")
    _validate_finite_non_negative_number(timeout_s, "timeout_s", allow_none=True)
    if HAS_SMARTSCRIPT_DEPOT_FRONTIER and _DepotRace is not None:
        receipt = _DepotRace(
            arms,
            judge=judge,
            quorum=quorum,
            timeout_s=timeout_s,
            cancel_losers=cancel_losers,
        ).run(payload)
        out = receipt.to_dict()
        out["backend"] = "smartscript_depot"
        return out
    arm_items = list(arms.items()) if isinstance(arms, Mapping) else [(f"arm_{i}", fn) for i, fn in enumerate(arms)]
    arm_id, fn = arm_items[0]
    val = _invoke_callable(fn, payload if isinstance(payload, Mapping) else {})
    return {"combinator": "Race", "ok": True, "winner_id": arm_id, "winner_value": val, "verdict": "OK", "backend": "fallback"}


def run_speculative_pair(
    fast_arm: Callable[..., Any],
    deep_arm: Callable[..., Any],
    payload: Any = None,
    *,
    confidence_threshold: float = 0.85,
    judge: Callable[..., bool] | None = None,
    timeout_s: float | None = None,
    parallel_launch: bool = True,
) -> dict[str, Any]:
    """Run speculative fast+deep execution via ``smartscript_depot.frontier.speculative.Speculate``."""
    _validate_finite_non_negative_number(confidence_threshold, "confidence_threshold")
    _validate_finite_non_negative_number(timeout_s, "timeout_s", allow_none=True)
    if HAS_SMARTSCRIPT_DEPOT_FRONTIER and _DepotSpeculate is not None:
        receipt = _DepotSpeculate(
            fast_arm,
            deep_arm,
            confidence_threshold=confidence_threshold,
            judge=judge,
            timeout_s=timeout_s,
            parallel_launch=parallel_launch,
        ).run(payload)
        out = receipt.to_dict()
        out["backend"] = "smartscript_depot"
        return out
    val = _invoke_callable(fast_arm, payload if isinstance(payload, Mapping) else {})
    return {"combinator": "Speculate", "ok": True, "winner_id": "fast", "winner_value": val, "verdict": "OK", "backend": "fallback"}


def compose_dag_smartscript(
    name: str,
    graph: Any,
    *,
    version: str = "0.2.0",
    ability: str = "",
) -> type[Any]:
    """Lift an algebraic ``Comb`` graph into a ``SmartScript`` subclass via ``SmartScriptFactory``."""
    if not HAS_SMARTSCRIPT_DEPOT or _DepotSmartScriptFactory is None:
        raise RuntimeError("smartscript-depot is required for compose_dag_smartscript()")
    return _DepotSmartScriptFactory.compose(name, graph, version=version, ability=ability)


def execute_depot_manifest(
    plan: DagPlan | Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
    router: Any = None,
) -> dict[str, Any]:
    """Execute a plan directly through ``smartscript_depot.core.executor.DagExecutor``."""
    if not HAS_SMARTSCRIPT_DEPOT or _DepotDagExecutor is None:
        receipt = HybridDagExecutor().execute(plan, context=context)
        return receipt.to_dict()
    manifest = _plan_to_depot_manifest(plan)
    run_receipt = _DepotDagExecutor(router=router).execute(manifest, context=dict(context or {}))
    out = run_receipt.to_dict()
    out["backend"] = "smartscript_depot"
    return out


def _fold_depot_verdict(status: str, plan_hash: str) -> dict[str, Any] | None:
    """Fold overall DAG status into a ``smartscript_depot.ConstitutionalVerdictV1``."""
    if not HAS_SMARTSCRIPT_DEPOT or _DepotConstitutionalVerdictV1 is None or _DepotAlignmentVerdict is None:
        return None
    mapping = {
        "ok": (_DepotAlignmentVerdict.ALIGNED.value, "proceed"),
        "blocked": (_DepotAlignmentVerdict.VIOLATION.value, "halt"),
        "escalated": (_DepotAlignmentVerdict.ESCALATE_TO_CURIOUS_S2.value, "escalate"),
        "error": (_DepotAlignmentVerdict.VIOLATION.value, "halt"),
    }
    verdict_val, g8_action = mapping.get(status, (_DepotAlignmentVerdict.ALIGNED.value, "proceed"))
    return _DepotConstitutionalVerdictV1(
        verdict=verdict_val,
        g8_action=g8_action,
        target_sha256=plan_hash,
        provenance="s0_deterministic",
    ).to_dict()


# ---------------------------------------------------------------------------
# Node helper utilities
# ---------------------------------------------------------------------------


def _extract_hybrid_anchor(node: DagNode) -> HybridNodeAnchor | None:
    raw = node.spec.get("hybrid_anchor")
    if isinstance(raw, HybridNodeAnchor):
        return raw
    if isinstance(raw, Mapping) and "node_tier" in raw:
        try:
            return HybridNodeAnchor(
                node_tier=str(raw["node_tier"]),
                prompt_template=str(raw.get("prompt_template", "")),
                expected_schema=dict(raw["expected_schema"]) if isinstance(raw.get("expected_schema"), Mapping) else {},
                confidence_threshold=float(raw.get("confidence_threshold", 0.8)),
                model_id=str(raw.get("model_id", HOSTED_JEV_MODEL_ID)),
                fallback_to_system2=bool(raw.get("fallback_to_system2", True)),
            )
        except Exception:  # noqa: BLE001
            return None
    return None


def _build_step_proxy(node: DagNode, hybrid_anchor: HybridNodeAnchor | None) -> types.SimpleNamespace:
    meta = node.spec.get("metadata", {})
    return types.SimpleNamespace(
        action=node.kind,
        params=node.spec,
        metadata=meta if isinstance(meta, Mapping) else {},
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


def _invoke_portal_verb_handler(fn: Callable[..., Any], params: Mapping[str, Any], context: Mapping[str, Any]) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(params, context)
    plist = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in plist):
        return fn(params, context)
    pos = [p for p in plist if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(pos) >= 2:
        return fn(params, context)
    if len(pos) == 1:
        return fn(params)
    return fn()


def _extract_portal_verb_params(spec: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for key in ("inputs", "input_bindings", "params"):
        if isinstance(spec.get(key), Mapping):
            params.update(spec[key])
    return params


def _extract_g8_verdicts(value: Any) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    valid = {"proceed", "escalate", "hold", "revise"}
    found = [str(value[k]).lower() for k in ("g8_verdict", "verdict") if isinstance(value.get(k), str) and value[k].lower() in valid]
    vs = value.get("verdicts")
    if isinstance(vs, Sequence) and not isinstance(vs, (str, bytes)):
        found.extend(item.lower() for item in vs if isinstance(item, str) and item.lower() in valid)
    return found


def _evaluate_condition(cond: Any, context: Mapping[str, Any], outputs: Mapping[str, Any]) -> Any:
    if callable(cond):
        try:
            return cond(context, outputs)
        except TypeError:
            return cond(context)
    if isinstance(cond, str):
        return context[cond] if cond in context else outputs.get(cond, cond)
    return cond


def _emit_smartscript_live_receipt(
    *,
    script_id: str,
    status: str,
    cost_usd: float = 0.0,
    tokens_used: int = 0,
    native_blood: bool = False,
    elapsed_ms: float = 0.0,
    timestamp_utc: str | None = None,
    store_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Append a structured live SmartScript receipt to ``.ops/smartscripts/receipts.jsonl``."""
    try:
        if store_dir is not None:
            target = Path(store_dir) / "receipts.jsonl"
        elif repo_root is not None:
            target = Path(repo_root) / ".ops" / "smartscripts" / "receipts.jsonl"
        else:
            target = Path(".ops") / "smartscripts" / "receipts.jsonl"
        payload = {
            "script_id": str(script_id),
            "status": "ok" if status == "ok" else "error",
            "cost_usd": float(cost_usd),
            "tokens_used": int(tokens_used),
            "native_blood": bool(native_blood),
            "elapsed_ms": round(float(elapsed_ms), 4),
            "dry_run": False,
            "timestamp_utc": timestamp_utc or _utc_now_iso(),
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n")
        return target
    except OSError:
        return None


def _mk_receipt(
    node: DagNode,
    wave_index: int,
    tier: str,
    status: str,
    t0: float,
    breakers: list[dict[str, Any]] | None = None,
    **kwargs: Any,
) -> NodeExecutionReceipt:
    return NodeExecutionReceipt(
        node_id=node.id,
        node_kind=node.kind,
        wave_index=wave_index,
        execution_tier=tier,
        status=status,
        latency_ms=(time.perf_counter() - t0) * 1000.0,
        breaker_results=breakers if breakers is not None else [],
        **kwargs,
    )


# ---------------------------------------------------------------------------
# HybridDagExecutor (delegating algebra, waves, speculative, verdicts)
# ---------------------------------------------------------------------------


class HybridDagExecutor:
    """Executes ``smartscript.v2`` Hybrid DAG plans with fail-closed breakers and receipts."""

    def __init__(
        self,
        *,
        callables: Mapping[str, Callable[..., Any]] | None = None,
        subplaybook_executor: Callable[..., Any] | None = None,
        subplaybook_composer: Any | None = None,
        s2_handler: Callable[..., Any] | None = None,
        motor_handler: Callable[..., Any] | None = None,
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
        enable_frontier_verification: bool = True,
        enforce_ifc: bool = False,
        frontier_cost_profile: str = "balanced",
        frontier_policy: Mapping[str, Any] | None = None,
        ops_dir: str | Path | None = None,
        merkle_ledger_path: str | Path | None = None,
        enable_causal_blame: bool = True,
        prefer_native: bool = True,
        native_bin: str | Path | None = None,
    ) -> None:
        self.callables = dict(callables or {})
        self.subplaybook_executor = subplaybook_executor
        self.subplaybook_composer = subplaybook_composer
        self.s2_handler = s2_handler
        self.motor_handler = motor_handler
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
        self.enable_frontier_verification = bool(enable_frontier_verification)
        self.enforce_ifc = bool(enforce_ifc)
        self.frontier_cost_profile = str(frontier_cost_profile)
        self.frontier_policy = dict(frontier_policy) if frontier_policy is not None else None
        self.ops_dir = Path(ops_dir) if ops_dir is not None else None
        self.merkle_ledger_path = Path(merkle_ledger_path) if merkle_ledger_path is not None else None
        self.enable_causal_blame = bool(enable_causal_blame)
        self.prefer_native = bool(prefer_native)
        self.native_bin = native_bin

    def _get_effective_s2_handler(self) -> Callable[..., Any] | None:
        if self.s2_handler is not None:
            return self.s2_handler
        try:
            from fractalpus.smartscripts.s2_providers import build_default_s2_handler

            return build_default_s2_handler(repo_root=self.repo_root)
        except Exception:  # noqa: BLE001
            return None

    def _plan_to_frontier_manifest(self, plan: DagPlan) -> dict[str, Any]:
        steps: list[dict[str, Any]] = []
        for node in plan.nodes:
            step: dict[str, Any] = {
                "id": node.id,
                "kind": node.kind,
                "ref": str(
                    node.spec.get("ref")
                    or node.spec.get("target_id")
                    or node.spec.get("callable")
                    or node.id
                ),
                "depends_on": list(node.depends_on),
            }
            for extra_key in (
                "op",
                "effects",
                "effect_row",
                "taint",
                "taint_sources",
                "taint_sinks",
                "inputs",
                "outputs",
                "params",
                "metadata",
            ):
                if extra_key in node.spec:
                    step[extra_key] = node.spec[extra_key]
            steps.append(step)
        return {
            "schema_version": str(getattr(plan, "schema_version", "smartscript.v2")),
            "id": str(plan.plan_id),
            "name": str(plan.plan_id),
            "steps": steps,
        }

    def _run_frontier_pre_execution_gate(self, plan: DagPlan) -> dict[str, Any] | None:
        if not self.enable_frontier_verification:
            return None
        try:
            bridge = importlib.import_module("fractalpus.bridges.ssdepot_v030_optimizer")
            optimize_fn = getattr(bridge, "optimize_and_verify_dag", None)
            if not callable(optimize_fn):
                return None
            manifest = self._plan_to_frontier_manifest(plan)
            result = optimize_fn(
                manifest,
                cost_profile=self.frontier_cost_profile,
                policy=self.frontier_policy,
            )
            return dict(result) if isinstance(result, Mapping) else None
        except Exception as exc:  # noqa: BLE001
            logger.debug("Frontier pre-execution verification skipped (fail-open): %s", exc)
            return {
                "installed": False,
                "available": False,
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _resolve_merkle_ledger_db_path(self) -> Path | None:
        if self.merkle_ledger_path is not None:
            return self.merkle_ledger_path
        if self.ops_dir is not None:
            return self.ops_dir / "ledger" / "merkle_ledger.db"
        return None

    def _record_frontier_merkle_ledger(
        self,
        *,
        plan: DagPlan,
        node_receipts: list[NodeExecutionReceipt],
        run_id: str,
        status: str,
    ) -> dict[str, Any] | None:
        db_path = self._resolve_merkle_ledger_db_path()
        if db_path is None or not node_receipts:
            return None
        store: Any = None
        try:
            ledger_mod = importlib.import_module("smartscript_depot.ledger")
            store_cls = getattr(ledger_mod, "MerkleLedgerStore", None)
            engine_cls = getattr(ledger_mod, "TimeTravelReplayEngine", None)
            spec_cls = getattr(ledger_mod, "ReplayStepSpec", None)
            if not (callable(store_cls) and callable(engine_cls) and callable(spec_cls)):
                return {
                    "recorded": False,
                    "available": False,
                    "db_path": str(db_path),
                    "run_id": run_id,
                }
            db_path.parent.mkdir(parents=True, exist_ok=True)
            node_deps = {n.id: tuple(n.depends_on) for n in plan.nodes}
            specs = []
            for rec in node_receipts:
                payload = {
                    "node_id": rec.node_id,
                    "status": rec.status,
                    "ok": rec.status not in {"error", "blocked"},
                    "error": rec.error,
                    "output": rec.output
                    if isinstance(rec.output, (dict, list, str, int, float, bool, type(None)))
                    else str(rec.output),
                }
                specs.append(
                    spec_cls(
                        step_id=rec.node_id,
                        fn=lambda _x, _p=payload: _p,
                        op_id=rec.node_kind,
                        depends_on=node_deps.get(rec.node_id, ()),
                        cost_usd=float(rec.estimated_cost_usd),
                    )
                )
            store = store_cls(db_path)
            engine = engine_cls(store)
            recorded = engine.record_run(
                specs,
                {"plan_id": plan.plan_id, "status": status},
                script_id=str(plan.plan_id),
                run_id=run_id,
                metadata={"plan_id": plan.plan_id, "status": status},
            )
            merkle_root = getattr(recorded, "merkle_root", None) or getattr(recorded, "root_hash", None)
            return {
                "recorded": True,
                "available": True,
                "db_path": str(db_path),
                "run_id": str(getattr(recorded, "run_id", run_id)),
                "merkle_root": str(merkle_root) if merkle_root else None,
                "leaf_count": len(specs),
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Frontier Merkle ledger recording skipped (fail-open): %s", exc)
            return {
                "recorded": False,
                "available": False,
                "db_path": str(db_path),
                "run_id": run_id,
                "error": f"{type(exc).__name__}: {exc}",
            }
        finally:
            if store is not None:
                close_fn = getattr(store, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:  # noqa: BLE001, S110
                        pass

    def _compute_frontier_causal_blame(
        self,
        *,
        plan: DagPlan,
        node_receipts: list[NodeExecutionReceipt],
        run_id: str,
    ) -> dict[str, Any] | None:
        if not self.enable_causal_blame or not any(r.status == "error" for r in node_receipts):
            return None
        try:
            bridge = importlib.import_module("fractalpus.bridges.ssdepot_v030_optimizer")
            blame_fn = getattr(bridge, "run_counterfactual_blame", None)
            if not callable(blame_fn):
                return None
            node_deps = {n.id: list(n.depends_on) for n in plan.nodes}
            obs = {
                "dag_id": str(plan.plan_id),
                "run_id": run_id,
                "steps": [
                    {
                        "id": rec.node_id,
                        "depends_on": node_deps.get(rec.node_id, []),
                        "ok": rec.status not in {"error", "blocked"},
                        "value": rec.output
                        if isinstance(rec.output, (dict, list, str, int, float, bool, type(None)))
                        else str(rec.output),
                        "error": rec.error,
                        "cost_usd": float(rec.estimated_cost_usd),
                        "latency_ms": float(rec.latency_ms),
                        "kind": rec.node_kind,
                    }
                    for rec in node_receipts
                ],
            }
            result = blame_fn(observation_source=obs, run_id=run_id)
            if not isinstance(result, Mapping):
                return None
            causal_receipt = result.get("causal_receipt")
            blame_scores: dict[str, float] = {}
            minimal_failing_steps: list[str] = []
            if isinstance(causal_receipt, Mapping):
                ranked = causal_receipt.get("ranked_attributions") or []
                if isinstance(ranked, Sequence):
                    for item in ranked:
                        if isinstance(item, Mapping):
                            sid = item.get("node_id") or item.get("step_id") or item.get("id")
                            score = item.get("shapley_value", item.get("blame_score", item.get("score")))
                            if sid is not None and score is not None:
                                blame_scores[str(sid)] = float(score)
                raw_min = causal_receipt.get("minimal_failing_subset") or []
                if isinstance(raw_min, Sequence) and not isinstance(raw_min, (str, bytes)):
                    minimal_failing_steps = [str(s) for s in raw_min]
            return {
                "installed": bool(result.get("installed", False)),
                "available": bool(result.get("available", False)),
                "ok": bool(result.get("ok", False)),
                "blame_scores": blame_scores,
                "minimal_failing_steps": minimal_failing_steps,
                "causal_receipt": causal_receipt,
                "error": result.get("error"),
            }
        except Exception as exc:  # noqa: BLE001
            logger.debug("Frontier causal blame skipped (fail-open): %s", exc)
            return {
                "installed": False,
                "available": False,
                "ok": False,
                "blame_scores": {},
                "minimal_failing_steps": [],
                "causal_receipt": None,
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _run_preflight_breakers(self) -> list[BreakerResult]:
        results = [
            check_g1_preflight(
                worktree_path=self.worktree_path,
                required_paths=self.required_paths,
                required_commands=self.required_commands,
                require_python=self.require_python,
                min_free_bytes=self.min_free_bytes,
            )
        ]
        if self.contract_required_keys or any(
            x is not None
            for x in (self.contract_payload, self.contract_timestamp_iso, self.contract_max_age_s, self.cli_path, self.expected_subcommands)
        ):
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
        if self.forbidden_paths or any(
            x is not None for x in (self.lock_path, self.lock_pid, self.repo_root, self.base_ref, self.head_ref)
        ):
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
        if self.payload_required_keys or any(
            x is not None
            for x in (self.raw_payload, self.payload_max_bytes, self.outage_tracker, self.branch_name, self.conflict_probe, self.gate_exit_codes)
        ):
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

    def _resolve_private_cerebellum_dir(self) -> Path | None:
        candidate = Path(self.cerebellum_dir) if self.cerebellum_dir is not None else (
            Path(self.repo_root) / ".ops" / "cerebellum" if self.repo_root is not None else Path(".ops") / "cerebellum"
        )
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
        native_blood: bool = False,
        native_fallback_reason: str | None = None,
        frontier_verification: dict[str, Any] | None = None,
        merkle_ledger: dict[str, Any] | None = None,
        causal_blame: dict[str, Any] | None = None,
    ) -> SmartScriptDagReceipt:
        total_latency_ms = (time.perf_counter() - t0) * 1000.0
        total_tokens = sum(r.tokens_used for r in node_receipts)
        total_cost = sum(r.estimated_cost_usd for r in node_receipts)
        hosted_jev_calls = sum(1 for r in node_receipts if r.execution_tier == "tier2_jev_s1")
        tier3_escalations = sum(
            1 for r in node_receipts if r.execution_tier == "tier3_escalate_s2" or r.status == "escalated"
        )
        plan_hash = str(getattr(plan, "plan_hash", None) or canonical_hash(plan.to_dict()))
        if g8_verdict is None:
            g8_verdict = _fold_depot_verdict(status, plan_hash)
        receipt = SmartScriptDagReceipt(
            plan_id=plan.plan_id,
            plan_hash=plan_hash,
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
            backend=_NATIVE_BLOOD_BACKEND if native_blood else _ACTIVE_BACKEND,
            native_blood=bool(native_blood),
            native_fallback_reason=native_fallback_reason,
            frontier_verification=frontier_verification,
            merkle_ledger=merkle_ledger,
            causal_blame=causal_blame,
        )
        if self.receipt_path is not None:
            receipt.write_jsonl(self.receipt_path)
        if not self.dry_run:
            try:
                _comp_exec = {
                    "executed_count": len(node_receipts),
                    "zero_dollar_hits": sum(1 for r in node_receipts if r.estimated_cost_usd == 0.0 and r.status == "ok"),
                    "total_wall_ms": total_latency_ms,
                    "total_tokens": total_tokens,
                }
                measure_compounding_delta(
                    {"total_count": len(node_receipts), "zero_dollar_hits": 0},
                    _comp_exec,
                )
            except Exception as exc:  # noqa: BLE001 — fail-open compounding telemetry
                logger.debug("Compounding delta measurement skipped: %s", exc)
            _emit_smartscript_live_receipt(
                script_id=plan.plan_id,
                status=status,
                cost_usd=total_cost,
                tokens_used=total_tokens,
                native_blood=bool(native_blood),
                elapsed_ms=total_latency_ms,
                timestamp_utc=receipt.finished_at_utc,
                repo_root=self.repo_root,
            )
        if not self.dry_run and status == "ok":
            target_dir = self._resolve_private_cerebellum_dir()
            if target_dir is not None:
                if self.receipt_path is None:
                    try:
                        target_dir.mkdir(parents=True, exist_ok=True)
                        with (target_dir / "exec_receipts.jsonl").open("a", encoding="utf-8") as fh:
                            fh.write(receipt.to_jsonl_line() + "\n")
                    except Exception:  # noqa: BLE001, S110
                        pass
                if self.record_trajectories:
                    _record_dag_cerebellum_trajectory(
                        plan=plan,
                        plan_hash=plan_hash,
                        wave_count=wave_count,
                        status=status,
                        node_receipts=node_receipts,
                        total_latency_ms=total_latency_ms,
                        total_tokens=total_tokens,
                        timestamp_utc=receipt.finished_at_utc,
                        state_dir=target_dir,
                        repo_root=self.repo_root,
                    )
        return receipt

    def _resolve_portal_verb_handler(self, verb_id: str) -> Callable[..., Any] | None:
        if verb_id in self.callables and callable(self.callables[verb_id]):
            return self.callables[verb_id]
        return None

    def _plan_is_native_compatible(self, plan: DagPlan) -> bool:
        if not plan.nodes:
            return False
        native_kinds = {"det", "pure_transform", "transform", "command", "native_command"}
        for node in plan.nodes:
            if node.kind not in native_kinds:
                return False
            spec = node.spec
            if spec.get("callable") is not None or spec.get("portal_verb") is not None:
                return False
            target_id = spec.get("target_id")
            if isinstance(target_id, str) and target_id.strip() in self.callables:
                return False
            hybrid_anchor = _extract_hybrid_anchor(node)
            blocked, _ = is_tier_b_blocked_step(_build_step_proxy(node, hybrid_anchor))
            if blocked:
                return False
        return True

    def try_native_blood_fast_path(
        self,
        plan: DagPlan,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Attempt default-ON native ``.blood`` DAG execution; return bridge result or ``None``."""
        if not self.prefer_native or not self._plan_is_native_compatible(plan):
            return None
        steps: list[dict[str, Any]] = []
        for node in plan.nodes:
            spec = dict(node.spec)
            step: dict[str, Any] = {
                "id": node.id,
                "depends_on": list(node.depends_on),
            }
            if node.kind in {"command", "native_command"} or spec.get("argv") or spec.get("command_argv"):
                step["kind"] = "command"
                step["argv"] = list(spec.get("argv") or spec.get("command_argv") or [])
            else:
                step["kind"] = "pure_transform"
                for k in ("op", "transform", "template", "value", "input", "values", "args", "sep", "path"):
                    if k in spec:
                        step[k] = spec[k]
            steps.append(step)
        workflow = {
            "schema_version": "smartscript.v2",
            "workflow_id": str(plan.plan_id),
            "input_schema": [],
            "steps": steps,
        }
        raw_inputs = dict(context["inputs"]) if isinstance((context or {}).get("inputs"), Mapping) else dict(context or {})
        return execute_smartscript_v2_dag(
            workflow,
            raw_inputs,
            dry_run=self.dry_run,
            prefer_native=True,
            native_bin=self.native_bin,
        )

    def execute(
        self,
        plan: DagPlan | Mapping[str, Any],
        *,
        context: Mapping[str, Any] | None = None,
    ) -> SmartScriptDagReceipt:
        t0 = time.perf_counter()
        started_at_utc = _utc_now_iso()
        if not isinstance(plan, (DagPlan, Mapping)):
            raise DagValidationError(f"DAG plan must be a DagPlan or mapping, got {type(plan).__name__}")
        dag_plan = lift_plan(plan) if isinstance(plan, Mapping) else plan
        _validate_dag_plan_nodes(dag_plan)
        ctx: dict[str, Any] = dict(context or {})

        adaptive_concurrency = resolve_adaptive_concurrency(requested=self.requested_concurrency)
        effective_workers = max(1, int(adaptive_concurrency.get("effective_concurrency", 1)))

        preflight_results = self._run_preflight_breakers()
        all_breaker_dicts = [r.to_dict() for r in preflight_results]
        for br in preflight_results:
            if br.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(f"Preflight breaker {br.breaker} tripped: {br.reason}", breaker_result=br)
                return self._finalize_receipt(
                    plan=dag_plan, status="blocked", started_at_utc=started_at_utc, t0=t0,
                    adaptive_concurrency=adaptive_concurrency, wave_count=0, node_receipts=[],
                    breaker_results=all_breaker_dicts, error=br.reason,
                )

        frontier_verification = self._run_frontier_pre_execution_gate(dag_plan)
        if (
            self.enforce_ifc
            and isinstance(frontier_verification, Mapping)
            and frontier_verification.get("available") is True
            and frontier_verification.get("ok") is False
        ):
            ifc_err = str(
                frontier_verification.get("error")
                or "Static CaMeL IFC policy rejected DAG execution"
            )
            if self.raise_on_block:
                raise DagExecutionError(f"Static CaMeL IFC blocked plan {dag_plan.plan_id!r}: {ifc_err}")
            return self._finalize_receipt(
                plan=dag_plan,
                status="blocked",
                started_at_utc=started_at_utc,
                t0=t0,
                adaptive_concurrency=adaptive_concurrency,
                wave_count=0,
                node_receipts=[],
                breaker_results=all_breaker_dicts,
                error=ifc_err,
                frontier_verification=dict(frontier_verification),
            )

        native_fallback_reason: str | None = None
        if self.prefer_native:
            native_res = self.try_native_blood_fast_path(dag_plan, context=ctx)
            if isinstance(native_res, Mapping):
                if native_res.get("used_native") is True:
                    native_steps = native_res.get("steps") or []
                    node_by_id = {n.id: n for n in dag_plan.nodes}
                    n_receipts = [
                        NodeExecutionReceipt(
                            node_id=str(s.get("id", "")),
                            node_kind=node_by_id[str(s.get("id", ""))].kind
                            if str(s.get("id", "")) in node_by_id
                            else str(s.get("kind", "det")),
                            wave_index=0,
                            execution_tier="tier0_native_blood",
                            status="ok" if s.get("ok") else "error",
                            latency_ms=float(native_res.get("native_elapsed_ms") or 0.0)
                            / max(1, len(native_steps)),
                            output=s.get("output"),
                            error=str(s["error"]) if s.get("error") else None,
                            backend=_NATIVE_BLOOD_BACKEND,
                        )
                        for s in native_steps
                        if isinstance(s, Mapping)
                    ]
                    overall_native = "ok" if native_res.get("ok") else "error"
                    return self._finalize_receipt(
                        plan=dag_plan,
                        status=overall_native,
                        started_at_utc=started_at_utc,
                        t0=t0,
                        adaptive_concurrency=adaptive_concurrency,
                        wave_count=1 if n_receipts else 0,
                        node_receipts=n_receipts,
                        breaker_results=all_breaker_dicts,
                        error=str(native_res["error"]) if native_res.get("error") else None,
                        native_blood=True,
                        native_fallback_reason=None,
                        frontier_verification=frontier_verification,
                    )
                native_fallback_reason = str(
                    native_res.get("fallback_reason") or "native_fallback"
                )
            else:
                native_fallback_reason = "nodes_incompatible"
        else:
            native_fallback_reason = "prefer_native_disabled"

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
                        wave_nodes[0], wave_index=wave_index, context=ctx,
                        outputs=outputs, completed_ids=completed_ids, skipped_ids=skipped_ids,
                    )
                ]
            else:
                with ThreadPoolExecutor(max_workers=effective_workers) as pool:
                    futures = [
                        pool.submit(
                            self._execute_node, node, wave_index=wave_index, context=dict(ctx),
                            outputs=dict(outputs), completed_ids=set(completed_ids), skipped_ids=set(skipped_ids),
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
                skipped_ids.update(new_skips)
                g8_verdicts_collected.extend(_extract_g8_verdicts(node.spec))
                g8_verdicts_collected.extend(_extract_g8_verdicts(receipt.output))

        g8_summary: dict[str, Any] | None = None
        if g8_verdicts_collected:
            reduced = reduce_g8_verdicts(g8_verdicts_collected)
            g8_summary = reduced.to_dict() if hasattr(reduced, "to_dict") else dict(reduced)  # type: ignore[arg-type]

        statuses = {r.status for r in node_receipts}
        overall = "error" if "error" in statuses else ("blocked" if "blocked" in statuses else ("escalated" if "escalated" in statuses else "ok"))

        run_id = f"{dag_plan.plan_id}-{uuid.uuid4().hex[:12]}"
        merkle_ledger = self._record_frontier_merkle_ledger(
            plan=dag_plan,
            node_receipts=node_receipts,
            run_id=run_id,
            status=overall,
        )
        causal_blame = (
            self._compute_frontier_causal_blame(
                plan=dag_plan,
                node_receipts=node_receipts,
                run_id=run_id,
            )
            if overall == "error"
            else None
        )

        return self._finalize_receipt(
            plan=dag_plan, status=overall, started_at_utc=started_at_utc, t0=t0,
            adaptive_concurrency=adaptive_concurrency, wave_count=len(waves),
            node_receipts=node_receipts, breaker_results=all_breaker_dicts, g8_verdict=g8_summary,
            native_blood=False,
            native_fallback_reason=native_fallback_reason,
            frontier_verification=frontier_verification,
            merkle_ledger=merkle_ledger,
            causal_blame=causal_blame,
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
            return _mk_receipt(node, wave_index, "tier0_det", "skipped", t0), new_skips

        hybrid_anchor = _extract_hybrid_anchor(node)
        blocked, block_reason = is_tier_b_blocked_step(_build_step_proxy(node, hybrid_anchor))
        if blocked:
            if self.raise_on_block:
                raise TierBBlockedError(f"Node {node.id!r} blocked by Tier-B gate: {block_reason}")
            return _mk_receipt(node, wave_index, "tier0_det", "blocked", t0, error=block_reason), new_skips

        # G4 author loop check
        diff_hashes = node.spec.get("diff_hashes", context.get("diff_hashes"))
        already_satisfied = bool(node.spec.get("already_satisfied", context.get("already_satisfied", False)))
        if diff_hashes is not None or already_satisfied:
            g4 = check_g4_author_loop(
                diff_hashes=tuple(diff_hashes) if diff_hashes is not None else (),
                already_satisfied=already_satisfied,
            )
            node_breakers.append(g4.to_dict())
            if g4.status == "VERIFIED_NOOP":
                return _mk_receipt(node, wave_index, "tier0_det", "verified_noop", t0, node_breakers, output={"exit_code": 0, "status": "VERIFIED_NOOP"}), new_skips
            if g4.status == "TRIP":
                if self.raise_on_block:
                    raise BreakerTrippedError(f"Node {node.id!r} tripped G4: {g4.reason}", breaker_result=g4)
                return _mk_receipt(node, wave_index, "tier0_det", "blocked", t0, node_breakers, error=g4.reason), new_skips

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
                    raise BreakerTrippedError(f"Node {node.id!r} tripped G2: {g2.reason}", breaker_result=g2)
                return _mk_receipt(node, wave_index, "tier0_det", "blocked", t0, node_breakers, error=g2.reason), new_skips

        try:
            kind = node.kind
            if kind == "jev_s1" or (hybrid_anchor is not None and hybrid_anchor.node_tier == "system1_jev"):
                return self._run_jev_s1_node(node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "embedded_s2":
                return self._run_embedded_s2_node(node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "agentic_explore":
                return self._run_agentic_explore_node(node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "escalate_s2":
                return self._run_escalate_s2_node(node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "multimodal_s2":
                return self._run_multimodal_s2_node(node, wave_index=wave_index, context=context, outputs=outputs, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "ghost_hands_act":
                return self._run_ghost_hands_act_node(node, wave_index=wave_index, context=context, node_breakers=node_breakers, t0=t0), new_skips
            if kind == "det":
                det_out = self._run_det_node(node, context)
                _validate_node_output(det_out, path=f"node[{node.id!r}].output")
                return _mk_receipt(node, wave_index, "tier0_det", "ok", t0, node_breakers, output=det_out), new_skips
            if kind == "call":
                out, err, meta = self._run_call_node(node, context)
                return _mk_receipt(
                    node, wave_index, "subplaybook", "error" if err else "ok", t0, node_breakers,
                    tokens_used=int(meta.get("tokens_used", 0)),
                    estimated_cost_usd=float(meta.get("estimated_cost_usd", 0.0)),
                    output=out, error=err, cache_hit=bool(meta.get("cache_hit", False)),
                ), new_skips
            if kind == "race":
                raw_arms = node.spec.get("arms", ())
                arms = {name: self.callables[name] for name in raw_arms if name in self.callables} if isinstance(raw_arms, Sequence) else {}
                out = run_speculative_race(
                    arms or self.callables, context,
                    quorum=int(node.spec.get("quorum", 1)),
                    timeout_s=node.spec.get("timeout_s"),
                )
                return _mk_receipt(node, wave_index, "tier1_speculative", "ok" if out.get("ok") else "error", t0, node_breakers, output=out), new_skips
            if kind == "speculate":
                fast_fn = self.callables.get(str(node.spec.get("fast", "")))
                deep_fn = self.callables.get(str(node.spec.get("deep", "")))
                if not callable(fast_fn) or not callable(deep_fn):
                    raise DagExecutionError(f"Speculate node {node.id!r} requires registered 'fast' and 'deep' callables")
                out = run_speculative_pair(
                    fast_fn, deep_fn, context,
                    confidence_threshold=float(node.spec.get("confidence_threshold", 0.85)),
                    timeout_s=node.spec.get("timeout_s"),
                    parallel_launch=bool(node.spec.get("parallel_launch", True)),
                )
                return _mk_receipt(node, wave_index, "tier1_speculative", "ok" if out.get("ok") else "error", t0, node_breakers, output=out), new_skips
            if kind == "seq":
                children = list(node.spec.get("children", ()))
                done = [c for c in children if c in completed_ids]
                pending = [c for c in children if c not in completed_ids]
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"children": children, "completed": done, "pending": pending}), new_skips
            if kind == "parallel":
                meta = resolve_adaptive_concurrency(requested=node.spec.get("requested_concurrency", self.requested_concurrency))
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"adaptive_concurrency": meta}), new_skips
            if kind == "branch":
                routes = node.spec.get("routes", {})
                selected_key = str(_evaluate_condition(node.spec.get("condition"), context, outputs))
                selected_target = routes.get(selected_key) if isinstance(routes, Mapping) else None
                if isinstance(routes, Mapping):
                    new_skips.update(
                        target for key, target in routes.items()
                        if str(key) != selected_key and isinstance(target, str) and target != selected_target
                    )
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"selected_key": selected_key, "selected_target": selected_target}), new_skips
            if kind == "map":
                items = list(node.spec.get("items", context.get(node.spec.get("items_key", "items"), ())))
                fn_name = node.spec.get("callable")
                fn = self.callables.get(fn_name) if isinstance(fn_name, str) else None
                if HAS_SMARTSCRIPT_DEPOT and _DepotMap is not None and _DepotInvoke is not None and callable(fn):
                    res = _DepotMap(_DepotInvoke("local", fn=fn))(items, _DepotExecContext(inputs=dict(context)))
                    mapped = list(res.value) if res.value is not None else []
                else:
                    mapped = [fn(item) if callable(fn) else item for item in items]
                return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"items": mapped, "count": len(mapped)}), new_skips
            if kind == "try_fallback":
                has_committed = bool(node.spec.get("has_committed", False))
                post_commit_deopt = bool(node.spec.get("post_commit_deopt", False))
                primary, fallback = node.spec.get("primary"), node.spec.get("fallback")
                primary_fn = self.callables.get(primary) if isinstance(primary, str) else None
                fallback_fn = self.callables.get(fallback) if isinstance(fallback, str) else None
                try:
                    if not callable(primary_fn):
                        raise DagExecutionError(f"Primary callable {primary!r} not found")
                    out = _invoke_callable(primary_fn, context)
                    return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"branch": "primary", "value": out}), new_skips
                except Exception as exc:
                    if has_committed and not post_commit_deopt:
                        raise DagExecutionError(f"Node {node.id!r} failed after commit without post_commit_deopt: {exc}") from exc
                    if not callable(fallback_fn):
                        raise
                    out = _invoke_callable(fallback_fn, context)
                    return _mk_receipt(node, wave_index, "tier1_local", "ok", t0, node_breakers, output={"branch": "fallback", "value": out}), new_skips
            return _mk_receipt(node, wave_index, "tier0_det", "error", t0, node_breakers, error=f"Unsupported node kind: {kind!r}"), new_skips
        except (TierBBlockedError, BreakerTrippedError):
            raise
        except Exception as exc:  # noqa: BLE001
            return _mk_receipt(node, wave_index, "tier0_det", "error", t0, node_breakers, error=f"{type(exc).__name__}: {exc}"), new_skips

    def _run_det_node(self, node: DagNode, context: Mapping[str, Any]) -> Any:
        spec = node.spec
        if spec.get("use_native_portal") or ("command_argv" in spec and spec["command_argv"] is not None):
            raw_inputs: dict[str, Any] = dict(context["inputs"]) if isinstance(context.get("inputs"), Mapping) else {}
            if isinstance(spec.get("inputs"), Mapping):
                raw_inputs.update(spec["inputs"])
            receipt = execute_v2_s0_node(
                node, inputs=raw_inputs, native_bin=spec.get("native_bin"),
                dry_run=bool(spec.get("dry_run", False)),
                prefer_native=bool(spec.get("prefer_native", True)),
                verify_parity=bool(spec.get("verify_parity", False)),
            )
            if isinstance(receipt, ParityReceipt):
                if receipt.native.bucket_a_blocked or receipt.python.bucket_a_blocked:
                    raise DagExecutionError(receipt.native.error or receipt.python.error or "bucket_a_blocked")
                return {
                    "returncode": receipt.native.exit_code, "stdout": receipt.native.stdout,
                    "stderr": receipt.native.stderr, "engine": receipt.native.engine,
                    "differential_match": receipt.differential_match, "parity_receipt": receipt.to_dict(),
                }
            if isinstance(receipt, PortalStepReceipt):
                if receipt.bucket_a_blocked or (not receipt.ok and receipt.engine == "guard"):
                    raise DagExecutionError(receipt.error or "bucket_a_blocked")
                return {
                    "returncode": receipt.exit_code, "stdout": receipt.stdout, "stderr": receipt.stderr,
                    "engine": receipt.engine, "fallback_used": receipt.fallback_used,
                    "fallback_reason": receipt.fallback_reason, "coerced_inputs": receipt.coerced_inputs,
                }

        explicit_verb = spec.get("portal_verb")
        verb_id_raw = explicit_verb if explicit_verb is not None else spec.get("target_id")
        if isinstance(verb_id_raw, str) and verb_id_raw.strip():
            handler = self._resolve_portal_verb_handler(verb_id_raw.strip())
            if handler is not None:
                return _invoke_portal_verb_handler(handler, _extract_portal_verb_params(spec), context)
            if explicit_verb is not None:
                raise DagExecutionError(f"Portal verb {verb_id_raw.strip()!r} not registered")

        if "callable" in spec and spec["callable"] is not None:
            name = spec["callable"]
            fn = name if callable(name) else self.callables.get(str(name))
            if not callable(fn):
                raise DagExecutionError(f"Deterministic callable {name!r} not registered")
            if HAS_SMARTSCRIPT_DEPOT and _DepotInvoke is not None:
                res = _DepotInvoke("local", fn=lambda inp, _ctx: _invoke_callable(fn, inp))(context, _DepotExecContext(inputs=dict(context)))
                if not res.ok:
                    raise DagExecutionError(res.error or "det_callable_failed")
                return res.value
            return _invoke_callable(fn, context)

        if "command" in spec and spec["command"] is not None:
            cmd = spec["command"]
            argv = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd]
            proc = subprocess.run(argv, shell=False, capture_output=True, text=True, check=False, **windows_silent_subprocess_kwargs())
            return {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

        return {"ref": spec["ref"]} if "ref" in spec else {"node_id": node.id, "kind": "det"}

    def _run_call_node(self, node: DagNode, context: Mapping[str, Any]) -> tuple[Any, str | None, dict[str, Any]]:
        spec = node.spec
        explicit_verb = spec.get("portal_verb")
        verb_id_raw = explicit_verb if explicit_verb is not None else spec.get("target_id")
        if isinstance(verb_id_raw, str) and verb_id_raw.strip():
            handler = self._resolve_portal_verb_handler(verb_id_raw.strip())
            if handler is not None:
                return _invoke_portal_verb_handler(handler, _extract_portal_verb_params(spec), context), None, {}
            if explicit_verb is not None:
                return None, f"Portal verb {verb_id_raw.strip()!r} not registered", {}
        if self.subplaybook_executor is not None:
            return self.subplaybook_executor(node, context), None, {}
        if self.subplaybook_composer is not None:
            pid, digest = parse_immutable_ref(str(spec.get("ref") or ""))
            bindings = dict(spec["input_bindings"]) if isinstance(spec.get("input_bindings"), Mapping) else {}
            anchor = SubPlaybookAnchor(
                target_playbook_id=pid, target_version=spec.get("target_version"),
                target_sha256=digest, input_bindings=bindings,
            )
            rec = self.subplaybook_composer.invoke(anchor, context, use_cache=bool(spec.get("use_cache", True)))
            return rec.to_dict(), None, {
                "cache_hit": bool(rec.cache_hit),
                "tokens_used": int(rec.tokens_used),
                "estimated_cost_usd": float(rec.estimated_cost_usd),
            }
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
        is_packed = (
            ("questions" in node.spec and node.spec["questions"] is not None)
            or ("question_pack" in node.spec and node.spec["question_pack"] is not None)
        )
        wire_questions: Any = node.spec.get("questions", ())
        if is_packed:
            raw_questions = (
                node.spec.get("questions")
                if node.spec.get("questions") is not None
                else node.spec.get("question_pack")
            )
            normalized_qs: list[dict[str, Any]] = []
            if isinstance(raw_questions, Sequence) and not isinstance(raw_questions, (str, bytes)):
                for item in raw_questions:
                    if isinstance(item, Mapping):
                        q = dict(item)
                        if "type" not in q and "wire_type" in q:
                            q["type"] = q["wire_type"]
                        normalized_qs.append(q)
                    else:
                        normalized_qs.append(item)  # type: ignore[arg-type]
            pack = JevQuestionPack(
                questions=normalized_qs,
                reverse_choices=bool(node.spec.get("debias_choice", True)),
            )
            wire_questions = pack.to_wire_questions()
        try:
            decision = ask_s1_pack(
                node.spec.get("state", context.get("state", {})),
                wire_questions,
                model=model_id,
                budget_ledger=self.budget_ledger,
                budget_scope=self.budget_scope,
                conformal_gate=self.conformal_gate,
                ask_pack_fn=self.ask_pack_fn,
            )
        except InsufficientBudgetError as exc:
            return _mk_receipt(node, wave_index, "tier2_jev_s1", "blocked", t0, node_breakers, jev_model_id=model_id, error=f"InsufficientBudgetError: {exc}")

        in_tok, out_tok = int(decision.input_tokens or 0), int(decision.output_tokens or 0)
        status, tri_state = "ok", decision.tri_state
        output: dict[str, Any] = {"answer": decision.answer, "skipped_reason": decision.skipped_reason, "answered_model": decision.answered_model}
        if is_packed:
            raw_vrs = getattr(decision, "verification_records", None) or {}
            serialized_vrs: dict[str, Any] = {}
            score_mad_confidence: dict[str, Any] = {}
            if isinstance(raw_vrs, Mapping):
                for qid, rec in raw_vrs.items():
                    if callable(getattr(rec, "to_dict", None)):
                        serialized_vrs[str(qid)] = rec.to_dict()
                    elif is_dataclass(rec) and not isinstance(rec, type):
                        serialized_vrs[str(qid)] = asdict(rec)
                    else:
                        serialized_vrs[str(qid)] = rec
                    mad_conf = getattr(rec, "mad_confidence", None)
                    if mad_conf is not None:
                        score_mad_confidence[str(qid)] = mad_conf
            output["per_question_confidences"] = dict(getattr(decision, "per_question_confidences", {}) or {})
            output["per_question_answers"] = dict(getattr(decision, "per_question_answers", {}) or {})
            output["verification_records"] = serialized_vrs
            output["score_mad_confidence"] = score_mad_confidence
            output["debiasing"] = {
                "enabled": bool(node.spec.get("debias_choice", True)),
                "packing_mode": node.spec.get("packing_mode"),
                "ecoc_config": node.spec.get("ecoc_config"),
            }
        if decision.status == "error" or (decision.skipped_reason and decision.answer is None):
            status, tri_state = "escalated", "escalate"
            handler = self._get_effective_s2_handler()
            if handler is not None:
                route_info = resolve_escalate_s2_route(gear=node.spec.get("gear"), tier=str(node.spec.get("tier", "peer_sniper")))
                output["escalation_route"] = route_info
                output["s2_result"] = handler(node, context, route_info)
        return _mk_receipt(
            node, wave_index, "tier2_jev_s1", status, t0, node_breakers,
            tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok,
            estimated_cost_usd=estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0,
            jev_call_id=decision.call_id, jev_model_id=decision.answered_model or model_id,
            tri_state=tri_state, output=output,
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
        max_tokens, temperature = spec.get("max_tokens"), spec.get("temperature")
        verify_with_jev_s1 = bool(spec.get("verify_with_jev_s1", False))
        fallback_kind = spec.get("fallback_kind")

        render_vars: dict[str, Any] = {**context, **outputs}
        bindings = spec.get("input_bindings")
        if isinstance(bindings, Mapping):
            for var_name, src_key in bindings.items():
                if isinstance(src_key, str):
                    render_vars[str(var_name)] = outputs[src_key] if src_key in outputs else context.get(src_key, src_key)
                else:
                    render_vars[str(var_name)] = src_key

        class _SafeDict(dict[str, Any]):
            def __missing__(self, key: str) -> str:
                return "{" + key + "}"

        rendered_prompt = template.format_map(_SafeDict(render_vars))
        est_in = max(1, len(rendered_prompt) // 4)
        est_out = int(max_tokens) if isinstance(max_tokens, int) and max_tokens > 0 else 256
        reservation_id: str | None = None
        if self.budget_ledger is not None:
            try:
                reservation_id = self.budget_ledger.reserve(
                    agent_id=f"embedded_s2:{node.id}",
                    scope_key=self.budget_scope,
                    estimated_usd=estimate_embedded_s2_cost_usd(est_in, est_out),
                ).reservation_id
            except InsufficientBudgetError as exc:
                return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "blocked", t0, node_breakers, model_id=model_id, error=f"InsufficientBudgetError: {exc}")

        def _fallback(reason: str, unconfigured: bool = False) -> NodeExecutionReceipt:
            if self.budget_ledger is not None and reservation_id is not None:
                try:
                    self.budget_ledger.rollback(reservation_id, reason=reason)
                except Exception:  # noqa: BLE001, S110
                    pass
            if fallback_kind == "det":
                fn = self.callables.get(str(spec.get("fallback_callable", "")))
                return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "fallback", t0, node_breakers, model_id=model_id, output={"fallback_kind": "det", "value": _invoke_callable(fn, context) if callable(fn) else None, "reason": reason}, error=reason)
            if fallback_kind == "escalate_s2":
                route = resolve_escalate_s2_route(gear=spec.get("gear"), tier=str(spec.get("tier", "peer_sniper")))
                s2_res = self.s2_handler(node, context, route) if self.s2_handler is not None else None
                return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "fallback", t0, node_breakers, model_id=model_id, output={"fallback_kind": "escalate_s2", "route": route, "s2_result": s2_res, "reason": reason}, error=reason)
            if fallback_kind == "hold":
                return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "fallback", t0, node_breakers, model_id=model_id, output={"fallback_kind": "hold", "verdict": "hold", "reason": reason}, error=reason)
            return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "skipped_unconfigured" if unconfigured else "error", t0, node_breakers, model_id=model_id, error=reason)

        try:
            if self.embedded_s2_fn is not None:
                resp = dict(self.embedded_s2_fn(prompt=rendered_prompt, system_prompt=system_prompt, model=model_id, output_schema=output_schema, max_tokens=max_tokens, temperature=temperature, node=node, context=context))
            else:
                resp = _invoke_openrouter_embedded_s2(prompt=rendered_prompt, system_prompt=system_prompt, model=model_id, max_tokens=max_tokens, temperature=temperature, output_schema=output_schema, base_url=spec.get("base_url") or self.openrouter_base_url)
        except Exception as exc:  # noqa: BLE001
            return _fallback(f"{type(exc).__name__}: {exc}")

        resp_status = str(resp.get("status", "ok")).lower()
        if resp_status == "unconfigured":
            return _fallback(str(resp.get("reason") or "OPENROUTER_API_KEY missing"), unconfigured=True)
        if resp_status == "error":
            return _fallback(str(resp.get("error") or "embedded_s2_call_failed"))

        in_tok = int(resp.get("input_tokens", est_in) or 0)
        out_tok = int(resp.get("output_tokens", 0) or 0)
        cache_hit = bool(resp.get("cache_hit", False))
        actual_cost = estimate_embedded_s2_cost_usd(in_tok, out_tok, cache_hit=cache_hit)
        used_model = str(resp.get("model") or model_id)
        if self.budget_ledger is not None and reservation_id is not None:
            try:
                self.budget_ledger.commit(reservation_id, actual_usd=actual_cost)
            except Exception:  # noqa: BLE001, S110
                pass

        raw_content = resp.get("content", "")
        parsed_content: Any = raw_content
        if output_schema == "json_object" or isinstance(output_schema, Mapping):
            ok_json, parsed_obj = (True, dict(raw_content)) if isinstance(raw_content, Mapping) else _parse_json_output(str(raw_content))
            if not ok_json or not isinstance(parsed_obj, Mapping):
                return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "error", t0, node_breakers, tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok, estimated_cost_usd=actual_cost, model_id=used_model, output={"raw_content": raw_content, "model": used_model}, error="output_schema_validation_failed: expected JSON object", cache_hit=cache_hit)
            if isinstance(output_schema, Mapping):
                missing_keys = [k for k in output_schema if k not in parsed_obj]
                if missing_keys:
                    return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "error", t0, node_breakers, tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok, estimated_cost_usd=actual_cost, model_id=used_model, output={"parsed": dict(parsed_obj), "model": used_model}, error=f"output_schema_validation_failed: missing required keys {sorted(missing_keys)}", cache_hit=cache_hit)
            parsed_content = dict(parsed_obj)

        out_payload: dict[str, Any] = {"content": parsed_content, "model": used_model}
        tri_state: str | None = None
        if verify_with_jev_s1:
            jd = ask_s1_pack(
                {"prompt": rendered_prompt, "embedded_s2_output": parsed_content},
                [{"id": "claims_match_receipts", "type": "noul", "prompt": "Do the embedded_s2 output claims match the provided inputs and receipts?"}],
                model=HOSTED_JEV_MODEL_ID, budget_ledger=self.budget_ledger, budget_scope=self.budget_scope,
                conformal_gate=self.conformal_gate, ask_pack_fn=self.ask_pack_fn,
            )
            tri_state = jd.tri_state
            out_payload["jev_s1_verification"] = {"status": jd.status, "answer": jd.answer, "tri_state": jd.tri_state, "skipped_reason": jd.skipped_reason}
        return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "ok", t0, node_breakers, tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok, estimated_cost_usd=actual_cost, model_id=used_model, tri_state=tri_state, output=out_payload, cache_hit=cache_hit)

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
        engine_ctx = {**context, **outputs}
        goal = str(spec.get("goal") or spec.get("prompt") or "")
        initial_files, output_schema = spec.get("initial_files"), spec.get("output_schema")

        if self.agentic_engine is not None:
            if callable(getattr(self.agentic_engine, "run", None)):
                raw_result = self.agentic_engine.run(goal, context=engine_ctx, initial_files=initial_files, output_schema=output_schema)
            else:
                raw_result = self.agentic_engine(goal, context=engine_ctx, initial_files=initial_files, output_schema=output_schema, node=node)
        else:
            try:
                from fractalpus.smartscripts.agentic_engine import (
                    SmartScriptAgenticEngine,
                )
            except ImportError as exc:
                return _mk_receipt(node, wave_index, "tier_2_5_agentic_explore", "escalated", t0, node_breakers, tri_state="escalate", output={"g8_verdict": "escalate", "status": "intelligence_unavailable", "error": str(exc)}, error=f"agentic_engine_unavailable: {exc}")
            ek: dict[str, Any] = {"repo_root": self.repo_root if self.repo_root is not None else "."}
            for k in ("toolset", "system_prompt", "model", "jev_pre_gate", "jev_final_check"):
                if spec.get(k) is not None:
                    ek[k] = spec[k]
            raw_result = SmartScriptAgenticEngine(**ek).run(goal, context=engine_ctx, initial_files=initial_files, output_schema=output_schema)

        if callable(getattr(raw_result, "to_dict", None)):
            rd = dict(raw_result.to_dict())
        elif is_dataclass(raw_result) and not isinstance(raw_result, type):
            rd = asdict(raw_result)
        elif isinstance(raw_result, Mapping):
            rd = dict(raw_result)
        else:
            rd = {"status": "error", "result": str(raw_result)}

        rec_status = str(rd.get("status") or "")
        if rec_status == "ok":
            node_status, g8_v, tri, err = "ok", "proceed", "proceed", None
        elif rec_status in {"intelligence_unavailable", "escalated"}:
            node_status, g8_v, tri, err = "escalated", "escalate", "escalate", str(rd.get("error") or rd.get("reason") or rec_status)
        else:
            node_status, g8_v, tri, err = "escalated", "hold", "hold", str(rd.get("error") or rd.get("reason") or rec_status or "non_ok_status")

        in_tok, out_tok = int(rd.get("input_tokens") or 0), int(rd.get("output_tokens") or 0)
        tokens_used = int(rd["tokens_used"]) if rd.get("tokens_used") is not None else (in_tok + out_tok)
        model_id = str(rd.get("served_model") or rd.get("model")) if (rd.get("served_model") or rd.get("model")) is not None else None
        jev_ids = rd.get("jev_call_ids")
        jev_call_id = (
            str(jev_ids[0]) if isinstance(jev_ids, Sequence) and not isinstance(jev_ids, (str, bytes)) and jev_ids and jev_ids[0] is not None
            else (str(rd["jev_call_id"]) if rd.get("jev_call_id") is not None else None)
        )
        return _mk_receipt(
            node, wave_index, "tier_2_5_agentic_explore", node_status, t0, node_breakers,
            tokens_used=tokens_used, input_tokens=in_tok, output_tokens=out_tok,
            estimated_cost_usd=float(rd.get("estimated_cost_usd") or 0.0),
            jev_call_id=jev_call_id, model_id=model_id, tri_state=tri,
            output={"g8_verdict": g8_v, "status": rec_status, "model": model_id, "agentic_receipt": rd}, error=err,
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
        route_info = resolve_escalate_s2_route(gear=node.spec.get("gear"), tier=str(node.spec.get("tier", "peer_sniper")))
        handler = self._get_effective_s2_handler()
        if handler is not None:
            res = handler(node, context, route_info)
            if isinstance(res, Mapping) and str(res.get("status", "ok")).lower() in {"error", "unavailable", "unconfigured"}:
                return _mk_receipt(
                    node, wave_index, "tier3_escalate_s2", "escalated", t0, node_breakers,
                    output={"route": route_info, "result": res},
                    error=str(res.get("error") or res.get("status")),
                )
            return _mk_receipt(node, wave_index, "tier3_escalate_s2", "ok", t0, node_breakers, output={"route": route_info, "result": res})
        return _mk_receipt(node, wave_index, "tier3_escalate_s2", "escalated", t0, node_breakers, output={"route": route_info}, error="s2_handler_unavailable")

    def _run_multimodal_s2_node(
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
        template = str(spec.get("prompt_template") or spec.get("prompt") or "")

        class _SafeDict(dict[str, Any]):
            def __missing__(self, key: str) -> str:
                return "{" + key + "}"

        rendered_prompt = template.format_map(_SafeDict({**context, **outputs}))
        route_info = resolve_escalate_s2_route(gear=spec.get("gear"), tier=str(spec.get("tier", "peer_sniper")))
        handler = self._get_effective_s2_handler()
        if handler is None:
            return _mk_receipt(
                node, wave_index, "tier3_multimodal_s2", "escalated", t0, node_breakers,
                tri_state="escalate",
                output={
                    "provider_id": None,
                    "modalities": list(spec.get("require_modalities") or ()),
                    "output": None,
                    "g8_verdict": "escalate",
                    "archived": False,
                    "s2_role": spec.get("s2_role"),
                },
                error="s2_handler_unavailable",
            )
        node_proxy = types.SimpleNamespace(
            id=node.id,
            kind=node.kind,
            depends_on=node.depends_on,
            spec={**spec, "prompt": rendered_prompt},
        )
        raw_resp = handler(node_proxy, context, route_info)
        resp_map = dict(raw_resp) if isinstance(raw_resp, Mapping) else {"status": "ok", "payload": raw_resp}
        resp_status = str(resp_map.get("status", "ok")).lower()
        payload = resp_map.get("payload", resp_map.get("raw_text", raw_resp))
        provider_id = resp_map.get("provider_id")
        modalities = list(resp_map.get("modalities") or spec.get("require_modalities") or ())
        archived = bool(resp_map.get("archived", False))
        valid_g8 = {"proceed", "escalate", "hold", "revise"}
        payload_g8 = str(payload.get("g8_verdict")).lower() if isinstance(payload, Mapping) and payload.get("g8_verdict") is not None else None
        resp_g8 = str(resp_map.get("g8_verdict")).lower() if resp_map.get("g8_verdict") is not None else None
        if payload_g8 in valid_g8:
            g8_verdict = payload_g8
        elif resp_g8 in valid_g8:
            g8_verdict = resp_g8
        else:
            g8_verdict = "proceed" if resp_status == "ok" else "escalate"
        return _mk_receipt(
            node, wave_index, "tier3_multimodal_s2",
            "ok" if resp_status == "ok" else "escalated",
            t0, node_breakers,
            estimated_cost_usd=float(resp_map.get("cost_usd", 0.0) or 0.0),
            model_id=str(resp_map["model"]) if resp_map.get("model") else None,
            tri_state=g8_verdict,
            output={
                "provider_id": provider_id,
                "modalities": modalities,
                "output": payload,
                "g8_verdict": g8_verdict,
                "archived": archived,
                "s2_role": spec.get("s2_role"),
                "ephemeral_cid": resp_map.get("ephemeral_cid"),
                "receipt_sha256": resp_map.get("receipt_sha256"),
            },
            error=resp_map.get("error") if resp_status != "ok" else None,
        )

    def _run_ghost_hands_act_node(
        self,
        node: DagNode,
        *,
        wave_index: int,
        context: Mapping[str, Any],
        node_breakers: list[dict[str, Any]],
        t0: float,
    ) -> NodeExecutionReceipt:
        spec = node.spec
        action = spec.get("action")
        channel = spec.get("channel")
        target = spec.get("target")
        expected_post_state = spec.get("expected_post_state")
        deopt_policy = (
            dict(spec["deopt_policy"])
            if isinstance(spec.get("deopt_policy"), Mapping)
            else {"on_selector_drift": "abort_fail_closed", "fallback_vision": False, "emit_deopt_bailout": True}
        )
        if callable(self.motor_handler):
            raw_res = self.motor_handler(node, context)
        else:
            raw_res = {"status": "unavailable", "error": "motor_handler_unavailable"}
        res_map = dict(raw_res) if isinstance(raw_res, Mapping) else {"status": "ok", "result": raw_res}
        res_status = str(res_map.get("status", "ok")).lower()
        is_drift = bool(
            res_map.get("selector_drift")
            or res_map.get("target_missing")
            or res_status in {"selector_drift", "target_missing", "not_found"}
        )
        if is_drift:
            drift_reason = str(res_map.get("reason") or res_map.get("error") or res_status)
            drift_action = str(deopt_policy.get("on_selector_drift", "abort_fail_closed"))
            fallback_vision = bool(deopt_policy.get("fallback_vision", False))
            deopt_receipt: dict[str, Any] = {
                "deopt_bailout": True,
                "reason": drift_reason,
                "fallback_tier": drift_action,
            }
            if drift_action == "escalate_jev_s1" and fallback_vision:
                jd = ask_s1_pack(
                    {"action": action, "target": target, "drift_reason": drift_reason, "context": context.get("state", {})},
                    [{"id": "target_located", "type": "noul", "instructions": f"Is the intended target {target!r} visible for action {action!r}?"}],
                    model=HOSTED_JEV_MODEL_ID,
                    budget_ledger=self.budget_ledger,
                    budget_scope=self.budget_scope,
                    conformal_gate=self.conformal_gate,
                    ask_pack_fn=self.ask_pack_fn,
                )
                deopt_receipt["vision_result"] = {"status": jd.status, "answer": jd.answer, "tri_state": jd.tri_state}
                return _mk_receipt(
                    node, wave_index, "tier0_motor", "escalated", t0, node_breakers,
                    tri_state="escalate",
                    output={**deopt_receipt, "channel": channel, "action": action, "target": target},
                    error=drift_reason,
                )
            if drift_action == "escalate_multimodal_s2" and fallback_vision:
                s2 = self._get_effective_s2_handler()
                deopt_receipt["vision_result"] = s2(node, context, resolve_escalate_s2_route()) if s2 is not None else None
                return _mk_receipt(
                    node, wave_index, "tier0_motor", "escalated", t0, node_breakers,
                    tri_state="escalate",
                    output={**deopt_receipt, "channel": channel, "action": action, "target": target},
                    error=drift_reason,
                )
            return _mk_receipt(
                node, wave_index, "tier0_motor", "blocked", t0, node_breakers,
                tri_state="hold",
                output={**deopt_receipt, "channel": channel, "action": action, "target": target},
                error=drift_reason,
            )
        ok = res_status == "ok"
        return _mk_receipt(
            node, wave_index, "tier0_motor", "ok" if ok else "error", t0, node_breakers,
            output={
                "action": action,
                "channel": channel,
                "target": target,
                "result": res_map,
                "expected_post_state": expected_post_state,
                "deopt_bailout": False,
            },
            error=None if ok else str(res_map.get("error") or res_status),
        )


# ---------------------------------------------------------------------------
# Cerebellum trajectory recording
# ---------------------------------------------------------------------------

_TEMPLATE_TOKEN_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_FULL_TOKEN_RE = re.compile(r"^\{\{\s*([^{}]+?)\s*\}\}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_MISSING = object()
_TIER_TO_TRAJECTORY_STEP: dict[str, tuple[str, str]] = {
    "tier2_jev_s1": ("system1_judge", "judge"),
    "tier3_escalate_s2": ("system2_escalate", "escalate"),
    "tier3_multimodal_s2": ("system2_escalate", "multimodal"),
    "tier0_motor": ("desktop", "act"),
    "tier_2_5_embedded_s2": ("system2_escalate", "solve"),
    "tier_2_5_agentic_explore": ("system2_escalate", "explore"),
}


def _emit_cerebellum_trajectory(
    *, trajectory_id: str, workflow_name: str, steps: list[Any], total_latency_ms: float,
    total_tokens: int, timestamp_utc: str, source_tier: str, state_dir: Path,
    repo_root: Path | str | None, inputs: dict[str, Any] | None = None,
    outputs: dict[str, Any] | None = None, provenance: str = "live_execution",
    session_id: str = "", metadata: dict[str, Any] | None = None,
) -> None:
    if not steps:
        return
    # Legacy cerebellum_daemon.LiveTrajectoryRecorder retired in ghost_hands core reset.
    return


def _record_dag_cerebellum_trajectory(
    *, plan: DagPlan, plan_hash: str, wave_count: int, status: str,
    node_receipts: list[NodeExecutionReceipt], total_latency_ms: float, total_tokens: int,
    timestamp_utc: str, state_dir: Path, repo_root: Path | str | None,
) -> None:
    try:
        from fractalpus.smartscripts.trajectory_cerebellum import TrajectoryStep

        steps = []
        for idx, nr in enumerate(node_receipts):
            modality, action = _TIER_TO_TRAJECTORY_STEP.get(
                nr.execution_tier, ("smartscript", "call") if nr.node_kind == "call" else ("cli", "exec")
            )
            outputs_dict = dict(nr.output) if isinstance(nr.output, Mapping) else ({} if nr.output is None else {"result": nr.output})
            steps.append(TrajectoryStep(
                step_index=idx, modality=modality, action=action,
                params={"node_id": nr.node_id, "node_kind": nr.node_kind, "wave_index": nr.wave_index},
                outputs=outputs_dict, latency_ms=float(nr.latency_ms), tokens_used=int(nr.tokens_used),
                succeeded=nr.status in {"ok", "verified_noop"}, metadata={"execution_tier": nr.execution_tier},
            ))
        _emit_cerebellum_trajectory(
            trajectory_id=f"{plan.plan_id}:{plan_hash[:12]}:{uuid.uuid4().hex[:8]}",
            workflow_name=str(plan.plan_id), steps=steps, total_latency_ms=total_latency_ms,
            total_tokens=total_tokens, timestamp_utc=timestamp_utc, source_tier="hybrid_dag",
            state_dir=state_dir, repo_root=repo_root,
            metadata={"plan_hash": plan_hash, "wave_count": int(wave_count), "status": status},
        )
    except Exception:  # noqa: BLE001, S110
        pass


def _record_live_cerebellum_trajectory(
    *, runtime: Any, manifest: Any, effective_inputs: Mapping[str, Any],
    step_outputs: list[dict[str, Any]], aggregate_outputs: Mapping[str, Any],
    receipt: Any, provenance: str | None, cerebellum_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> None:
    try:
        from fractalpus.smartscripts.native_portal_bridge import check_bucket_a_step
        from fractalpus.smartscripts.runtime_cells.store import _resolve_repo_root
        from fractalpus.smartscripts.trajectory_cerebellum import (
            CliAnchor,
            TrajectoryStep,
        )

        resolved_root = _resolve_repo_root(runtime.store.store_dir, repo_root)
        target_raw = cerebellum_dir if cerebellum_dir is not None else getattr(runtime, "cerebellum_dir", None)
        target_dir = Path(target_raw) if target_raw is not None else resolved_root / ".ops" / "cerebellum"
        out_by_idx = {item["step_index"]: dict(item) for item in step_outputs if isinstance(item, Mapping) and isinstance(item.get("step_index"), int)}
        traj_steps = []
        for idx, step in enumerate(manifest.steps or ()):
            res = out_by_idx.get(step.step_index, {})
            if res.get("skipped"):
                continue
            step_kind = str(getattr(step, "step_kind", "") or "").lower()
            raw_mod = str(getattr(step, "modality", "") or "").lower()
            is_cli = raw_mod == "cli" or step_kind in {"shell", "cli", "command", "native_command"}
            modality = "cli" if is_cli else (raw_mod or "cli")
            raw_act = str(getattr(step, "action", "") or step_kind or "shell")
            step_act = (raw_act if raw_act in {"assert_exit", "assert_stdout", "exec"} else "exec") if modality == "cli" else raw_act
            params = dict(getattr(step, "params", None) or {})
            meta: dict[str, Any] = {"step_kind": step_kind, "smartscript_action": raw_act}
            cli_anchor = None
            if is_cli:
                raw_argv = params.get("argv") or params.get("command_argv") or params.get("command")
                if isinstance(raw_argv, (list, tuple)) and raw_argv:
                    argv = [str(a) for a in raw_argv]
                    try:
                        check_bucket_a_step(argv=argv)
                    except Exception as guard_exc:  # noqa: BLE001
                        meta["bucket_a_warning"] = str(guard_exc)
                    cli_anchor = CliAnchor(argv=argv, cwd_pattern=str(params.get("cwd", "") or ""), expected_exit_code=0)
            traj_steps.append(TrajectoryStep(
                step_index=idx, modality=modality, action=step_act, params=params, cli_anchor=cli_anchor,
                outputs=dict(res.get("outputs") or {}) if isinstance(res.get("outputs"), Mapping) else {},
                latency_ms=float(res.get("latency_ms", 0.0) or 0.0), tokens_used=int(res.get("tokens_used", 0) or 0),
                succeeded=bool(res.get("succeeded", True)), metadata=meta,
            ))
        _emit_cerebellum_trajectory(
            trajectory_id=f"ss-{receipt.receipt_id[:12]}", workflow_name=str(manifest.skill_id),
            steps=traj_steps, inputs=dict(effective_inputs), outputs=dict(aggregate_outputs),
            provenance=str(provenance or manifest.provenance or "live_execution"),
            source_tier=str(receipt.execution_mode), session_id=str(receipt.execution_id or ""),
            total_latency_ms=float(receipt.latency_ms), total_tokens=int(receipt.tokens_used),
            timestamp_utc=str(receipt.timestamp_utc), state_dir=target_dir, repo_root=resolved_root,
            metadata={"skill_id": manifest.skill_id, "version": int(manifest.version), "workflow_name": str(manifest.workflow_name), "receipt_id": str(receipt.receipt_id)},
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("Skipping live cerebellum trajectory recording for %s: %s", manifest.skill_id, exc)


def _validate_typed_specs(
    specs: Sequence[InputParamSpec], values: Mapping[str, Any], *, apply_defaults: bool,
    keep_extra: bool, strict_allowed: bool, validate_defaults: bool = True, on_error: Callable[..., Any],
) -> tuple[bool, dict[str, Any], str]:
    validated: dict[str, Any] = {}
    spec_names = {s.name for s in specs}
    for spec in specs:
        from_default = False
        if spec.name in values:
            val = deepcopy(values[spec.name])
        elif apply_defaults:
            if spec.required and spec.default is None:
                return False, {}, on_error(spec.name, "required field is missing")
            if spec.default is None:
                continue
            val, from_default = deepcopy(spec.default), True
        elif spec.required:
            return False, {}, on_error(spec.name, "required field is missing")
        else:
            continue
        if from_default and not validate_defaults:
            validated[spec.name] = val
            continue
        if not _matches_param_type(val, spec.param_type):
            return False, {}, on_error(spec.name, f"expected type '{spec.param_type}', got '{type(val).__name__}'", kind="type", spec=spec, val=val)
        if spec.allowed_values is not None:
            matched = any(_strict_equal(val, a) for a in spec.allowed_values) if strict_allowed else (val in spec.allowed_values)
            if not matched:
                return False, {}, on_error(spec.name, f"value {val!r} not in allowed values {spec.allowed_values!r}", kind="allowed", spec=spec, val=val)
        validated[spec.name] = val
    if keep_extra:
        for k, v in values.items():
            if k not in spec_names:
                validated[k] = deepcopy(v)
    return True, validated, ""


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


def _normalize_sha256(value: str) -> str:
    raw = str(value or "").strip()
    return raw[7:].strip().lower() if raw.lower().startswith("sha256:") else raw.lower()


def _resolve_dotted_path(expr: str, context: Mapping[str, Any]) -> Any:
    current: Any = context
    for seg in (s.strip() for s in expr.split(".") if s.strip()):
        if isinstance(current, Mapping) and seg in current:
            current = current[seg]
        elif isinstance(current, (list, tuple)) and seg.isdigit() and 0 <= int(seg) < len(current):
            current = current[int(seg)]
        else:
            return _MISSING
    return current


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


def detect_call_graph_cycles(edges: Mapping[str, Sequence[str]]) -> list[tuple[str, ...]]:
    nodes = sorted(set(edges.keys()) | {dst for dsts in edges.values() for dst in dsts})
    seen_cycles: set[tuple[str, ...]] = set()
    cycles: list[tuple[str, ...]] = []
    state: dict[str, int] = {n: 0 for n in nodes}
    stack: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for neighbor in sorted(edges.get(node, ())):
            if state.get(neighbor, 0) == 1:
                core = stack[stack.index(neighbor):]
                min_idx = min(range(len(core)), key=lambda i: core[i])
                rotated = core[min_idx:] + core[:min_idx]
                norm = tuple(rotated) + (rotated[0],)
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


def _runner_accepts_child_invoker(runner: Callable[..., Any]) -> bool:
    try:
        params = list(inspect.signature(runner).parameters.values())
    except (TypeError, ValueError):
        return False
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    return sum(1 for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)) >= 2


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


# ---------------------------------------------------------------------------
# Legacy SmartScriptRuntime step runner, executor, & shadow verifier
# ---------------------------------------------------------------------------


def _resolve_recursive_renderer() -> Any:
    frame = inspect.currentframe()
    caller = None
    try:
        caller = frame.f_back.f_back if frame is not None and frame.f_back is not None else None
        if caller is not None and caller.f_code.co_name == "render_step_params" and caller.f_globals.get("__name__") == "fractalpus.smartscripts.runtime":
            bound = getattr(caller.f_locals.get("self"), "render_step_params", None)
            if callable(bound):
                return bound
    finally:
        del caller, frame
    return render_step_params


def render_step_params(params: Any, inputs: dict[str, Any], step_outputs: list[dict[str, Any]], *, defer_unresolved_steps: bool = False) -> Any:
    from fractalpus.smartscripts.runtime_cells.store import (
        _FULL_PLACEHOLDER_RE,
        _PLACEHOLDER_RE,
        _resolve_placeholder,
    )

    if isinstance(params, str):
        full_match = _FULL_PLACEHOLDER_RE.match(params)
        if full_match:
            expr = full_match.group(1)
            try:
                return _resolve_placeholder(expr, inputs, step_outputs)
            except (KeyError, IndexError):
                if defer_unresolved_steps and expr.strip().startswith("steps."):
                    return params
                raise

        def _replace(match: re.Match[str]) -> str:
            expr = match.group(1)
            try:
                return str(_resolve_placeholder(expr, inputs, step_outputs))
            except (KeyError, IndexError):
                if defer_unresolved_steps and expr.strip().startswith("steps."):
                    return match.group(0)
                raise

        return _PLACEHOLDER_RE.sub(_replace, params)
    if isinstance(params, (list, tuple, dict)):
        renderer = _resolve_recursive_renderer()
        if isinstance(params, dict):
            return {k: renderer(v, inputs, step_outputs, defer_unresolved_steps=defer_unresolved_steps) for k, v in params.items()}
        rendered = [renderer(item, inputs, step_outputs, defer_unresolved_steps=defer_unresolved_steps) for item in params]
        return tuple(rendered) if isinstance(params, tuple) else rendered
    return deepcopy(params)


def execute_step(runtime: Any, step: Any, resolved_params: dict[str, Any], context: dict[str, Any], *, health_target: tuple[Path, int | None] | None = None) -> dict[str, Any]:
    from fractalpus.smartscripts.compiler import validate_step_safety
    from fractalpus.smartscripts.runtime_cells.failure_classifier import (
        _RUNNABLE_HEALTH_STATES,
        _dispatch_state,
        _is_trivial_noop_step,
    )

    ok, reason = validate_step_safety(step)
    if ok and step.step_kind == "shell":
        argv = resolved_params.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            ok, reason = False, "shell step requires non-empty list of string argv"
        else:
            jit_root = context.get("jit_root")
            if jit_root is not None:
                from fractalpus.smartscripts.native_portal_bridge import (
                    check_bucket_a_step,
                )

                try:
                    check_bucket_a_step(argv=argv)
                except ValueError as exc:
                    ok, reason = False, str(exc)
            if ok and any("<USER_HOME>" in tok for tok in argv):
                ok, reason = False, "user_home_placeholder_unsupported"
            if ok and jit_root is not None:
                resolved_params = {**resolved_params, "cwd": str(jit_root)}
    if not ok:
        return {"step_index": step.step_index, "step_kind": step.step_kind, "action": step.action, "exit_code": 1, "stdout": "", "stderr": reason, "outputs": {}, "latency_ms": 0.0, "tokens_used": 0, "succeeded": False, "attempts": 0, "error_message": f"unsafe step: {reason}"}

    max_retries = max(0, int(step.retry_max))
    raw_backoff = float(step.retry_backoff_s)
    backoff_s = max(0.0, raw_backoff) if math.isfinite(raw_backoff) else 0.0
    t_start, last_result, attempts = time.perf_counter(), {}, 0
    for attempt_idx in range(max_retries + 1):
        if health_target is not None:
            state, _ = _dispatch_state(*health_target)
            if state not in _RUNNABLE_HEALTH_STATES:
                return {"step_index": step.step_index, "succeeded": False, "attempts": attempts, "health_veto": f"health_{state}", "exit_code": 1}
        attempts = attempt_idx + 1
        last_result = runtime._execute_step_once(step, resolved_params, context)
        if last_result.get("succeeded"):
            break
        if attempt_idx < max_retries and backoff_s > 0.0:
            time.sleep(backoff_s)
    last_result["latency_ms"], last_result["attempts"] = (time.perf_counter() - t_start) * 1000.0, attempts
    if last_result.get("succeeded") and not last_result.get("skipped") and not _is_trivial_noop_step(step, resolved_params):
        last_result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
    return last_result


def execute_step_once(runtime: Any, step: Any, resolved_params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
    kind = step.step_kind
    stdout = stderr = error_message = ""
    exit_code = tokens_used = 0
    succeeded = False
    outputs: dict[str, Any] = {}

    if kind == "shell":
        env = {str(k): str(v) for k, v in resolved_params["env"].items()} if isinstance(resolved_params.get("env"), dict) else None
        try:
            proc = subprocess.run(resolved_params["argv"], check=False, shell=False, capture_output=True, text=True, timeout=step.timeout_s, cwd=resolved_params.get("cwd"), env=env, **windows_silent_subprocess_kwargs())
            context["shell_started"] = True
            stdout, stderr, exit_code = proc.stdout or "", proc.stderr or "", int(proc.returncode)
            outputs, succeeded = {"stdout": stdout, "stderr": stderr, "exit_code": exit_code}, exit_code == int(step.expected_exit_code)
            if not succeeded:
                error_message = f"exit_code {exit_code} != expected {step.expected_exit_code}"
        except subprocess.TimeoutExpired as exc:
            context["shell_started"] = True
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            exit_code, outputs, error_message = 124, {"stdout": stdout, "stderr": stderr, "exit_code": 124}, f"TimeoutExpired after {step.timeout_s}s"
        except OSError as exc:
            exit_code, stderr, error_message, outputs = 1, str(exc), f"OSError: {exc}", {"stdout": "", "stderr": str(exc), "exit_code": 1}
    elif kind == "python_callable":
        cname = step.action or str(resolved_params.get("callable_name", ""))
        fn = runtime.callable_registry.get(cname)
        if fn is None:
            exit_code, error_message = 1, f"callable {cname!r} not found in registry"
            stderr = error_message
        else:
            try:
                ret = fn(*resolved_params.get("args", ()), **resolved_params.get("kwargs", {})) if ("args" in resolved_params or "kwargs" in resolved_params) else fn(**{k: v for k, v in resolved_params.items() if k != "callable_name"})
                if isinstance(ret, dict):
                    outputs = deepcopy(ret)
                    if "exit_code" in ret:
                        exit_code = int(ret["exit_code"])
                        succeeded = exit_code == int(step.expected_exit_code)
                        if not succeeded:
                            error_message = f"exit_code {exit_code} != expected {step.expected_exit_code}"
                    else:
                        succeeded = True
                else:
                    outputs, succeeded = {"result": deepcopy(ret)}, True
            except Exception as exc:  # noqa: BLE001
                exit_code, stderr = 1, f"{type(exc).__name__}: {exc}"
                error_message = stderr
    elif kind == "gh_action":
        if runtime.gh_adapter is None:
            exit_code, error_message, stderr = 1, "no gh_adapter configured", "no gh_adapter configured"
        else:
            try:
                ret = runtime.gh_adapter(step, resolved_params)
                if isinstance(ret, dict):
                    outputs, exit_code = deepcopy(ret.get("outputs", ret)), int(ret.get("exit_code", 0))
                    stdout, stderr, tokens_used = str(ret.get("stdout", "")), str(ret.get("stderr", "")), int(ret.get("tokens_used", 0))
                    succeeded = bool(ret["succeeded"]) if "succeeded" in ret else (exit_code == int(step.expected_exit_code))
                    if not succeeded:
                        error_message = str(ret.get("error_message") or f"gh_action failed with exit_code {exit_code}")
                else:
                    outputs, succeeded = {"result": deepcopy(ret)}, True
            except Exception as exc:  # noqa: BLE001
                exit_code, stderr = 1, f"{type(exc).__name__}: {exc}"
                error_message = stderr
    elif kind == "assertion":
        if (raw_cond := resolved_params.get("condition")) is not None:
            cond = raw_cond if isinstance(raw_cond, SkillCondition) else SkillCondition.from_dict(raw_cond)
            ok_c, cond_reason = _evaluate_skill_condition(cond, context)
            succeeded, exit_code, outputs = ok_c, (0 if ok_c else 1), {"passed": ok_c, "reason": cond_reason}
            if not ok_c:
                error_message = stderr = cond_reason
        else:
            passed = bool(resolved_params.get("passed", False))
            succeeded, exit_code, outputs = passed, (0 if passed else 1), {"passed": passed}
            if not passed:
                error_message = stderr = str(resolved_params.get("message") or "assertion failed")
    else:
        exit_code, error_message = 1, f"unsupported step_kind {kind!r}"
        stderr = error_message

    return {"step_index": step.step_index, "step_kind": kind, "action": step.action, "exit_code": exit_code, "stdout": stdout, "stderr": stderr, "outputs": outputs, "latency_ms": 0.0, "tokens_used": tokens_used, "succeeded": succeeded, "attempts": 1, "error_message": error_message}


def validate_inputs(manifest: Any, inputs: dict[str, Any]) -> tuple[bool, dict[str, Any], str]:
    def _fmt_err(name: str, _detail: str, *, kind: str = "missing", spec: Any = None, val: Any = None) -> str:
        if kind == "type" and spec is not None:
            return f"input {name!r} expected type {spec.param_type!r}, got {type(val).__name__}"
        if kind == "allowed" and spec is not None:
            return f"input {name!r}={val!r} not in allowed_values {spec.allowed_values!r}"
        return f"missing required input {name!r}"

    ok, effective, err = _validate_typed_specs(manifest.input_schema, inputs, apply_defaults=True, keep_extra=True, strict_allowed=True, validate_defaults=False, on_error=_fmt_err)
    if not ok:
        return False, {}, err
    for key, pattern in manifest.input_patterns.items():
        if key not in effective:
            continue
        try:
            if re.fullmatch(pattern, str(effective[key])) is None:
                return False, {}, f"input {key!r}={effective[key]!r} did not match pattern {pattern!r}"
        except re.error as exc:
            return False, {}, f"invalid input_patterns regex for {key!r}: {exc}"
    return True, effective, ""


def run_canary_recovery(runtime: Any, *, repo_root: Path | str | None = None, heal: bool = True, skill_ids: Sequence[str] | None = None) -> dict[str, Any]:
    from fractalpus.smartscripts.canary import run_smartscript_canary
    from fractalpus.smartscripts.runtime_cells.store import _resolve_repo_root

    return run_smartscript_canary(_resolve_repo_root(runtime.store.store_dir, repo_root), store_dir=runtime.store.store_dir, heal=heal, skill_ids=skill_ids)


def get_stats(receipt_log_path: Path) -> dict[str, Any]:
    zeros: dict[str, Any] = {"total_runs": 0, "successful_runs": 0, "system1_hits": 0, "system1_hit_rate": 0.0, "heals_performed": 0, "fallbacks": 0, "avg_latency_ms": 0.0, "tokens_used": 0, "baseline_tokens_saved": 0}
    if not receipt_log_path.is_file():
        return zeros
    total_runs = successful_runs = system1_hits = heals_performed = fallbacks = tokens_used = baseline_tokens_saved = 0
    corrupt_lines = 0
    total_latency_ms = 0.0
    with receipt_log_path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not (s := line.strip().strip("\x00")):
                continue
            try:
                data = json.loads(s)
            except (json.JSONDecodeError, ValueError):
                corrupt_lines += 1
                continue
            if not isinstance(data, dict):
                corrupt_lines += 1
                continue
            if data.get("execution_mode") == "dry_run" or data.get("hit_or_miss") == "dry_run":
                continue
            total_runs += 1
            successful_runs += int(bool(data.get("success")))
            system1_hits += int(data.get("hit_or_miss") == "hit")
            heals_performed += int(bool(data.get("healed")))
            fallbacks += int(bool(data.get("fallback_to_system2")))
            total_latency_ms += float(data.get("latency_ms", 0.0))
            tokens_used += int(data.get("tokens_used", 0))
            baseline_tokens_saved += int(data.get("baseline_tokens_saved", 0))
    if not total_runs:
        result = dict(zeros)
    else:
        result = {"total_runs": total_runs, "successful_runs": successful_runs, "system1_hits": system1_hits, "system1_hit_rate": system1_hits / total_runs, "heals_performed": heals_performed, "fallbacks": fallbacks, "avg_latency_ms": total_latency_ms / total_runs, "tokens_used": tokens_used, "baseline_tokens_saved": baseline_tokens_saved}
    if corrupt_lines:
        result["corrupt_lines"] = corrupt_lines
        result["warning"] = f"skipped {corrupt_lines} corrupt line(s) in {receipt_log_path.name}"
    return result


def run_skill(
    runtime: Any, skill_id: str, inputs: dict[str, Any], *, version: int | None = None,
    auto_heal: bool = False, dry_run: bool = False, execution_id: str | None = None,
    provenance: str | None = None, ledger_path: Path | str | None = None,
    require_live_provenance: bool = True, repo_root: Path | str | None = None,
    cerebellum_dir: Path | str | None = None,
) -> Any:
    from fractalpus.smartscripts.healer import _health_lock, _read_state_file
    from fractalpus.smartscripts.recorder import (
        PROVENANCE_SYNTHETIC,
        emit_capability_ledger_event,
    )
    from fractalpus.smartscripts.runtime_cells.failure_classifier import (
        _RUNNABLE_HEALTH_STATES,
        FAILURE_CLASS_POST_COMMIT_NONFATAL,
        FAILURE_CLASS_STRUCTURAL_DRIFT,
        _dispatch_state,
        _has_live_work,
        _has_non_skipped_live_step,
        _is_trivial_noop_step,
        classify_execution_failure,
        is_half_open_probe_due,
    )
    from fractalpus.smartscripts.runtime_cells.receipts import (
        SmartScriptExecutionReceipt,
    )
    from fractalpus.smartscripts.runtime_cells.store import (
        _atomic_write_json,
        _resolve_repo_root,
    )

    t_start, exec_id = time.perf_counter(), execution_id or uuid.uuid4().hex
    target_ledger = Path(ledger_path) if ledger_path is not None else runtime.ledger_path

    def record_invocation() -> str:
        kw: dict[str, Any] = {"capability_id": skill_id, "state": "invoked", "kind": "smartscript", "detail": {"version": version}, "execution_id": exec_id}
        if provenance is not None:
            kw["provenance"] = provenance
        return emit_capability_ledger_event(target_ledger, **kw)["event_id"]

    def record_execution() -> str:
        return emit_capability_ledger_event(target_ledger, capability_id=manifest.skill_id, state="executed", kind="smartscript", detail={"version": manifest.version}, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance)["event_id"]

    plan_dry_run = bool(dry_run)
    is_dry_run = plan_dry_run or (isinstance(inputs, dict) and inputs.get("dry_run") is True)
    is_jit = skill_id.lower().startswith("jit-")
    try:
        manifest, manifest_path, script_path = runtime.store.load_manifest(skill_id, version)
        if manifest.skill_id != skill_id:
            raise ValueError("manifest skill_id does not match requested skill")
    except (FileNotFoundError, ValueError) as exc:
        return runtime._make_failure_receipt(
            skill_id=skill_id, version=int(version) if version is not None else 0, workflow_name=skill_id,
            fallback_reason="load_failed", t_start=t_start, dry_run=is_dry_run,
            error_details={"message": f"{type(exc).__name__}: {exc}"}, execution_id=exec_id,
            parent_event_id=None if is_dry_run or is_jit else record_invocation(), provenance=provenance, ledger_path=target_ledger,
        )

    if (
        not is_dry_run
        and not (isinstance(inputs, dict) and "dry_run" in inputs)
        and any(getattr(s, "name", None) == "dry_run" and getattr(s, "default", None) is True for s in (manifest.input_schema or ()))
    ):
        is_dry_run = True

    invoked_event_id = None if is_dry_run or is_jit else record_invocation()
    preflight_failure = partial(runtime._make_failure_receipt, dry_run=is_dry_run, t_start=t_start, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=provenance, ledger_path=target_ledger)
    sdir = runtime.store.skill_dir(skill_id)
    health_target = (sdir, manifest.version if version is None else None)
    state, health = _dispatch_state(*health_target)
    if state not in _RUNNABLE_HEALTH_STATES:
        return preflight_failure(skill_id=skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason=f"health_{state}", error_details={"health_state": state, "consecutive_failures": health.get("consecutive_failures", 0), "last_failure_reason": health.get("last_failure_reason", "")})
    if not is_dry_run and state == "degraded" and is_half_open_probe_due(health):
        try:
            with _health_lock(sdir):
                cur_health = _read_state_file(sdir / "health.json")
                cur_health.update({"half_open_probe": True, "last_probe_utc": _utc_now_iso()})
                _atomic_write_json(sdir / "health.json", cur_health)
        except OSError:
            pass

    effective_provenance = provenance or manifest.provenance
    if (require_live_provenance or is_jit) and (manifest.provenance == PROVENANCE_SYNTHETIC or provenance == PROVENANCE_SYNTHETIC):
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="synthetic_provenance_rejected", error_details={"policy": "NC-RSI-2", "manifest_provenance": manifest.provenance, "run_provenance": provenance}, provenance=effective_provenance)

    step_effects, commit_point_index = [classify_step_effect(s) for s in manifest.steps], compute_commit_point_index(manifest.steps)
    if not manifest.enabled:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="skill_disabled")
    if manifest.rollback_disabled:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="rollback_disabled", error_details={"rollback_reason": manifest.rollback_reason})
    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="integrity_failed", error_details={"reason": integrity_reason})
    valid_inputs, effective_inputs, input_err = runtime._validate_inputs(manifest, inputs)
    if not valid_inputs:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="input_validation_failed", error_details={"reason": input_err})
    pre_ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}}
    for cond in manifest.preconditions:
        cond_ok, cond_reason = _evaluate_skill_condition(cond, pre_ctx)
        if not cond_ok:
            return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="precondition_failed", error_details={"reason": cond_reason, "field_path": cond.field_path})

    def _supports_preview(m: Any) -> bool:
        return bool(m.steps) and any(getattr(s, "name", None) == "dry_run" for s in (m.input_schema or ())) and all(
            any(tok in json.dumps(st.params, default=str) for tok in ("{{dry_run}}", "{{inputs.dry_run}}", "{dry_run}", "{inputs.dry_run}")) for st in m.steps
        )

    if plan_dry_run or (is_dry_run and not _supports_preview(manifest)):
        planned_steps: list[dict[str, Any]] = []
        for step in manifest.steps:
            if step.when is not None and not _evaluate_skill_condition(step.when, {"inputs": effective_inputs, "outputs": {}, "steps": []})[0]:
                planned_steps.append({"step_index": step.step_index, "skipped": True, "kind": step.step_kind})
                continue
            try:
                rp = runtime.render_step_params(step.params, effective_inputs, [], defer_unresolved_steps=True)
            except (KeyError, IndexError) as exc:
                return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="template_render_failed", failed_step_index=step.step_index, error_details={"message": f"{type(exc).__name__}: {exc}"})
            planned_steps.append({"step_index": step.step_index, "skipped": False, "kind": step.step_kind, "params": rp})
        dry_receipt = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex, timestamp_utc=_utc_now_iso(), skill_id=manifest.skill_id, version=manifest.version,
            workflow_name=manifest.workflow_name, execution_mode="dry_run", hit_or_miss="dry_run", success=True,
            healed=False, healed_to_version=None, fallback_to_system2=False, fallback_reason=None, failed_step_index=None,
            error_details=None, step_outputs=[], outputs={"dry_run": True, "planned_steps": planned_steps},
            latency_ms=(time.perf_counter() - t_start) * 1000.0, tokens_used=0, baseline_tokens_saved=0, tokens_saved_est=0,
        )
        return runtime._record_receipt(dry_receipt, execution_id=exec_id, provenance=effective_provenance, ledger_path=target_ledger)

    if not manifest.steps:
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="empty_steps_rejected", error_details={"policy": "AG-RSI-1", "reason": "manifest has zero steps"}, provenance=effective_provenance)

    jit_root = _resolve_repo_root(runtime.store.store_dir, repo_root).resolve() if is_jit else None
    step_outputs: list[dict[str, Any]] = []
    aggregate_outputs: dict[str, Any] = {}
    total_tokens = 0

    def _finish_healed(heal_result: Any, combined_outputs: list[dict[str, Any]], parent_ev: str | None) -> Any:
        healed_ver, healed_mpath = getattr(heal_result, "new_version", None), getattr(heal_result, "new_manifest_path", None)
        if _has_live_work(combined_outputs):
            runtime._update_health_on_success(manifest.skill_id, int(healed_ver) if healed_ver is not None else manifest.version, manifest=None if healed_ver is not None else manifest, manifest_path=Path(healed_mpath) if healed_mpath else manifest_path)
        rec = SmartScriptExecutionReceipt(
            receipt_id=uuid.uuid4().hex, timestamp_utc=_utc_now_iso(), skill_id=manifest.skill_id, version=manifest.version,
            workflow_name=manifest.workflow_name, execution_mode="system1_healed", hit_or_miss="healed", success=True,
            healed=True, healed_to_version=healed_ver, fallback_to_system2=False, fallback_reason=None, failed_step_index=None,
            error_details=None, step_outputs=combined_outputs, outputs=deepcopy(getattr(heal_result, "outputs", aggregate_outputs)),
            latency_ms=(time.perf_counter() - t_start) * 1000.0, tokens_used=total_tokens,
            execution_id=exec_id, parent_event_id=parent_ev, provenance=effective_provenance, ledger_path=str(target_ledger),
        )
        recorded = runtime._record_receipt(rec, execution_id=exec_id, parent_event_id=parent_ev, provenance=effective_provenance, ledger_path=target_ledger)
        if not is_dry_run:
            _record_live_cerebellum_trajectory(runtime=runtime, manifest=manifest, effective_inputs=effective_inputs, step_outputs=combined_outputs, aggregate_outputs=getattr(heal_result, "outputs", aggregate_outputs), receipt=recorded, provenance=effective_provenance, cerebellum_dir=cerebellum_dir, repo_root=repo_root)
        return recorded

    for step_pos, step in enumerate(manifest.steps):
        context: dict[str, Any] = {"inputs": effective_inputs, "outputs": aggregate_outputs, "steps": step_outputs}
        if is_jit:
            context["jit_root"] = jit_root
        if step.when is not None and not _evaluate_skill_condition(step.when, context)[0]:
            step_outputs.append({"step_index": step.step_index, "skipped": True, "outputs": {}, "exit_code": 0, "succeeded": True})
            continue
        try:
            resolved_params = runtime.render_step_params(step.params, effective_inputs, step_outputs)
        except (KeyError, IndexError) as exc:
            return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="template_render_failed", failed_step_index=step.step_index, error_details={"message": f"{type(exc).__name__}: {exc}"}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, provenance=effective_provenance)
        rendered_step = deepcopy(step)
        rendered_step.params = resolved_params
        result = runtime.execute_step(rendered_step, resolved_params, context, health_target=health_target)
        if is_jit and not is_dry_run and invoked_event_id is None and context.get("shell_started"):
            invoked_event_id = record_invocation()
        step_outputs.append(result)
        if result.get("health_veto"):
            return preflight_failure(skill_id=skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason=result["health_veto"], failed_step_index=step.step_index, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens)
        total_tokens += int(result.get("tokens_used", 0))
        if isinstance(result.get("outputs"), dict):
            aggregate_outputs.update(result["outputs"])

        if not result.get("succeeded") and not step.optional:
            if is_dry_run:
                return runtime._make_failure_receipt(
                    skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name,
                    fallback_reason="step_failed", t_start=t_start, dry_run=True, failed_step_index=step.step_index,
                    error_details={"exit_code": result.get("exit_code"), "error_message": result.get("error_message", ""), "stderr": result.get("stderr", ""), "step_effect": step_effects[step.step_index] if step.step_index < len(step_effects) else None},
                    step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens,
                    execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger,
                )
            failure_class = classify_execution_failure(
                exit_code=int(result["exit_code"]) if result.get("exit_code") is not None else None,
                error_message=str(result.get("error_message", "")), stderr=str(result.get("stderr", "")), stdout=str(result.get("stdout", "")),
                outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None,
                step_kind=step.step_kind, skill_id=manifest.skill_id, failed_step_index=step.step_index, commit_point_index=commit_point_index,
            )
            if failure_class == FAILURE_CLASS_POST_COMMIT_NONFATAL:
                warning_msg = str((result.get("outputs") or {}).get("partial_cleanup_warning") or (result.get("outputs") or {}).get("error") or result.get("stderr") or result.get("error_message") or "post_commit_nonfatal_cleanup_warning")
                logger.warning("SmartScript %s step %s encountered POST_COMMIT_NONFATAL warning: %s", manifest.skill_id, step.step_index, warning_msg)
                result.update({"exit_code": 0, "succeeded": True, "error_message": ""})
                result.setdefault("outputs", {}).update({"exit_code": 0, "partial_cleanup_warning": warning_msg, "post_commit_nonfatal": True})
                if not _is_trivial_noop_step(step, resolved_params):
                    result["baseline_tokens"] = max(0, int(step.avg_tokens_used))
                aggregate_outputs.update(result["outputs"])
                continue

            can_auto_heal = bool(auto_heal) and version is None and not is_dry_run
            active_healer = runtime.healer
            should_heal = can_auto_heal and (not is_jit or context.get("shell_started"))
            if active_healer is None and failure_class == FAILURE_CLASS_STRUCTURAL_DRIFT and should_heal:
                from fractalpus.smartscripts.healer import SelfHealingEngine

                active_healer = SelfHealingEngine()
            if should_heal and active_healer is not None:
                from fractalpus.smartscripts.healer import StepFailureContext

                heal_result = active_healer.heal_and_resume(
                    runtime, manifest,
                    StepFailureContext(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=step.step_index, failed_step=step, resolved_params=resolved_params, inputs=effective_inputs, prior_step_outputs=list(step_outputs[:-1]), exit_code=int(result.get("exit_code", 1)), stdout=str(result.get("stdout", "")), stderr=str(result.get("stderr", "")), error_message=str(result.get("error_message", "")), postcondition_violations=[], jit_root=jit_root),
                    effective_inputs,
                )
                total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
                if getattr(heal_result, "healed", False):
                    return _finish_healed(heal_result, list(getattr(heal_result, "step_outputs", []) or step_outputs), record_execution())
                if auto_heal and runtime.healer is not None:
                    heal_reason = str(getattr(heal_result, "error_message", "") or getattr(heal_result, "repair_reason", "") or "heal_failed")
                    runtime._update_health_on_failure(manifest.skill_id, manifest.version, heal_reason, manifest=manifest, manifest_path=manifest_path, failure_class=failure_class, exit_code=int(result["exit_code"]) if result.get("exit_code") is not None else None, stderr=str(result.get("stderr", "")), stdout=str(result.get("stdout", "")), outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None, step_kind=step.step_kind, step_timeout_s=step.timeout_s)
                    return runtime._make_failure_receipt(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason=heal_reason, t_start=t_start, failed_step_index=step.step_index, error_details={"error_message": result.get("error_message", ""), "heal_reason": heal_reason, "failure_class": failure_class}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger)

            ht, cf, _ = runtime._update_health_on_failure(manifest.skill_id, manifest.version, str(result.get("error_message", "step_failed")), manifest=manifest, manifest_path=manifest_path, failure_class=failure_class, exit_code=int(result["exit_code"]) if result.get("exit_code") is not None else None, stderr=str(result.get("stderr", "")), stdout=str(result.get("stdout", "")), outputs=result.get("outputs") if isinstance(result.get("outputs"), Mapping) else None, step_kind=step.step_kind, step_timeout_s=step.timeout_s)
            return runtime._make_failure_receipt(
                skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="step_failed", t_start=t_start, failed_step_index=step.step_index,
                error_details={"exit_code": result.get("exit_code"), "error_message": result.get("error_message", ""), "stderr": result.get("stderr", ""), "failure_class": failure_class, "step_effect": step_effects[step.step_index] if step.step_index < len(step_effects) else None},
                step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger,
                deopt_payload=runtime._emit_deopt_bailout(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=step.step_index, commit_point_index=commit_point_index, failed_assertion=str(result.get("error_message", "step_failed")), stdout_excerpt=str(result.get("stdout", "")), stderr_excerpt=str(result.get("stderr", "")), health_transition=ht, consecutive_failures=cf, manifest=manifest, repo_root=repo_root, executed_steps=manifest.steps[: step_pos + 1]),
            )

    if not _has_non_skipped_live_step(step_outputs):
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="no_live_steps_executed", step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, provenance=effective_provenance)
    if not _has_live_work(step_outputs):
        return preflight_failure(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="trivial_noop_step_rejected", error_details={"policy": "AG-RSI-1"}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, provenance=effective_provenance)
    if is_jit and not is_dry_run and invoked_event_id is None:
        return runtime._make_failure_receipt(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="no_steps_executed", t_start=t_start, step_outputs=step_outputs, execution_id=exec_id, ledger_path=target_ledger)

    executed_event_id = None if is_dry_run else record_execution()
    post_ctx = {"inputs": effective_inputs, "outputs": aggregate_outputs, "steps": step_outputs}
    violations = [r for cond in manifest.postconditions for ok_c, r in (_evaluate_skill_condition(cond, post_ctx),) if not ok_c]
    if violations:
        if is_dry_run:
            return runtime._make_failure_receipt(skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="postcondition_failed", t_start=t_start, dry_run=True, error_details={"violations": violations}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=executed_event_id or invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger)
        if auto_heal and version is None and runtime.healer is not None and manifest.steps:
            from fractalpus.smartscripts.healer import StepFailureContext

            last = manifest.steps[-1]
            heal_result = runtime.healer.heal_and_resume(runtime, manifest, StepFailureContext(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=last.step_index, failed_step=last, resolved_params=last.params, inputs=effective_inputs, prior_step_outputs=list(step_outputs[:-1]), exit_code=0, stdout="", stderr="; ".join(violations), error_message="postcondition_failed", postcondition_violations=violations, jit_root=jit_root), effective_inputs)
            total_tokens += int(getattr(heal_result, "tokens_used", 0) or 0)
            if getattr(heal_result, "healed", False):
                return _finish_healed(heal_result, list(getattr(heal_result, "step_outputs", step_outputs)), executed_event_id)
        pmsg = f"postcondition_failed: {'; '.join(violations)}"
        commit_step_succeeded = (
            commit_point_index is not None
            and any(
                isinstance(s, Mapping)
                and s.get("step_index") == commit_point_index
                and s.get("succeeded") is True
                for s in step_outputs
            )
        )
        if commit_step_succeeded:
            logger.warning(
                "SmartScript %s postcondition failed after commit step %s succeeded; reconciling idempotently: %s",
                manifest.skill_id,
                commit_point_index,
                pmsg,
            )
            aggregate_outputs["post_commit_reconciled"] = True
            aggregate_outputs["post_commit_nonfatal_violations"] = list(violations)
        else:
            ht, cf, _ = runtime._update_health_on_failure(manifest.skill_id, manifest.version, pmsg, manifest=manifest, manifest_path=manifest_path)
            return runtime._make_failure_receipt(
                skill_id=manifest.skill_id, version=manifest.version, workflow_name=manifest.workflow_name, fallback_reason="postcondition_failed", t_start=t_start, error_details={"violations": violations}, step_outputs=step_outputs, outputs=aggregate_outputs, tokens_used=total_tokens, execution_id=exec_id, parent_event_id=executed_event_id or invoked_event_id, provenance=effective_provenance, ledger_path=target_ledger,
                deopt_payload=runtime._emit_deopt_bailout(skill_id=manifest.skill_id, version=manifest.version, failed_step_index=manifest.steps[-1].step_index if manifest.steps else 0, commit_point_index=commit_point_index, failed_assertion=pmsg, stdout_excerpt="", stderr_excerpt="; ".join(violations), health_transition=ht, consecutive_failures=cf, manifest=manifest, repo_root=repo_root, executed_steps=manifest.steps),
            )

    if not is_dry_run:
        runtime._update_health_on_success(manifest.skill_id, manifest.version, manifest=manifest, manifest_path=manifest_path)
    receipt = SmartScriptExecutionReceipt(
        receipt_id=uuid.uuid4().hex, timestamp_utc=_utc_now_iso(), skill_id=manifest.skill_id, version=manifest.version,
        workflow_name=manifest.workflow_name, execution_mode="dry_run" if is_dry_run else "system1",
        hit_or_miss="dry_run" if is_dry_run else "hit", success=True, healed=False, healed_to_version=None,
        fallback_to_system2=False, fallback_reason=None, failed_step_index=None, error_details=None,
        step_outputs=step_outputs, outputs=aggregate_outputs, latency_ms=(time.perf_counter() - t_start) * 1000.0,
        tokens_used=total_tokens, provenance=effective_provenance,
    )
    recorded = runtime._record_receipt(receipt, execution_id=exec_id, parent_event_id=executed_event_id, provenance=effective_provenance, ledger_path=target_ledger)
    if not is_dry_run:
        _emit_smartscript_live_receipt(
            script_id=manifest.skill_id,
            status="ok",
            cost_usd=0.0,
            tokens_used=total_tokens,
            native_blood=bool(getattr(recorded, "native_blood", False)),
            elapsed_ms=float(getattr(recorded, "latency_ms", 0.0)),
            timestamp_utc=getattr(recorded, "timestamp_utc", None),
            store_dir=runtime.store.store_dir,
            repo_root=repo_root,
        )
        _record_live_cerebellum_trajectory(runtime=runtime, manifest=manifest, effective_inputs=effective_inputs, step_outputs=step_outputs, aggregate_outputs=aggregate_outputs, receipt=recorded, provenance=effective_provenance, cerebellum_dir=cerebellum_dir, repo_root=repo_root)
    return recorded


def update_capability_index(store_dir: Path | str, *, fractalpus_version: str = "3.1.0") -> dict[str, Any]:
    from fractalpus.smartscripts.compiler import refresh_capability_index

    return json.loads(refresh_capability_index(store_dir, fractalpus_version=fractalpus_version).read_text(encoding="utf-8"))


def shadow_verify_skill(
    skill_id: str, *, store_dir: Path | str = ".ops/smartscripts", version: int | None = None,
    fixtures: list[dict[str, Any]] | None = None, auto_activate: bool = False,
    allow_synthetic: bool = False, check_shadowing: bool = True,
) -> dict[str, Any]:
    from fractalpus.smartscripts.recorder import PROVENANCE_SYNTHETIC
    from fractalpus.smartscripts.runtime_cells.failure_classifier import (
        _is_trivial_noop_step,
    )
    from fractalpus.smartscripts.runtime_cells.store import (
        SmartScriptStore,
        _atomic_write_json,
        _discover_versions,
    )

    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    try:
        manifest, _, script_path = store.load_manifest(skill_id, version)
    except (FileNotFoundError, ValueError) as exc:
        return {"skill_id": skill_id, "verified": False, "reason": f"load_failed: {exc}"}
    ok, integrity_reason = manifest.verify_integrity(script_path)
    if not ok:
        return {"skill_id": skill_id, "verified": False, "reason": f"integrity_failed: {integrity_reason}"}
    if not allow_synthetic and manifest.provenance == PROVENANCE_SYNTHETIC:
        return {"skill_id": skill_id, "verified": False, "reason": "synthetic_provenance_rejected", "policy": "NC-RSI-2"}
    if len(manifest.steps) < 2:
        return {"skill_id": skill_id, "verified": False, "reason": "insufficient_steps", "policy": "AG-RSI-1", "step_count": len(manifest.steps)}
    if any(_is_trivial_noop_step(s, s.params if isinstance(s.params, dict) else {}) for s in manifest.steps):
        return {"skill_id": skill_id, "verified": False, "reason": "trivial_noop_step_rejected", "policy": "AG-RSI-1"}
    if not manifest.preconditions or not manifest.postconditions:
        return {"skill_id": skill_id, "verified": False, "reason": "missing_pre_or_postconditions", "policy": "AG-RSI-1"}
    if check_shadowing:
        try:
            from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS

            if skill_id in FLEET_SKILL_IDS:
                return {"skill_id": skill_id, "verified": False, "reason": "shadows_builtin_fleet_skill"}
        except ImportError:
            pass
    fixture_results: list[dict[str, Any]] = []
    if fixtures:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime

        rt = SmartScriptRuntime(root)
        for idx, fx in enumerate(fixtures):
            fx_in = fx.get("inputs", {}) if isinstance(fx, dict) else {}
            fx_exp = fx.get("expected_outputs") if isinstance(fx, dict) else None
            rec = rt.run(skill_id, fx_in, version=manifest.version, auto_heal=False, dry_run=False, provenance=manifest.provenance)
            matched = bool(rec.success) and not bool(rec.healed) and rec.version == manifest.version and (fx_exp is None or all(k in rec.outputs and rec.outputs[k] == v for k, v in fx_exp.items()))
            fixture_results.append({"index": idx, "passed": matched, "receipt_id": rec.receipt_id})
            if not matched:
                return {"skill_id": skill_id, "version": manifest.version, "verified": False, "reason": f"fixture_{idx}_failed", "fixtures": fixture_results}
    if auto_activate:
        sdir = store.skill_dir(skill_id)
        active_path = sdir / "active.json"
        try:
            existing = json.loads(active_path.read_text(encoding="utf-8")) if active_path.is_file() else {}
        except (OSError, json.JSONDecodeError):
            existing = {}
        prev_v = existing.get("active_version")
        _atomic_write_json(active_path, {
            **existing, "skill_id": skill_id, "active_version": manifest.version,
            "previous_version": prev_v if prev_v != manifest.version else existing.get("previous_version"),
            "versions": sorted(set(_discover_versions(sdir)) | set(existing.get("versions", [])) | {manifest.version}),
            "health_state": "healthy", "consecutive_failures": 0,
        })
        update_capability_index(root)
    return {"skill_id": skill_id, "version": manifest.version, "verified": True, "reason": "ok", "auto_activated": auto_activate, "fixtures": fixture_results}


def retire_skill(skill_id: str, *, store_dir: Path | str = ".ops/smartscripts", reason: str = "") -> dict[str, Any]:
    from fractalpus.smartscripts.healer import _health_lock, _read_state_file
    from fractalpus.smartscripts.runtime_cells.store import (
        SmartScriptStore,
        _atomic_write_json,
    )

    root = Path(store_dir)
    sdir = SmartScriptStore(root, include_builtin=False).skill_dir(skill_id)
    if not sdir.is_dir():
        return {"skill_id": skill_id, "retired": False, "reason": "skill_not_found"}
    with _health_lock(sdir):
        from fractalpus.smartscripts.healer import sync_health_record_fields

        health = _read_state_file(sdir / "health.json")
        sync_health_record_fields(health, "retired", skill_id=skill_id)
        health.update({"retired_reason": reason, "retired_utc": _utc_now_iso()})
        _atomic_write_json(sdir / "health.json", health)
        active_path = sdir / "active.json"
        if active_path.is_file():
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                active_data = {"skill_id": skill_id}
            sync_health_record_fields(active_data, "retired", skill_id=skill_id)
            _atomic_write_json(active_path, active_data)
        update_capability_index(root)
    return {"skill_id": skill_id, "retired": True, "reason": reason}


def get_skill_status(skill_id: str | None = None, *, store_dir: Path | str = ".ops/smartscripts") -> dict[str, Any]:
    from fractalpus.smartscripts.healer import _health_lock, _health_snapshot
    from fractalpus.smartscripts.runtime_cells.store import (
        SmartScriptStore,
        _discover_versions,
    )

    root = Path(store_dir)
    store = SmartScriptStore(root, include_builtin=False)
    if skill_id is not None:
        sdir = store.skill_dir(skill_id)
        if not sdir.is_dir():
            return {"skill_id": skill_id, "exists": False}
        with _health_lock(sdir):
            state, health, active_data = _health_snapshot(sdir)
        return {"skill_id": skill_id, "exists": True, "active_version": active_data.get("active_version"), "previous_version": active_data.get("previous_version"), "versions": _discover_versions(sdir), "health_state": state, "consecutive_failures": int(health.get("consecutive_failures", 0)), "degraded": bool(health.get("degraded", False))}
    skills = [get_skill_status(str(s["skill_id"]), store_dir=root) for s in store.list_skills()]
    return {"store_dir": str(root), "count": len(skills), "skills": skills}


def verify_deterministic_replay(
    runtime: Any, skill_id: str, inputs: dict[str, Any] | None = None, *,
    expected_outputs: dict[str, Any] | None = None, ledger_path: Path | str | None = None,
    provenance: str | None = None, require_live_provenance: bool = True,
) -> dict[str, Any]:
    from fractalpus.smartscripts.recorder import emit_capability_ledger_event
    from fractalpus.smartscripts.runtime_cells.failure_classifier import _has_live_work

    target_ledger, exec_id = Path(ledger_path) if ledger_path is not None else runtime.ledger_path, uuid.uuid4().hex
    runtime._last_effective_event_id = None
    replay_inputs = dict(inputs or {})
    eff_dry = replay_inputs.get("dry_run") is True
    if not eff_dry and "dry_run" not in replay_inputs:
        try:
            loaded_manifest, _, _ = runtime.store.load_manifest(skill_id)
            eff_dry = any(getattr(s, "name", None) == "dry_run" and getattr(s, "default", None) is True for s in (loaded_manifest.input_schema or ()))
        except (FileNotFoundError, ValueError):
            pass
    if eff_dry:
        return {"skill_id": skill_id, "execution_id": exec_id, "verified": False, "succeeded": False, "outputs_match": False, "receipt_id": None, "outputs": {}, "ledger_path": str(target_ledger), "reason": "dry_run_not_allowed_for_replay_verification"}
    receipt = runtime.run(skill_id, replay_inputs, auto_heal=False, dry_run=False, execution_id=exec_id, provenance=provenance, ledger_path=target_ledger, require_live_provenance=require_live_provenance)
    succeeded = bool(receipt.success) and receipt.execution_mode != "dry_run" and _has_live_work(receipt.step_outputs)
    outputs_match = True if expected_outputs is None else all(k in receipt.outputs and receipt.outputs[k] == v for k, v in expected_outputs.items())
    eff_ev = getattr(runtime, "_last_effective_event_id", None)
    verified = succeeded and outputs_match and (eff_ev is not None)
    if verified:
        vk: dict[str, Any] = {"capability_id": skill_id, "state": "verified", "kind": "smartscript", "execution_id": exec_id, "parent_event_id": eff_ev, "detail": {"mode": "deterministic_replay", "receipt_id": receipt.receipt_id}}
        if (receipt.provenance or provenance) is not None:
            vk["provenance"] = receipt.provenance or provenance
        emit_capability_ledger_event(target_ledger, **vk)
    return {"skill_id": skill_id, "execution_id": exec_id, "verified": verified, "succeeded": succeeded, "outputs_match": outputs_match, "receipt_id": receipt.receipt_id, "outputs": deepcopy(receipt.outputs), "ledger_path": str(target_ledger)}


def ensure_default_smartscript_packs_seeded(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Ensure default Fleet, stack, and real-computer SmartScript v2 packs are seeded."""
    from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts

    return seed_default_smartscripts(
        repo_root,
        store_dir=store_dir,
        overwrite=overwrite,
        include_real_computer_packs=True,
    )


# ---------------------------------------------------------------------------
# CLI self-probe
# ---------------------------------------------------------------------------


def _run_verify_live() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        receipt_file = tmp_path / "dag_receipts.jsonl"
        plan = lift_plan({
            "schema_version": "smartscript.v2",
            "plan_id": "verify-live-dag",
            "nodes": [
                {"id": "det_a", "kind": "det", "depends_on": [], "spec": {"callable": "fn_a"}},
                {"id": "det_b", "kind": "det", "depends_on": [], "spec": {"callable": "fn_b"}},
                {"id": "jev_check", "kind": "jev_s1", "depends_on": ["det_a", "det_b"], "spec": {"wire_type": "noul", "questions": [{"id": "ok", "type": "noul", "prompt": "Is output valid?"}]}},
                {"id": "s2_esc", "kind": "escalate_s2", "depends_on": ["jev_check"], "spec": {"tier": "peer_sniper"}},
            ],
        })
        receipt = HybridDagExecutor(
            callables={"fn_a": lambda: {"branch": "a", "ok": True}, "fn_b": lambda: {"branch": "b", "ok": True}},
            receipt_path=receipt_file,
        ).execute(plan, context={"state": {"probe": True}})
        g1_trip = check_g1_preflight(worktree_path=tmp_path / "does-not-exist-worktree")
        tier_b_blocked, _ = is_tier_b_blocked_step(types.SimpleNamespace(action="cli", params={"command": "git push --force origin main"}, metadata={}, desktop_anchor=None, browser_anchor=None, cli_anchor=None, sub_playbook_anchor=None, hybrid_anchor=None))
        g4_trip = check_g4_author_loop(diff_hashes=["aaa", "aaa", "aaa"], max_repeats=2)
        parsed = [json.loads(ln) for ln in receipt_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        checks = {
            "wave_count_ge_3": receipt.wave_count >= 3,
            "receipt_jsonl_roundtrip": len(parsed) == 1 and parsed[0]["plan_id"] == "verify-live-dag",
            "g1_missing_worktree_trips": g1_trip.status == "TRIP",
            "tier_b_blocks_force_push": bool(tier_b_blocked),
            "g4_loop_trips": g4_trip.status == "TRIP",
            "backend_declared": receipt.backend in {"smartscript_depot", "fallback"},
        }
        return {"ok": all(checks.values()), "backend": _ACTIVE_BACKEND, "smartscript_depot_version": SMARTSCRIPT_DEPOT_VERSION, "checks": checks, "receipt": receipt.to_dict()}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hybrid smartscript.v2 DAG Executor")
    parser.add_argument("--verify-live", action="store_true", help="Run the live multi-wave DAG self-probe and emit JSON receipt.")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.verify_live:
        result = _run_verify_live()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
