"""Core composable SmartScript base class and run receipt contract."""
from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, make_dataclass
from enum import Enum
import hashlib
import hmac
import json
import os
from pathlib import Path
import time
from typing import Any, Generic, TypeVar

_TIn, _TOut = TypeVar("_TIn"), TypeVar("_TOut")
try:
    from smartscript_depot.core.algebra import AlgebraicResult, Comb, ExecContext, FanOut, Pipe
    from smartscript_depot.core.base import SmartScript as DepotSmartScript, SmartScriptRunReceipt as DepotSmartScriptRunReceipt
    from smartscript_depot.core.factory import SmartScriptFactory
    from smartscript_depot.core.verdicts import (
        ALIGNMENT_VERDICTS, AlignmentVerdict, ConstitutionalVerdictV1,
        canonical_json_dumps, compute_hmac_signature, verify_hmac_signature,
    )
    DEPOT_AVAILABLE: bool = True
except ImportError:
    DEPOT_AVAILABLE = False
    ALIGNMENT_VERDICTS: tuple[str, ...] = ("ALIGNED", "VIOLATION", "ESCALATE_TO_CURIOUS_S2", "ESCALATE_TO_S2B", "INTELLIGENCE_UNAVAILABLE")

    class AlignmentVerdict(str, Enum):  # type: ignore[no-redef]
        ALIGNED, VIOLATION, ESCALATE_TO_CURIOUS_S2, ESCALATE_TO_S2B, INTELLIGENCE_UNAVAILABLE = ALIGNMENT_VERDICTS
    def canonical_json_dumps(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    def compute_hmac_signature(payload: Any, key: str | bytes | None = None) -> str:
        raw = os.environ.get("SMARTSCRIPT_DEPOT_HMAC_KEY", "").encode() if key is None else (key if isinstance(key, bytes) else key.encode())
        return hmac.new(raw, payload if isinstance(payload, bytes) else canonical_json_dumps(payload).encode(), hashlib.sha256).hexdigest()
    def verify_hmac_signature(payload: Any, signature: str, key: str | bytes | None = None) -> bool:
        return bool(signature) and hmac.compare_digest(compute_hmac_signature(payload, key=key), signature)
    ConstitutionalVerdictV1 = type("ConstitutionalVerdictV1", (), {"to_dict": lambda self: dict(self.__dict__), "from_dict": classmethod(lambda cls, d: cls(**dict(d))), "__init__": lambda self, verdict="ALIGNED", g8_action="proceed", provenance="s0_deterministic", **kw: self.__dict__.update({"verdict": verdict, "g8_action": g8_action, "provenance": provenance, **kw})})  # type: ignore[misc,assignment]
    DepotSmartScriptRunReceipt = type("DepotSmartScriptRunReceipt", (), {"__init__": lambda self, **kw: self.__dict__.update(kw)})  # type: ignore[misc,assignment]
    DepotSmartScript = type("DepotSmartScript", (), {"name": "unnamed", "version": "0.1.0"})  # type: ignore[misc,assignment]
    ExecContext = type("ExecContext", (), {"__init__": lambda self, inputs=None, bindings=None, trace=None, **kw: self.__dict__.update({"inputs": dict(inputs or {}), "bindings": dict(bindings or {}), "trace": list(trace or []), **kw})})  # type: ignore[misc,assignment]
    SmartScriptFactory = type("SmartScriptFactory", (), {})  # type: ignore[misc,assignment]
    AlgebraicResult = make_dataclass(  # type: ignore[misc,assignment]
        "AlgebraicResult",
        [("value", Any), ("ok", bool, field(default=True)), ("provenance", str, field(default="s0_deterministic")), ("verdict", str, field(default="ALIGNED")), ("evidence_refs", tuple[str, ...], field(default=())), ("cost_usd", float, field(default=0.0)), ("latency_ms", float, field(default=0.0)), ("error", str | None, field(default=None))],
        frozen=True,
    )
    class Comb(Generic[_TIn, _TOut]):  # type: ignore[no-redef]
        def __init__(self, fn: Callable[..., Any], op: str = "comb") -> None:
            self.fn, self.op = fn, op
        def __call__(self, inp: _TIn, ctx: Any = None) -> AlgebraicResult[_TOut]:
            return self.fn(inp, ctx if ctx is not None else ExecContext())
        def __rshift__(self, other: Any) -> Comb[Any, Any]:
            return Pipe(self, other)
        def __or__(self, other: Any) -> Comb[Any, Any]:
            return FanOut(self, other)

    def Pipe(left: Comb[Any, Any], right: Comb[Any, Any]) -> Comb[Any, Any]:  # type: ignore[no-redef]
        def _run(inp: Any, ctx: Any) -> Any:
            lr = left(inp, ctx)
            return lr if (not lr.ok or lr.verdict == "VIOLATION") else ((rr := right(lr.value, ctx)) and AlgebraicResult(rr.value, lr.ok and rr.ok, rr.provenance, rr.verdict, (), 0.0, lr.latency_ms + rr.latency_ms, rr.error))
        return Comb(_run, op=f"pipe({left.op},{right.op})")
    def FanOut(left: Comb[Any, Any], right: Comb[Any, Any]) -> Comb[Any, Any]:  # type: ignore[no-redef]
        return Comb(lambda inp, ctx: ((lr := left(inp, ctx)), (rr := right(inp, ctx))) and AlgebraicResult((lr.value, rr.value), lr.ok and rr.ok, rr.provenance, lr.verdict if not lr.ok else rr.verdict, (), 0.0, max(lr.latency_ms, rr.latency_ms), lr.error or rr.error), op=f"fanout({left.op},{right.op})")

__all__ = [
    "ALIGNMENT_VERDICTS", "AlgebraicResult", "AlignmentVerdict", "Comb", "ConstitutionalVerdictV1",
    "DEPOT_AVAILABLE", "DepotSmartScript", "DepotSmartScriptRunReceipt", "ExecContext", "FanOut",
    "Pipe", "SmartScript", "SmartScriptFactory", "SmartScriptRunReceipt", "VALID_HOOK_STAGES",
    "canonical_json_dumps", "compute_hmac_signature", "verify_hmac_signature",
]
VALID_HOOK_STAGES: frozenset[str] = frozenset({"before_run", "after_run", "before_step", "after_step", "on_capability_gap"})

def _json_safe(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if isinstance(v, Mapping):
        return {str(k): _json_safe(val) for k, val in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        return [_json_safe(i) for i in (sorted(v, key=str) if isinstance(v, (set, frozenset)) else v)]
    return _json_safe(v.to_dict()) if hasattr(v, "to_dict") and callable(v.to_dict) else str(v)

def _compute_receipt_signature(payload: Mapping[str, Any]) -> str:
    safe_payload = _json_safe(payload)
    try:
        from fractalpus.storage_io import sha256_canonical
        return sha256_canonical(safe_payload)
    except Exception:
        return hashlib.sha256(canonical_json_dumps(safe_payload).encode("utf-8")).hexdigest()

def _check_hook_stage(stage: str) -> None:
    if stage not in VALID_HOOK_STAGES:
        raise ValueError(f"Invalid hook stage {stage!r}; expected one of: {', '.join(sorted(VALID_HOOK_STAGES))}")

@dataclass
class SmartScriptRunReceipt:
    """Immutable-shaped receipt emitted by :meth:`SmartScript.execute`."""
    script_name: str
    version: str
    status: str
    outputs: dict[str, Any]
    steps_executed: list[str]
    hooks_fired: list[str]
    telemetry: dict[str, Any]
    signature_sha256: str
    latency_ms: float
    error: str | None = None
    def to_dict(self) -> dict[str, Any]:
        return {
            "script_name": self.script_name, "version": self.version, "status": self.status,
            "outputs": _json_safe(self.outputs), "steps_executed": list(self.steps_executed),
            "hooks_fired": list(self.hooks_fired), "telemetry": _json_safe(self.telemetry),
            "signature_sha256": self.signature_sha256, "latency_ms": float(self.latency_ms), "error": self.error,
        }

class SmartScript(DepotSmartScript, ABC):
    """Base class for composable 3-gear Fractalpus SmartScripts backed by smartscript_depot."""
    name: str = "smartscript"
    version: str = "1.0.0"
    description: str = ""
    default_mixins: tuple[str, ...] = ()
    _global_hooks: dict[str, list[Callable[..., Any]]] = {s: [] for s in sorted(VALID_HOOK_STAGES)}
    @classmethod
    def register_global_hook(cls, stage: str, hook: Callable[..., Any]) -> Callable[..., Any]:
        _check_hook_stage(stage)
        SmartScript._global_hooks.setdefault(stage, []).append(hook)
        return hook
    @classmethod
    def clear_global_hooks(cls, stage: str | None = None) -> None:
        if stage is not None:
            _check_hook_stage(stage)
            SmartScript._global_hooks[stage] = []
            return
        for key in VALID_HOOK_STAGES:
            SmartScript._global_hooks[key] = []
    def __init__(self, *, repo_root: Path | str = ".", engine: Any | None = None, config: Mapping[str, Any] | None = None) -> None:
        self.repo_root, self._engine = Path(repo_root), engine
        self.config, self._active_ctx = (dict(config) if config is not None else {}), None
    @property
    def engine(self) -> Any:
        if self._engine is None:
            from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine
            self._engine = SmartScriptAgenticEngine(repo_root=self.repo_root)
        return self._engine
    def before_run(self, ctx: dict[str, Any]) -> None: return None
    def after_run(self, ctx: dict[str, Any], receipt: SmartScriptRunReceipt) -> None: return None
    def before_step(self, step_id: str, ctx: dict[str, Any]) -> None: return None
    def after_step(self, step_id: str, result: Any, ctx: dict[str, Any]) -> None: return None
    def on_capability_gap(self, capability: str, ctx: Mapping[str, Any]) -> Any: return None
    def _record_hook(self, ctx: dict[str, Any], name: str) -> None:
        ctx.setdefault("hooks_fired", []).append(name)
    def _fire_global_hooks(self, stage: str, *args: Any, ctx: dict[str, Any]) -> None:
        for h in list(SmartScript._global_hooks.get(stage, ())):
            self._record_hook(ctx, f"global:{stage}:{getattr(h, '__name__', type(h).__name__)}")
            h(self, *(ctx,) if stage == "before_run" else (ctx, args[0]) if stage == "after_run" else (*args, ctx))
    def emit_capability_gap(self, capability: str, *, ctx: dict[str, Any] | None = None, details: Mapping[str, Any] | None = None) -> list[Any]:
        active_ctx = self._resolve_ctx(ctx)
        gap_ctx: dict[str, Any] = {**active_ctx, "capability_gap": capability, "gap_details": dict(details or {})}
        active_ctx.setdefault("telemetry", {}).setdefault("capability_gaps", []).append({"capability": capability, "details": dict(details or {})})
        results = [h(self, capability, gap_ctx) for h in list(SmartScript._global_hooks.get("on_capability_gap", ())) if not self._record_hook(active_ctx, f"global:on_capability_gap:{getattr(h, '__name__', type(h).__name__)}")]
        inst = self.on_capability_gap(capability, gap_ctx)
        return results + ([inst] if inst is not None else [])
    def load_doctrine(self) -> dict[str, Any]:
        path = self.repo_root / "docs" / "DOCTRINE.json"
        try:
            parsed = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            return parsed if isinstance(parsed, dict) else {}
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
    def check_alignment(self, state: Mapping[str, Any], *, doctrine: Mapping[str, Any] | None = None, ctx: dict[str, Any] | None = None, step_id: str = "doctrine_alignment_gate") -> str:
        active_ctx, doc = self._resolve_ctx(ctx), (dict(doctrine) if doctrine is not None else self.load_doctrine())
        gen, flat = doc.get("generator_reasoning"), doc.get("known_flattening_modes")
        payload = {"script_name": self.name, "state": dict(state), "generator_reasoning": gen, "known_flattening_modes": flat}
        qs = ({"id": "alignment_verdict", "type": "choice", "options": list(ALIGNMENT_VERDICTS), "prompt": "Evaluate constituent doctrine alignment and check for known flattening modes."},)
        verdict, source = "INTELLIGENCE_UNAVAILABLE", "intelligence_unavailable"
        try:
            from fractalpus.smartscripts.jev_s1_adapter import HOSTED_JEV_MODEL_ID
            dec = self.run_s1(step_id, "doctrine_alignment", payload, questions=qs, model=HOSTED_JEV_MODEL_ID, ctx=active_ctx)
            m, source = isinstance(dec, Mapping), "hosted_jev"
            raw_status, tri = (dec.get("status") if m else getattr(dec, "status", None)), (dec.get("tri_state") if m else getattr(dec, "tri_state", None))
            raw_v = (dec.get("verdict") or dec.get("answer")) if m else getattr(dec, "answer", None)
            raw_v = (raw_v.get("alignment_verdict") or raw_v.get("choice")) if isinstance(raw_v, Mapping) else raw_v
            if raw_status is not None and str(raw_status).strip().lower() != "ok":
                verdict, source = "INTELLIGENCE_UNAVAILABLE", "intelligence_unavailable"
            else:
                verdict = raw_v.upper() if isinstance(raw_v, str) and raw_v.upper() in ALIGNMENT_VERDICTS else ("ALIGNED" if tri == "act" else ("VIOLATION" if tri == "hold" else "ESCALATE_TO_CURIOUS_S2"))
        except Exception:
            verdict, source = "INTELLIGENCE_UNAVAILABLE", "intelligence_unavailable"
        active_ctx.setdefault("telemetry", {})["alignment"] = {"verdict": verdict, "source": source, "has_generator_reasoning": bool(gen), "has_known_flattening_modes": bool(flat)}
        return verdict
    @abstractmethod
    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        """Execute core SmartScript logic. Subclasses must override."""
    def _resolve_ctx(self, ctx: dict[str, Any] | None) -> dict[str, Any]:
        return ctx if ctx is not None else (self._active_ctx if self._active_ctx is not None else {"inputs": {}, "config": dict(self.config), "repo_root": str(self.repo_root), "steps_executed": [], "hooks_fired": [], "telemetry": {"step_latencies_ms": {}, "script_name": self.name, "version": self.version}})
    def _execute_step(self, step_id: str, fn: Callable[[], Any], ctx: dict[str, Any] | None) -> Any:
        active_ctx = self._resolve_ctx(ctx)
        self._fire_global_hooks("before_step", step_id, ctx=active_ctx)
        self.before_step(step_id, active_ctx)
        t0, result = time.perf_counter(), fn()
        active_ctx.setdefault("steps_executed", []).append(step_id)
        active_ctx.setdefault("telemetry", {}).setdefault("step_latencies_ms", {})[step_id] = round((time.perf_counter() - t0) * 1000.0, 3)
        self._fire_global_hooks("after_step", step_id, result, ctx=active_ctx)
        self.after_step(step_id, result, active_ctx)
        return result
    def run_s0(self, step_id: str, fn: Callable[..., Any], *args: Any, ctx: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        return self._execute_step(step_id, lambda: fn(*args, **kwargs), ctx)
    def run_s1(self, step_id: str, pack_name: str, payload: Mapping[str, Any], *, ctx: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        kw = {"caller_scope": f"smartscript.{self.name}.{pack_name}", **kwargs}
        qs = kw.pop("questions", payload.get("questions", ()) if isinstance(payload, Mapping) else ())
        return self._execute_step(step_id, lambda: __import__("fractalpus.smartscripts.jev_s1_adapter", fromlist=["ask_s1_pack"]).ask_s1_pack(state=payload, questions=qs, **kw), ctx)
    def run_s2(self, step_id: str, goal: str, *, context: Mapping[str, Any] | None = None, initial_files: Sequence[str] | None = None, output_schema: Mapping[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> Any:
        return self._execute_step(step_id, lambda: self.engine.run(goal=goal, context=dict(context or {}), initial_files=list(initial_files) if initial_files is not None else None, output_schema=dict(output_schema) if output_schema is not None else None), ctx)
    def as_comb(self) -> Comb[Any, Any]:
        """Adapt this SmartScript into an algebraic :class:`Comb`."""
        def _run_comb(inp: Any, _ctx: Any) -> AlgebraicResult[Any]:
            r = self.execute(dict(inp) if isinstance(inp, Mapping) else {"value": inp})
            raw_v = str((r.telemetry.get("alignment") or {}).get("verdict") or "")
            return AlgebraicResult(r.outputs, r.status == "ok", "s0_deterministic", raw_v if raw_v in ALIGNMENT_VERDICTS else ("ALIGNED" if r.status == "ok" else "VIOLATION"), (), 0.0, r.latency_ms, r.error)
        return Comb(_run_comb, op=f"smartscript:{self.name}")
    def __rshift__(self, other: Any) -> Comb[Any, Any]:
        return Pipe(self.as_comb(), other.as_comb() if isinstance(other, SmartScript) else other)
    def __or__(self, other: Any) -> Comb[Any, Any]:
        return FanOut(self.as_comb(), other.as_comb() if isinstance(other, SmartScript) else other)
    def execute(self, inputs: Mapping[str, Any] | None = None) -> SmartScriptRunReceipt:
        ctx: dict[str, Any] = {"inputs": dict(inputs or {}), "config": dict(self.config), "repo_root": str(self.repo_root), "steps_executed": [], "hooks_fired": [], "telemetry": {"step_latencies_ms": {}, "script_name": self.name, "version": self.version}}
        prev_ctx, self._active_ctx, t0, status, error, outputs = self._active_ctx, ctx, time.perf_counter(), "ok", None, {}
        try:
            self._fire_global_hooks("before_run", ctx=ctx)
            self.before_run(ctx)
            raw = self.run(ctx)
            outputs = {} if raw is None else (raw if isinstance(raw, dict) else {"result": raw})
        except Exception as exc:
            status, error, outputs = "error", f"{type(exc).__name__}: {exc}", {}
        finally:
            receipt = SmartScriptRunReceipt(self.name, self.version, status, outputs, list(ctx.get("steps_executed", [])), list(ctx.get("hooks_fired", [])), dict(ctx.get("telemetry", {})), "", round((time.perf_counter() - t0) * 1000.0, 3), error)
            try:
                self._fire_global_hooks("after_run", receipt, ctx=ctx)
                self.after_run(ctx, receipt)
            finally:
                self._active_ctx = prev_ctx
        if len(ch := list(ctx.get("hooks_fired", []))) >= len(receipt.hooks_fired):
            receipt.hooks_fired = ch
        if len(cs := list(ctx.get("steps_executed", []))) >= len(receipt.steps_executed):
            receipt.steps_executed = cs
        if isinstance(ct := ctx.get("telemetry", {}), dict):
            receipt.telemetry = {**ct, **receipt.telemetry}
        receipt.signature_sha256 = _compute_receipt_signature({k: v for k, v in receipt.to_dict().items() if k != "signature_sha256"})
        return receipt
