"""Recursive ``sub_smartscript`` & 3-System (``S0 -> S1 -> S2``) early-exit cascade engine.
# cli-only-intentional: reason=RY-2 scope restricts edits to triad_composer.py; live seam wiring tracked in follow-up expiry=2027-06-30

Reuses Fractalpus primitives:
- ``fractalpus.budget.ledger`` (``HOSTED_JEV_MODEL_ID``, ``OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL``,
  ``OPENROUTER_ENDPOINT``, ``estimate_hosted_jev_cost_usd``)
- ``fractalpus.smartscripts.jev_s1_adapter`` (``JevQuestionPack``, ``ask_s1_pack``, ``decide_tri_state``)
- ``fractalpus.smartscripts.pack_loader`` (``PACK_MANIFEST_SUFFIX``, ``get_packs_dir``)
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
    OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M,
    OPENROUTER_ENDPOINT,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    JevQuestionPack,
    ask_s1_pack,
    decide_tri_state,
)
from fractalpus.smartscripts.pack_loader import PACK_MANIFEST_SUFFIX, get_packs_dir

__all__ = [
    "RECEIPT_SCHEMA_VERSION",
    "TriadCascadeReceipt",
    "TriadComposerEngine",
    "TriadComposerError",
    "TriadCycleError",
    "TriadDepthError",
    "TriadIntegrityError",
    "TriadPackNotFoundError",
    "TriadStepTrace",
    "build_triad_depot_expr",
    "compile_triad_algebra",
    "compute_file_sha256",
    "discover_smartscript_packs",
    "execute_triad_smartscript",
    "is_ssdepot_available",
    "verify_pack_sha256",
]

RECEIPT_SCHEMA_VERSION: str = "triad_cascade_receipt.v1"

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class TriadComposerError(Exception):
    """Base error for recursive SmartScript composition and triad execution."""


class TriadCycleError(TriadComposerError):
    """Raised when a recursive ``sub_smartscript`` call introduces a cycle."""


class TriadDepthError(TriadComposerError):
    """Raised when recursive ``sub_smartscript`` nesting exceeds ``max_depth``."""


class TriadIntegrityError(TriadComposerError):
    """Raised on missing or mismatched SHA-256 pack digests (fail-closed)."""


class TriadPackNotFoundError(TriadComposerError):
    """Raised when a referenced SmartScript pack cannot be discovered."""


# ---------------------------------------------------------------------------
# Receipt & trace dataclasses
# ---------------------------------------------------------------------------


@dataclass
class TriadStepTrace:
    """Execution trace entry for a single step in a triad SmartScript run."""

    step_id: str
    tier: str
    step_kind: str
    sub_smartscript: str | None = None
    status: str = "ok"
    latency_ms: float = 0.0
    sha256_verified: bool = False
    sha256_actual: str | None = None
    output_namespace: str | None = None
    output: Any = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "tier": self.tier,
            "step_kind": self.step_kind,
            "sub_smartscript": self.sub_smartscript,
            "status": self.status,
            "latency_ms": round(float(self.latency_ms), 4),
            "sha256_verified": bool(self.sha256_verified),
            "sha256_actual": self.sha256_actual,
            "output_namespace": self.output_namespace,
            "output": self.output,
            "error": self.error,
        }


@dataclass
class TriadCascadeReceipt:
    """Auditable receipt for a ``S0 -> S1 -> S2`` SmartScript cascade execution."""

    skill_id: str
    s0_used: bool = False
    s1_used: bool = False
    s2_used: bool = False
    s1_tri_state: str | None = None
    early_exit_tier: str = "S0"
    total_latency_ms: float = 0.0
    tier_latency_ms: dict[str, float] = field(
        default_factory=lambda: {"S0": 0.0, "S1": 0.0, "S2": 0.0}
    )
    tier_cost_usd: dict[str, float] = field(
        default_factory=lambda: {"S0": 0.0, "S1": 0.0, "S2": 0.0}
    )
    escalation_path: list[str] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    s1_model: str | None = None
    s2_model: str | None = None
    sha256_verified: bool = True
    step_traces: list[TriadStepTrace] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    schema_version: str = RECEIPT_SCHEMA_VERSION
    calls_ssdepot: bool = False
    algebra_expr: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "skill_id": self.skill_id,
            "s0_used": bool(self.s0_used),
            "s1_used": bool(self.s1_used),
            "s2_used": bool(self.s2_used),
            "s1_tri_state": self.s1_tri_state,
            "early_exit_tier": self.early_exit_tier,
            "total_latency_ms": round(float(self.total_latency_ms), 4),
            "tier_latency_ms": {
                k: round(float(v), 4) for k, v in self.tier_latency_ms.items()
            },
            "tier_cost_usd": {
                k: float(v) for k, v in self.tier_cost_usd.items()
            },
            "escalation_path": list(self.escalation_path),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "s1_model": self.s1_model,
            "s2_model": self.s2_model,
            "sha256_verified": bool(self.sha256_verified),
            "step_traces": [t.to_dict() for t in self.step_traces],
            "outputs": dict(self.outputs),
            "calls_ssdepot": bool(self.calls_ssdepot),
            "algebra_expr": self.algebra_expr,
        }


# ---------------------------------------------------------------------------
# Dynamic pack discovery & SHA-256 verification
# ---------------------------------------------------------------------------


def _extract_manifest_skill_id(path: Path) -> str:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, Mapping):
            raw_id = data.get("skill_id") or data.get("id")
            if isinstance(raw_id, str) and raw_id.strip():
                return raw_id.strip()
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        pass
    name = path.name
    if name.endswith(PACK_MANIFEST_SUFFIX):
        return name[: -len(PACK_MANIFEST_SUFFIX)]
    return path.stem


def discover_smartscript_packs(
    search_dirs: Sequence[Path] | None = None,
) -> dict[str, Path]:
    """Dynamically discover ``*.smartscript.json`` manifests with zero hardcoded registries.

    Scans ``smartscripts/packs/**/*.smartscript.json`` (relative to repo root via
    :func:`pack_loader.get_packs_dir`) plus any custom ``search_dirs``. Later entries
    in ``search_dirs`` override earlier paths on identical ``skill_id``.
    """
    dirs: list[Path] = []
    try:
        default_dir = get_packs_dir()
        if default_dir.is_dir():
            dirs.append(default_dir)
    except FileNotFoundError:
        repo_packs = Path(__file__).resolve().parents[2] / "smartscripts" / "packs"
        if repo_packs.is_dir():
            dirs.append(repo_packs)

    if search_dirs:
        for raw_dir in search_dirs:
            d = Path(raw_dir)
            if d.is_dir():
                dirs.append(d)

    discovered: dict[str, Path] = {}
    for base in dirs:
        for path in sorted(base.rglob(f"*{PACK_MANIFEST_SUFFIX}")):
            if not path.is_file():
                continue
            skill_id = _extract_manifest_skill_id(path)
            discovered[skill_id] = path
    return discovered


def compute_file_sha256(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of ``path``."""
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_pack_sha256(
    path: Path,
    expected_sha256: str | None,
    *,
    require_sha256: bool = False,
) -> str:
    """Verify ``path`` against ``expected_sha256`` with fail-closed semantics.

    Raises :class:`TriadIntegrityError` if:
    - ``expected_sha256`` is missing/empty when ``require_sha256=True``
    - the computed digest does not match ``expected_sha256``
    - the file does not exist or cannot be read
    """
    target = Path(path)
    if not target.is_file():
        raise TriadIntegrityError(f"SmartScript pack file not found for SHA-256 check: {target}")

    try:
        actual = compute_file_sha256(target)
    except OSError as exc:
        raise TriadIntegrityError(f"Failed to read SmartScript pack for SHA-256 check: {target}") from exc

    expected = expected_sha256.strip().lower() if isinstance(expected_sha256, str) else ""
    if not expected:
        if require_sha256:
            raise TriadIntegrityError(
                f"Missing required expected_sha256 for SmartScript pack: {target}"
            )
        return actual

    if not hmac.compare_digest(actual.lower(), expected):
        raise TriadIntegrityError(
            f"SHA-256 mismatch for {target}: expected={expected} actual={actual}"
        )
    return actual


# ---------------------------------------------------------------------------
# Input binding & template resolution helpers
# ---------------------------------------------------------------------------


def _lookup_dotted_path(root: Mapping[str, Any], expr: str) -> tuple[bool, Any]:
    parts = [p.strip() for p in expr.strip().split(".") if p.strip()]
    if not parts:
        return False, None
    cur: Any = root
    for part in parts:
        if isinstance(cur, Mapping) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _resolve_binding_value(raw_value: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(raw_value, str):
        stripped = raw_value.strip()
        full_match = _TEMPLATE_VAR_RE.fullmatch(stripped)
        if full_match:
            found, resolved = _lookup_dotted_path(context, full_match.group(1))
            return resolved if found else raw_value
        if "{{" in raw_value and "}}" in raw_value:
            def _sub(match: re.Match[str]) -> str:
                found, resolved = _lookup_dotted_path(context, match.group(1))
                return str(resolved) if found else match.group(0)

            return _TEMPLATE_VAR_RE.sub(_sub, raw_value)
        found, resolved = _lookup_dotted_path(context, stripped)
        if found and ("." in stripped or stripped in context):
            return resolved
        return raw_value
    if isinstance(raw_value, Mapping):
        return {k: _resolve_binding_value(v, context) for k, v in raw_value.items()}
    if isinstance(raw_value, list):
        return [_resolve_binding_value(v, context) for v in raw_value]
    return raw_value


def _bind_step_inputs(
    input_bindings: Mapping[str, Any] | None,
    parent_inputs: Mapping[str, Any],
    namespaces: Mapping[str, Any],
) -> dict[str, Any]:
    if not input_bindings:
        return dict(parent_inputs)
    context: dict[str, Any] = {
        "inputs": dict(parent_inputs),
        **namespaces,
    }
    for k, v in parent_inputs.items():
        context.setdefault(k, v)
    return {
        str(target_key): _resolve_binding_value(expr, context)
        for target_key, expr in input_bindings.items()
    }


_S1_STEP_KINDS = frozenset({"jev_s1_gate", "s1_gate", "jev_s1"})
_S2_STEP_KINDS = frozenset({"s2_escalate", "s2_llm", "openrouter_s2"})


def _step_tier(step: Mapping[str, Any]) -> str:
    raw_tier = step.get("tier")
    if isinstance(raw_tier, str) and raw_tier.strip():
        return raw_tier.strip().upper()
    kind = str(step.get("step_kind") or step.get("kind") or "").strip().lower()
    if kind in _S1_STEP_KINDS:
        return "S1"
    if kind in _S2_STEP_KINDS:
        return "S2"
    return "S0"


def _validate_probability_threshold(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TriadComposerError(f"{name} must be a finite number in [0.0, 1.0]")
    fval = float(value)
    if not math.isfinite(fval) or fval < 0.0 or fval > 1.0:
        raise TriadComposerError(f"{name} must be a finite number in [0.0, 1.0], got {value!r}")
    return fval


def _output_signals_ambiguity(
    output: Any,
    confidence_threshold: float,
) -> bool:
    if not isinstance(output, Mapping):
        return False
    if output.get("ambiguous") is True or output.get("needs_s1") is True:
        return True
    if output.get("force_s1") is True or output.get("escalate") is True:
        return True
    conf = output.get("confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool):
        fconf = float(conf)
        if not math.isfinite(fconf):
            return True
        return fconf < confidence_threshold
    return False


def _default_openrouter_s2_call(
    messages: list[dict[str, str]],
    *,
    model: str = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
) -> dict[str, Any]:
    """Call OpenRouter with ``provider.sort='price'`` and ZERO ``max_tokens`` cap."""
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise TriadComposerError(
            "OPENROUTER_API_KEY is required for live S2 escalation when no s2_client is injected"
        )
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "provider": {"sort": "price"},
    }
    req = urllib.request.Request(
        OPENROUTER_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        raise TriadComposerError(f"OpenRouter S2 call failed: {exc}") from exc


# ---------------------------------------------------------------------------
# Lazy smartscript-depot v0.4.0 Cognitive Algebra adapter & lowering
# ---------------------------------------------------------------------------

_SSDEPOT_REQUIRED_SYMBOLS = (
    "Compose",
    "Pipe",
    "Branch",
    "FanOut",
    "Judge",
    "Fallback",
    "Fence",
    "Comb",
    "Invoke",
    "DagExecutor",
    "DagManifest",
    "ExecContext",
    "AlgebraicResult",
    "PackRegistry",
    "compile_expr",
    "verify_manifest_static",
)


def _get_ssdepot_symbols() -> dict[str, Any] | None:
    """Resolve ``smartscript_depot`` symbols lazily without caching stale absence.

    Checks ``fractalpus.bridges.ssdepot_v040_adapter`` first, then falls back to
    importing ``smartscript_depot`` directly via ``importlib``. Always respects
    ``sys.modules`` overrides so tests can simulate package absence cleanly.
    """
    if "smartscript_depot" in sys.modules and sys.modules["smartscript_depot"] is None:
        return None

    try:
        adapter = importlib.import_module("fractalpus.bridges.ssdepot_v040_adapter")
        is_avail = getattr(adapter, "is_depot_available", None)
        get_syms = getattr(adapter, "get_depot_symbols", None)
        if callable(is_avail) and callable(get_syms) and is_avail():
            syms = get_syms()
            if isinstance(syms, Mapping) and all(k in syms for k in _SSDEPOT_REQUIRED_SYMBOLS):
                return dict(syms)
    except (ImportError, ModuleNotFoundError):
        pass

    try:
        depot = importlib.import_module("smartscript_depot")
    except (ImportError, ModuleNotFoundError):
        return None

    syms: dict[str, Any] = {}
    for name in _SSDEPOT_REQUIRED_SYMBOLS:
        if not hasattr(depot, name):
            return None
        syms[name] = getattr(depot, name)
    return syms


def is_ssdepot_available() -> bool:
    """Return ``True`` when ``smartscript_depot`` Cognitive Algebra is importable."""
    return _get_ssdepot_symbols() is not None


def _lower_step_to_depot_expr(step: Mapping[str, Any]) -> dict[str, Any]:
    step_id = str(step.get("id") or step.get("step_id") or "step")
    step_kind = str(step.get("step_kind") or step.get("kind") or "python_callable").strip().lower()
    sub_ref = step.get("sub_smartscript")
    if step_kind == "sub_smartscript" or sub_ref:
        return {
            "op": "compose",
            "variant": "call",
            "ref": str(sub_ref or step_id),
        }
    target = str(step.get("callable") or step.get("action") or step_id)
    return {
        "op": "invoke",
        "target": target,
    }


def build_triad_depot_expr(
    manifest: Mapping[str, Any],
    *,
    include_fence: bool = False,
) -> dict[str, Any]:
    """Express an ``S0 -> S1 -> S2`` manifest as a ``smartscript_depot`` v2.1 expr dict."""
    skill_id = str(manifest.get("skill_id") or manifest.get("id") or "unknown")
    steps_raw = manifest.get("steps")
    steps: list[Mapping[str, Any]] = [
        s for s in steps_raw if isinstance(s, Mapping)
    ] if isinstance(steps_raw, list) else []

    s0_steps = [s for s in steps if _step_tier(s) == "S0"]
    s1_steps = [s for s in steps if _step_tier(s) == "S1"]
    s2_steps = [s for s in steps if _step_tier(s) == "S2"]

    if not s0_steps:
        s0_expr: dict[str, Any] = {"op": "invoke", "target": f"{skill_id}_s0"}
    elif len(s0_steps) == 1:
        s0_expr = _lower_step_to_depot_expr(s0_steps[0])
    else:
        s0_expr = {
            "op": "fanout",
            "branches": [_lower_step_to_depot_expr(s) for s in s0_steps],
        }

    s1_prompt = (
        str(s1_steps[0].get("prompt"))
        if s1_steps and s1_steps[0].get("prompt")
        else f"Evaluate S0 result for {skill_id} via {HOSTED_JEV_MODEL_ID}: act, hold, or escalate?"
    )
    s1_expr: dict[str, Any] = {
        "op": "judge",
        "wire_type": "choice",
        "prompt": s1_prompt,
    }

    if not s2_steps:
        s2_expr: dict[str, Any] = {
            "op": "invoke",
            "target": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
        }
    elif len(s2_steps) == 1:
        s2_expr = _lower_step_to_depot_expr(s2_steps[0])
    else:
        s2_expr = {
            "op": "pipe",
            "steps": [_lower_step_to_depot_expr(s) for s in s2_steps],
        }

    cascade_steps: list[dict[str, Any]] = [
        s0_expr,
        {
            "op": "branch",
            "pred": "needs_s1",
            "on_true": {
                "op": "fallback",
                "primary": s1_expr,
                "fallback": s2_expr,
            },
            "on_false": {"op": "invoke", "target": f"{skill_id}_s0_exit"},
        },
    ]
    if include_fence:
        cascade_steps.append(
            {
                "op": "fence",
                "variant": "airlock",
                "label": f"{skill_id}_airlock",
            }
        )
    return {
        "op": "pipe",
        "steps": cascade_steps,
    }


def compile_triad_algebra(
    manifest: Mapping[str, Any],
    *,
    include_fence: bool = False,
) -> dict[str, Any]:
    """Lower a triad manifest to a ``smartscript_depot`` Cognitive Algebra bundle."""
    skill_id = str(manifest.get("skill_id") or manifest.get("id") or "unknown")
    expr = build_triad_depot_expr(manifest, include_fence=include_fence)
    syms = _get_ssdepot_symbols()
    if syms is None:
        return {
            "expr": expr,
            "compiled_comb": None,
            "dag_manifest": None,
            "calls_ssdepot": False,
        }

    compiled_comb = syms["compile_expr"](expr)
    dag_manifest = syms["DagManifest"](
        id=skill_id,
        name=str(manifest.get("name") or skill_id),
        version=str(manifest.get("version") or "0.1.0"),
        expr=expr,
    )
    return {
        "expr": expr,
        "compiled_comb": compiled_comb,
        "dag_manifest": dag_manifest,
        "calls_ssdepot": True,
    }


# ---------------------------------------------------------------------------
# Triad Composer Engine
# ---------------------------------------------------------------------------


class TriadComposerEngine:
    """Executes declarative SmartScripts with recursive composition & S0->S1->S2 cascade."""

    def __init__(
        self,
        *,
        pack_dirs: Sequence[Path] | None = None,
        max_depth: int = 16,
        require_sha256: bool = False,
        jev_ask_fn: Callable[..., Any] | None = None,
        s2_client: Callable[..., Any] | None = None,
        python_callables: Mapping[str, Callable[..., Any]] | None = None,
    ) -> None:
        self.pack_dirs = tuple(Path(p) for p in pack_dirs) if pack_dirs else None
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise ValueError(f"max_depth must be a non-negative integer, got {max_depth!r}")
        self.max_depth = max_depth
        self.require_sha256 = bool(require_sha256)
        self._jev_ask_fn = jev_ask_fn
        self._s2_client = s2_client
        self._python_callables: dict[str, Callable[..., Any]] = dict(python_callables or {})

    def _resolve_pack(
        self,
        pack_or_skill_id: str | Mapping[str, Any] | Path,
        *,
        expected_sha256: str | None = None,
    ) -> tuple[dict[str, Any], Path | None, bool, str | None]:
        if isinstance(pack_or_skill_id, Mapping):
            return dict(pack_or_skill_id), None, False, None

        pack_path: Path | None = None
        if isinstance(pack_or_skill_id, Path):
            pack_path = pack_or_skill_id
        else:
            ref = str(pack_or_skill_id).strip()
            candidate = Path(ref)
            if candidate.is_file():
                pack_path = candidate
            else:
                packs = discover_smartscript_packs(self.pack_dirs)
                pack_path = packs.get(ref)
                if pack_path is None:
                    raise TriadPackNotFoundError(
                        f"SmartScript pack not found: {ref!r} "
                        f"(discovered={sorted(packs.keys())})"
                    )

        if not pack_path.is_file():
            raise TriadPackNotFoundError(f"SmartScript pack file not found: {pack_path}")

        sha_actual: str | None = None
        sha_verified = False
        if expected_sha256 or self.require_sha256:
            sha_actual = verify_pack_sha256(
                pack_path,
                expected_sha256,
                require_sha256=self.require_sha256,
            )
            sha_verified = True
        else:
            sha_actual = compute_file_sha256(pack_path)

        try:
            manifest = json.loads(pack_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise TriadComposerError(f"Failed to parse SmartScript pack {pack_path}: {exc}") from exc
        if not isinstance(manifest, dict):
            raise TriadComposerError(f"SmartScript manifest must be a JSON object: {pack_path}")
        return manifest, pack_path, sha_verified, sha_actual

    def execute(
        self,
        pack_or_skill_id: str | Mapping[str, Any] | Path,
        inputs: Mapping[str, Any] | None = None,
    ) -> TriadCascadeReceipt:
        return self._execute_internal(
            pack_or_skill_id,
            inputs=inputs,
            call_stack=(),
            depth=0,
            expected_sha256=None,
        )

    def _execute_internal(
        self,
        pack_or_skill_id: str | Mapping[str, Any] | Path,
        *,
        inputs: Mapping[str, Any] | None,
        call_stack: tuple[str, ...],
        depth: int,
        expected_sha256: str | None,
    ) -> TriadCascadeReceipt:
        t_start = time.perf_counter()
        if depth > self.max_depth:
            raise TriadDepthError(
                f"Recursive sub_smartscript depth {depth} exceeded max_depth={self.max_depth} "
                f"(stack={list(call_stack)})"
            )

        manifest, _pack_path, root_sha_verified, _root_sha = self._resolve_pack(
            pack_or_skill_id,
            expected_sha256=expected_sha256,
        )
        skill_id = str(manifest.get("skill_id") or manifest.get("id") or "unknown")

        if skill_id in call_stack:
            cycle_path = [*call_stack, skill_id]
            raise TriadCycleError(
                f"Cycle detected in sub_smartscript execution: {' -> '.join(cycle_path)}"
            )

        active_stack = (*call_stack, skill_id)
        run_inputs: dict[str, Any] = dict(inputs or {})
        raw_triad_meta = manifest.get("triad_meta")
        if raw_triad_meta is not None and not isinstance(raw_triad_meta, Mapping):
            raise TriadComposerError(
                f"SmartScript 'triad_meta' must be a mapping for {skill_id!r}"
            )
        triad_meta = raw_triad_meta if raw_triad_meta is not None else {}
        early_exit_enabled = bool(triad_meta.get("early_exit_enabled", True))
        s0_conf_threshold = _validate_probability_threshold(
            "s0_confidence_threshold", triad_meta.get("s0_confidence_threshold", 0.80)
        )
        act_threshold = _validate_probability_threshold(
            "s1_act_threshold", triad_meta.get("s1_act_threshold", 0.80)
        )
        hold_threshold = _validate_probability_threshold(
            "s1_hold_threshold", triad_meta.get("s1_hold_threshold", 0.40)
        )
        if hold_threshold > act_threshold:
            raise TriadComposerError(
                f"s1_hold_threshold ({hold_threshold}) must be <= s1_act_threshold ({act_threshold})"
            )

        steps_raw = manifest.get("steps")
        if steps_raw is None:
            steps: list[Mapping[str, Any]] = []
        elif not isinstance(steps_raw, list):
            raise TriadComposerError(f"SmartScript 'steps' must be a list for {skill_id!r}")
        else:
            steps = []
            for idx, item in enumerate(steps_raw):
                if not isinstance(item, Mapping):
                    raise TriadComposerError(
                        f"SmartScript step[{idx}] must be a mapping for {skill_id!r}"
                    )
                tier = _step_tier(item)
                if tier not in ("S0", "S1", "S2"):
                    raise TriadComposerError(
                        f"SmartScript step[{idx}] has invalid tier {tier!r} for {skill_id!r}; "
                        "expected one of 'S0', 'S1', 'S2'"
                    )
                steps.append(item)

        s0_steps = [s for s in steps if _step_tier(s) == "S0"]
        s1_steps = [s for s in steps if _step_tier(s) == "S1"]
        s2_steps = [s for s in steps if _step_tier(s) == "S2"]

        traces: list[TriadStepTrace] = []
        namespaces: dict[str, Any] = {}
        tier_latency: dict[str, float] = {"S0": 0.0, "S1": 0.0, "S2": 0.0}
        tier_cost: dict[str, float] = {"S0": 0.0, "S1": 0.0, "S2": 0.0}
        estimated_cost_usd = 0.0
        s0_used = False
        s1_used = False
        s2_used = False
        s1_tri_state: str | None = None
        s1_model: str | None = None
        s2_model: str | None = None
        all_sha_verified = root_sha_verified
        s0_ambiguous = bool(run_inputs.get("force_s1", False))

        syms = _get_ssdepot_symbols()
        calls_ssdepot = syms is not None
        algebra_expr = build_triad_depot_expr(manifest) if calls_ssdepot else None

        def _exec_s0_stage() -> None:
            nonlocal s0_used, s1_used, s2_used, s1_model, s2_model, s1_tri_state
            nonlocal all_sha_verified, estimated_cost_usd, s0_ambiguous
            for step in s0_steps:
                s0_used = True
                trace, step_out, child_cost, child_receipt = self._run_step(
                    step,
                    tier="S0",
                    run_inputs=run_inputs,
                    namespaces=namespaces,
                    active_stack=active_stack,
                    depth=depth,
                )
                traces.append(trace)
                tier_latency["S0"] += trace.latency_ms
                estimated_cost_usd += child_cost
                if child_receipt is not None:
                    for _t in ("S0", "S1", "S2"):
                        tier_cost[_t] += float(child_receipt.tier_cost_usd.get(_t, 0.0))
                else:
                    tier_cost["S0"] += float(child_cost)
                if trace.sha256_verified:
                    all_sha_verified = True
                if child_receipt is not None:
                    if child_receipt.s1_used:
                        s1_used = True
                        s1_model = child_receipt.s1_model or HOSTED_JEV_MODEL_ID
                        s1_tri_state = child_receipt.s1_tri_state
                        tier_latency["S1"] += child_receipt.tier_latency_ms.get("S1", 0.0)
                    if child_receipt.s2_used:
                        s2_used = True
                        s2_model = child_receipt.s2_model or OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
                        tier_latency["S2"] += child_receipt.tier_latency_ms.get("S2", 0.0)
                if _output_signals_ambiguity(step_out, s0_conf_threshold):
                    s0_ambiguous = True

        def _exec_s1_stage() -> None:
            nonlocal s1_used, s1_model, s1_tri_state, estimated_cost_usd
            need_s1 = (not s1_used or s1_tri_state is None) and (
                bool(s1_steps) or s0_ambiguous or not s0_used
            )
            if not need_s1:
                return
            if s1_steps:
                for step in s1_steps:
                    s1_used = True
                    s1_model = HOSTED_JEV_MODEL_ID
                    trace, _step_out, step_cost, tri_state = self._run_s1_step(
                        step,
                        run_inputs=run_inputs,
                        namespaces=namespaces,
                        act_threshold=act_threshold,
                        hold_threshold=hold_threshold,
                    )
                    traces.append(trace)
                    tier_latency["S1"] += trace.latency_ms
                    tier_cost["S1"] += float(step_cost)
                    estimated_cost_usd += step_cost
                    if tri_state is not None:
                        s1_tri_state = tri_state
            else:
                s1_used = True
                s1_model = HOSTED_JEV_MODEL_ID
                synth_step: dict[str, Any] = {
                    "id": f"{skill_id}_s1_gate",
                    "step_kind": "jev_s1_gate",
                    "tier": "S1",
                    "output_namespace": "s1_gate",
                }
                trace, _step_out, step_cost, tri_state = self._run_s1_step(
                    synth_step,
                    run_inputs=run_inputs,
                    namespaces=namespaces,
                    act_threshold=act_threshold,
                    hold_threshold=hold_threshold,
                )
                traces.append(trace)
                tier_latency["S1"] += trace.latency_ms
                tier_cost["S1"] += float(step_cost)
                estimated_cost_usd += step_cost
                s1_tri_state = tri_state

        def _exec_s2_stage() -> None:
            nonlocal s2_used, s2_model, estimated_cost_usd
            if not (s1_tri_state == "escalate" or bool(run_inputs.get("force_s2", False))):
                return
            if s2_steps:
                for step in s2_steps:
                    s2_used = True
                    s2_model = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
                    trace, _step_out, step_cost = self._run_s2_step(
                        step,
                        skill_id=skill_id,
                        run_inputs=run_inputs,
                        namespaces=namespaces,
                    )
                    traces.append(trace)
                    tier_latency["S2"] += trace.latency_ms
                    tier_cost["S2"] += float(step_cost)
                    estimated_cost_usd += step_cost
            else:
                s2_used = True
                s2_model = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
                synth_s2: dict[str, Any] = {
                    "id": f"{skill_id}_s2_escalate",
                    "step_kind": "s2_llm",
                    "tier": "S2",
                    "output_namespace": "s2_result",
                }
                trace, _step_out, step_cost = self._run_s2_step(
                    synth_s2,
                    skill_id=skill_id,
                    run_inputs=run_inputs,
                    namespaces=namespaces,
                )
                traces.append(trace)
                tier_latency["S2"] += trace.latency_ms
                tier_cost["S2"] += float(step_cost)
                estimated_cost_usd += step_cost

        def _build_receipt(early_exit_tier: str) -> TriadCascadeReceipt:
            total_ms = (time.perf_counter() - t_start) * 1000.0
            escalation_path = [
                tier
                for tier, used in (("S0", s0_used), ("S1", s1_used), ("S2", s2_used))
                if used
            ]
            return TriadCascadeReceipt(
                skill_id=skill_id,
                s0_used=s0_used,
                s1_used=s1_used,
                s2_used=s2_used,
                s1_tri_state=s1_tri_state,
                early_exit_tier=early_exit_tier,
                total_latency_ms=total_ms,
                tier_latency_ms=tier_latency,
                tier_cost_usd=tier_cost,
                escalation_path=escalation_path,
                estimated_cost_usd=estimated_cost_usd,
                s1_model=s1_model,
                s2_model=s2_model,
                sha256_verified=all_sha_verified,
                step_traces=traces,
                outputs=namespaces,
                calls_ssdepot=calls_ssdepot,
                algebra_expr=algebra_expr,
            )

        if calls_ssdepot and syms is not None:
            Comb = syms["Comb"]
            Pipe = syms["Pipe"]
            AlgebraicResult = syms["AlgebraicResult"]
            ExecContext = syms["ExecContext"]

            def _s0_comb_fn(_val: Any, _ctx: Any) -> Any:
                _exec_s0_stage()
                early = (
                    early_exit_enabled
                    and s0_used
                    and not s0_ambiguous
                    and not s1_used
                    and not s2_used
                )
                return AlgebraicResult(value={"early_exit": "S0" if early else None}, ok=True)

            def _s1_comb_fn(val: Any, _ctx: Any) -> Any:
                if isinstance(val, Mapping) and val.get("early_exit") == "S0":
                    return AlgebraicResult(value=val, ok=True)
                _exec_s1_stage()
                early = s1_used and s1_tri_state in ("act", "hold")
                return AlgebraicResult(value={"early_exit": "S1" if early else None}, ok=True)

            def _s2_comb_fn(val: Any, _ctx: Any) -> Any:
                if isinstance(val, Mapping) and val.get("early_exit") in ("S0", "S1"):
                    return AlgebraicResult(value=val, ok=True)
                _exec_s2_stage()
                tier = "S2" if s2_used else ("S1" if s1_used else "S0")
                return AlgebraicResult(value={"early_exit": tier}, ok=True)

            cascade_comb = Pipe(
                Pipe(
                    Comb(_s0_comb_fn, op="triad_s0"),
                    Comb(_s1_comb_fn, op="triad_s1"),
                ),
                Comb(_s2_comb_fn, op="triad_s2"),
            )
            exec_ctx = ExecContext(inputs=dict(run_inputs), depth=depth, max_depth=self.max_depth)
            alg_result = cascade_comb.fn(run_inputs, exec_ctx)
            alg_val = getattr(alg_result, "value", None)
            exit_tier = (
                str(alg_val.get("early_exit"))
                if isinstance(alg_val, Mapping) and alg_val.get("early_exit")
                else ("S2" if s2_used else ("S1" if s1_used else "S0"))
            )
            return _build_receipt(exit_tier)

        # --- Local sterile fallback when smartscript_depot is absent ---
        _exec_s0_stage()
        if early_exit_enabled and s0_used and not s0_ambiguous and not s1_used and not s2_used:
            return _build_receipt("S0")

        _exec_s1_stage()
        if s1_used and s1_tri_state in ("act", "hold"):
            return _build_receipt("S1")

        _exec_s2_stage()
        early_exit_tier = "S2" if s2_used else ("S1" if s1_used else "S0")
        return _build_receipt(early_exit_tier)

    def _run_step(
        self,
        step: Mapping[str, Any],
        *,
        tier: str,
        run_inputs: Mapping[str, Any],
        namespaces: dict[str, Any],
        active_stack: tuple[str, ...],
        depth: int,
    ) -> tuple[TriadStepTrace, Any, float, TriadCascadeReceipt | None]:
        t0 = time.perf_counter()
        step_id = str(step.get("id") or step.get("step_id") or "step")
        step_kind = str(step.get("step_kind") or step.get("kind") or "python_callable")
        out_ns = step.get("output_namespace")
        sub_ref = step.get("sub_smartscript")

        raw_bindings = step.get("input_bindings")
        if raw_bindings is not None and not isinstance(raw_bindings, Mapping):
            raise TriadComposerError(
                f"Step {step_id!r} input_bindings must be a mapping"
            )
        if step_kind == "sub_smartscript" or sub_ref is not None:
            if not isinstance(sub_ref, str) or not sub_ref.strip():
                raise TriadComposerError(
                    f"Step {step_id!r} requires a non-empty string 'sub_smartscript' reference"
                )
            child_ref = sub_ref.strip()
            child_expected_sha = step.get("expected_sha256")
            bound_inputs = _bind_step_inputs(
                raw_bindings,
                run_inputs,
                namespaces,
            )
            child_receipt = self._execute_internal(
                child_ref,
                inputs=bound_inputs,
                call_stack=active_stack,
                depth=depth + 1,
                expected_sha256=str(child_expected_sha) if isinstance(child_expected_sha, str) else None,
            )
            child_out = dict(child_receipt.outputs)
            if isinstance(out_ns, str) and out_ns.strip():
                namespaces[out_ns.strip()] = child_out
            else:
                namespaces[step_id] = child_out
            latency_ms = (time.perf_counter() - t0) * 1000.0
            trace = TriadStepTrace(
                step_id=step_id,
                tier=tier,
                step_kind="sub_smartscript",
                sub_smartscript=child_ref,
                status="ok",
                latency_ms=latency_ms,
                sha256_verified=child_receipt.sha256_verified,
                sha256_actual=None,
                output_namespace=str(out_ns) if out_ns else step_id,
                output=child_out,
            )
            return trace, child_out, child_receipt.estimated_cost_usd, child_receipt

        # Python callable / deterministic S0 step
        bound_inputs = _bind_step_inputs(
            raw_bindings,
            run_inputs,
            namespaces,
        )
        callable_name = str(step.get("callable") or step.get("action") or step_id)
        fn = self._python_callables.get(callable_name)
        if fn is not None:
            result = fn(bound_inputs)
        elif "default_output" in step:
            result = step["default_output"]
        else:
            result = {"ok": True, "step_id": step_id, "inputs": bound_inputs}

        if isinstance(out_ns, str) and out_ns.strip():
            namespaces[out_ns.strip()] = result
        else:
            namespaces[step_id] = result
        latency_ms = (time.perf_counter() - t0) * 1000.0
        trace = TriadStepTrace(
            step_id=step_id,
            tier=tier,
            step_kind=step_kind,
            status="ok",
            latency_ms=latency_ms,
            sha256_verified=False,
            output_namespace=str(out_ns) if out_ns else step_id,
            output=result,
        )
        return trace, result, 0.0, None

    def _run_s1_step(
        self,
        step: Mapping[str, Any],
        *,
        run_inputs: Mapping[str, Any],
        namespaces: dict[str, Any],
        act_threshold: float,
        hold_threshold: float,
    ) -> tuple[TriadStepTrace, Any, float, str]:
        t0 = time.perf_counter()
        step_id = str(step.get("id") or step.get("step_id") or "s1_gate")
        out_ns = str(step.get("output_namespace") or step_id)
        questions = step.get("questions") or [
            {
                "id": "proceed",
                "type": "noul",
                "instructions": "Is the S0 result sufficient to act without S2 escalation?",
            }
        ]
        state = {
            "inputs": dict(run_inputs),
            "outputs": dict(namespaces),
        }

        if self._jev_ask_fn is not None:
            raw_decision = self._jev_ask_fn(state, questions)
        else:
            pack = JevQuestionPack(questions=list(questions), pack_id=step_id)
            raw_decision = ask_s1_pack(pack, state=state)

        explicit_tri_state = (
            raw_decision.get("tri_state")
            if isinstance(raw_decision, Mapping)
            else None
        )
        if isinstance(explicit_tri_state, str) and explicit_tri_state in (
            "act",
            "hold",
            "escalate",
        ):
            tri_state = explicit_tri_state
        else:
            tri_state = decide_tri_state(
                raw_decision,
                act_threshold=act_threshold,
                hold_threshold=hold_threshold,
            )
        est_cost = estimate_hosted_jev_cost_usd(
            input_tokens=max(1, len(json.dumps(state)) // 4),
            output_tokens=0,
        )
        output_obj = {
            "model": HOSTED_JEV_MODEL_ID,
            "tri_state": tri_state,
            "decision": raw_decision if isinstance(raw_decision, Mapping) else str(raw_decision),
        }
        namespaces[out_ns] = output_obj
        latency_ms = (time.perf_counter() - t0) * 1000.0
        trace = TriadStepTrace(
            step_id=step_id,
            tier="S1",
            step_kind=str(step.get("step_kind") or "jev_s1_gate"),
            status="ok",
            latency_ms=latency_ms,
            output_namespace=out_ns,
            output=output_obj,
        )
        return trace, output_obj, est_cost, tri_state

    def _run_s2_step(
        self,
        step: Mapping[str, Any],
        *,
        skill_id: str,
        run_inputs: Mapping[str, Any],
        namespaces: dict[str, Any],
    ) -> tuple[TriadStepTrace, Any, float]:
        t0 = time.perf_counter()
        step_id = str(step.get("id") or step.get("step_id") or "s2_escalate")
        out_ns = str(step.get("output_namespace") or step_id)
        prompt = str(
            step.get("prompt")
            or f"Resolve escalated SmartScript {skill_id!r} with context: {json.dumps(namespaces, default=str)}"
        )
        messages = [{"role": "user", "content": prompt}]

        if self._s2_client is not None:
            raw_resp = self._s2_client(
                messages=messages,
                model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
                provider={"sort": "price"},
                inputs=dict(run_inputs),
                namespaces=dict(namespaces),
            )
        else:
            raw_resp = _default_openrouter_s2_call(
                messages,
                model=OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
            )

        in_tokens = max(1, len(prompt) // 4)
        out_tokens = max(1, len(json.dumps(raw_resp, default=str)) // 4)
        est_cost = (
            (in_tokens / 1_000_000.0) * OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M
            + (out_tokens / 1_000_000.0) * OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M
        )
        output_obj = {
            "model": OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
            "response": raw_resp,
        }
        namespaces[out_ns] = output_obj
        latency_ms = (time.perf_counter() - t0) * 1000.0
        trace = TriadStepTrace(
            step_id=step_id,
            tier="S2",
            step_kind=str(step.get("step_kind") or "s2_llm"),
            status="ok",
            latency_ms=latency_ms,
            output_namespace=out_ns,
            output=output_obj,
        )
        return trace, output_obj, est_cost


def execute_triad_smartscript(
    pack_or_skill_id: str | Mapping[str, Any] | Path,
    inputs: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> TriadCascadeReceipt:
    """Convenience entrypoint creating a :class:`TriadComposerEngine` and running one pack."""
    engine = TriadComposerEngine(**kwargs)
    return engine.execute(pack_or_skill_id, inputs=inputs)
