"""Core composable SmartScript base class and run receipt contract.

Provides the 3-gear (S0 deterministic / S1 hosted-Jev / S2 agentic engine)
execution lifecycle, cooperative middleware hooks, global hook registry,
optional doctrine grounding, and canonical SHA-256 receipt signing.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import time
from typing import Any

from smartscript_depot.core.base import (
    SmartScript as DepotSmartScript,
    SmartScriptRunReceipt as DepotSmartScriptRunReceipt,
)
from smartscript_depot.core.verdicts import (
    ALIGNMENT_VERDICTS,
    AlignmentVerdict,
    ConstitutionalVerdictV1,
    canonical_json_dumps,
    compute_hmac_signature,
    verify_hmac_signature,
)

__all__ = [
    "ALIGNMENT_VERDICTS",
    "AlignmentVerdict",
    "ConstitutionalVerdictV1",
    "DepotSmartScript",
    "DepotSmartScriptRunReceipt",
    "SmartScript",
    "SmartScriptRunReceipt",
    "VALID_HOOK_STAGES",
    "canonical_json_dumps",
    "compute_hmac_signature",
    "verify_hmac_signature",
]

VALID_HOOK_STAGES: frozenset[str] = frozenset(
    {
        "before_run",
        "after_run",
        "before_step",
        "after_step",
        "on_capability_gap",
    }
)


def _json_safe(value: Any) -> Any:
    """Recursively coerce a value into JSON-serializable Python primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_json_safe(item) for item in sorted(value, key=lambda x: str(x))]
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _json_safe(value.to_dict())
    return str(value)


def _compute_receipt_signature(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 digest of a receipt payload dict."""
    safe_payload = _json_safe(payload)
    try:
        from fractalpus.storage_io import sha256_canonical

        return sha256_canonical(safe_payload)
    except Exception:
        canonical = json.dumps(
            safe_payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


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
        """Return a JSON-serializable dictionary with all receipt fields."""
        return {
            "script_name": self.script_name,
            "version": self.version,
            "status": self.status,
            "outputs": _json_safe(self.outputs),
            "steps_executed": list(self.steps_executed),
            "hooks_fired": list(self.hooks_fired),
            "telemetry": _json_safe(self.telemetry),
            "signature_sha256": self.signature_sha256,
            "latency_ms": float(self.latency_ms),
            "error": self.error,
        }


class SmartScript(ABC):
    """Base class for composable, caller-independent 3-gear Fractalpus SmartScripts.

    Caller independence is foundational: every :class:`SmartScript` executes
    real work end-to-end via :meth:`execute` regardless of caller (human CLI,
    Antigravity, Claude Code, Codex, cron, or another SmartScript) with zero
    dependency on an external orchestrator.

    Subclasses implement :meth:`run` and compose deterministic System-0 calls
    (:meth:`run_s0`), calibrated System-1 Jev packs (:meth:`run_s1`),
    built-in doctrine alignment checks (:meth:`check_alignment`), capability
    gap transmutation (:meth:`emit_capability_gap`), and System-2 agentic
    reasoning (:meth:`run_s2`).
    """

    name: str = "smartscript"
    version: str = "1.0.0"
    description: str = ""
    default_mixins: tuple[str, ...] = ()

    _global_hooks: dict[str, list[Callable[..., Any]]] = {
        stage: [] for stage in sorted(VALID_HOOK_STAGES)
    }

    @classmethod
    def register_global_hook(
        cls,
        stage: str,
        hook: Callable[..., Any],
    ) -> Callable[..., Any]:
        """Register a global lifecycle hook applied to all SmartScript runs."""
        if stage not in VALID_HOOK_STAGES:
            valid = ", ".join(sorted(VALID_HOOK_STAGES))
            raise ValueError(
                f"Invalid hook stage {stage!r}; expected one of: {valid}"
            )
        SmartScript._global_hooks.setdefault(stage, []).append(hook)
        return hook

    @classmethod
    def clear_global_hooks(cls, stage: str | None = None) -> None:
        """Clear global hooks for a single stage or all stages."""
        if stage is not None:
            if stage not in VALID_HOOK_STAGES:
                valid = ", ".join(sorted(VALID_HOOK_STAGES))
                raise ValueError(
                    f"Invalid hook stage {stage!r}; expected one of: {valid}"
                )
            SmartScript._global_hooks[stage] = []
            return
        for key in VALID_HOOK_STAGES:
            SmartScript._global_hooks[key] = []

    def __init__(
        self,
        *,
        repo_root: Path | str = ".",
        engine: Any | None = None,
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.repo_root: Path = Path(repo_root)
        self._engine: Any | None = engine
        self.config: dict[str, Any] = dict(config) if config is not None else {}
        self._active_ctx: dict[str, Any] | None = None

    @property
    def engine(self) -> Any:
        """Lazily instantiate and return the S2 agentic engine."""
        if self._engine is None:
            from fractalpus.smartscripts.agentic_engine import (
                SmartScriptAgenticEngine,
            )

            self._engine = SmartScriptAgenticEngine(repo_root=self.repo_root)
        return self._engine

    def before_run(self, ctx: dict[str, Any]) -> None:
        """Cooperative middleware hook invoked before :meth:`run`."""
        return None

    def after_run(
        self,
        ctx: dict[str, Any],
        receipt: SmartScriptRunReceipt,
    ) -> None:
        """Cooperative middleware hook invoked after :meth:`run`."""
        return None

    def before_step(self, step_id: str, ctx: dict[str, Any]) -> None:
        """Cooperative middleware hook invoked before each gear step."""
        return None

    def after_step(
        self,
        step_id: str,
        result: Any,
        ctx: dict[str, Any],
    ) -> None:
        """Cooperative middleware hook invoked after each gear step."""
        return None

    def on_capability_gap(
        self,
        capability: str,
        ctx: Mapping[str, Any],
    ) -> Any:
        """Cooperative kaizen hook invoked when a SmartScript hits a capability gap.

        Subclasses and mixins can override this to compose or widen missing
        capabilities, use them immediately, and retain gains for future callers.
        """
        return None

    def emit_capability_gap(
        self,
        capability: str,
        *,
        ctx: dict[str, Any] | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> list[Any]:
        """Fire global and instance ``on_capability_gap`` hooks and return results."""
        active_ctx = self._resolve_ctx(ctx)
        gap_ctx: dict[str, Any] = {
            **active_ctx,
            "capability_gap": capability,
            "gap_details": dict(details or {}),
        }
        telemetry = active_ctx.setdefault("telemetry", {})
        gaps = telemetry.setdefault("capability_gaps", [])
        gaps.append({"capability": capability, "details": dict(details or {})})

        results: list[Any] = []
        hooks = list(SmartScript._global_hooks.get("on_capability_gap", ()))
        for hook in hooks:
            hook_name = getattr(hook, "__name__", type(hook).__name__)
            self._record_hook(active_ctx, f"global:on_capability_gap:{hook_name}")
            results.append(hook(self, capability, gap_ctx))

        inst_result = self.on_capability_gap(capability, gap_ctx)
        if inst_result is not None:
            results.append(inst_result)
        return results

    def _record_hook(self, ctx: dict[str, Any], name: str) -> None:
        """Record a fired hook label on the execution context."""
        hooks = ctx.setdefault("hooks_fired", [])
        hooks.append(name)

    def _fire_global_hooks(
        self,
        stage: str,
        *args: Any,
        ctx: dict[str, Any],
    ) -> None:
        """Invoke global hooks registered for ``stage`` in registration order."""
        hooks = list(SmartScript._global_hooks.get(stage, ()))
        for hook in hooks:
            hook_name = getattr(hook, "__name__", type(hook).__name__)
            self._record_hook(ctx, f"global:{stage}:{hook_name}")
            if stage == "before_run":
                hook(self, ctx)
            elif stage == "after_run":
                receipt = args[0]
                hook(self, ctx, receipt)
            elif stage == "before_step":
                step_id = args[0]
                hook(self, step_id, ctx)
            elif stage == "after_step":
                step_id, result = args[0], args[1]
                hook(self, step_id, result, ctx)
            elif stage == "on_capability_gap":
                capability = args[0]
                hook(self, capability, ctx)

    def load_doctrine(self) -> dict[str, Any]:
        """Load ``docs/DOCTRINE.json`` under ``repo_root`` if present and valid."""
        doctrine_path = self.repo_root / "docs" / "DOCTRINE.json"
        if not doctrine_path.is_file():
            return {}
        try:
            parsed = json.loads(doctrine_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def check_alignment(
        self,
        state: Mapping[str, Any],
        *,
        doctrine: Mapping[str, Any] | None = None,
        ctx: dict[str, Any] | None = None,
        step_id: str = "doctrine_alignment_gate",
    ) -> str:
        """Run fast System-1 constituent alignment & anti-flattening check.

        Returns one of the canonical 5-state :data:`ALIGNMENT_VERDICTS`:
        ``"ALIGNED"``, ``"VIOLATION"``, ``"ESCALATE_TO_CURIOUS_S2"``,
        ``"ESCALATE_TO_S2B"``, or ``"INTELLIGENCE_UNAVAILABLE"``. Uses
        ``HOSTED_JEV_MODEL_ID`` via :meth:`run_s1` and emits
        ``"INTELLIGENCE_UNAVAILABLE"`` (never coerced to ``"ALIGNED"``) when
        the hosted API is unavailable or unconfigured.
        """
        active_ctx = self._resolve_ctx(ctx)
        doc = dict(doctrine) if doctrine is not None else self.load_doctrine()
        generator_reasoning = doc.get("generator_reasoning")
        known_flattening_modes = doc.get("known_flattening_modes")
        payload: dict[str, Any] = {
            "script_name": self.name,
            "state": dict(state),
            "generator_reasoning": generator_reasoning,
            "known_flattening_modes": known_flattening_modes,
        }
        questions = (
            {
                "id": "alignment_verdict",
                "type": "choice",
                "options": list(ALIGNMENT_VERDICTS),
                "prompt": (
                    "Evaluate constituent doctrine alignment and check for "
                    "known flattening modes. Return one of: ALIGNED, VIOLATION, "
                    "ESCALATE_TO_CURIOUS_S2, ESCALATE_TO_S2B, INTELLIGENCE_UNAVAILABLE."
                ),
            },
        )
        verdict = "INTELLIGENCE_UNAVAILABLE"
        source = "intelligence_unavailable"
        try:
            from fractalpus.smartscripts.jev_s1_adapter import HOSTED_JEV_MODEL_ID

            decision = self.run_s1(
                step_id,
                "doctrine_alignment",
                payload,
                questions=questions,
                model=HOSTED_JEV_MODEL_ID,
                ctx=active_ctx,
            )
            source = "hosted_jev"
            raw_status: Any = None
            raw_verdict: Any = None
            tri_state: Any = None
            if isinstance(decision, Mapping):
                raw_status = decision.get("status")
                raw_verdict = decision.get("verdict") or decision.get("answer")
                tri_state = decision.get("tri_state")
            else:
                raw_status = getattr(decision, "status", None)
                raw_verdict = getattr(decision, "answer", None)
                tri_state = getattr(decision, "tri_state", None)
            if isinstance(raw_verdict, Mapping):
                raw_verdict = raw_verdict.get("alignment_verdict") or raw_verdict.get("choice")
            if raw_status is not None and str(raw_status).strip().lower() != "ok":
                verdict = "INTELLIGENCE_UNAVAILABLE"
                source = "intelligence_unavailable"
            elif isinstance(raw_verdict, str) and raw_verdict.upper() in ALIGNMENT_VERDICTS:
                verdict = raw_verdict.upper()
            elif tri_state == "act":
                verdict = "ALIGNED"
            elif tri_state == "hold":
                verdict = "VIOLATION"
            else:
                verdict = "ESCALATE_TO_CURIOUS_S2"
        except Exception:
            verdict = "INTELLIGENCE_UNAVAILABLE"
            source = "intelligence_unavailable"

        telemetry = active_ctx.setdefault("telemetry", {})
        telemetry["alignment"] = {
            "verdict": verdict,
            "source": source,
            "has_generator_reasoning": bool(generator_reasoning),
            "has_known_flattening_modes": bool(known_flattening_modes),
        }
        return verdict

    @abstractmethod
    def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
        """Execute core SmartScript logic. Subclasses must override."""
        raise NotImplementedError("Subclasses must implement run(ctx)")

    def _resolve_ctx(self, ctx: dict[str, Any] | None) -> dict[str, Any]:
        """Return explicit ``ctx``, active execution context, or a fresh dict."""
        if ctx is not None:
            return ctx
        if self._active_ctx is not None:
            return self._active_ctx
        return {
            "inputs": {},
            "config": dict(self.config),
            "repo_root": str(self.repo_root),
            "steps_executed": [],
            "hooks_fired": [],
            "telemetry": {
                "step_latencies_ms": {},
                "script_name": self.name,
                "version": self.version,
            },
        }

    def _execute_step(
        self,
        step_id: str,
        fn: Callable[[], Any],
        ctx: dict[str, Any] | None,
    ) -> Any:
        """Wrap a step with hooks, step tracking, and latency telemetry."""
        active_ctx = self._resolve_ctx(ctx)
        self._fire_global_hooks("before_step", step_id, ctx=active_ctx)
        self.before_step(step_id, active_ctx)
        t0 = time.perf_counter()
        result = fn()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        active_ctx.setdefault("steps_executed", []).append(step_id)
        telemetry = active_ctx.setdefault("telemetry", {})
        step_latencies = telemetry.setdefault("step_latencies_ms", {})
        step_latencies[step_id] = round(elapsed_ms, 3)
        self._fire_global_hooks("after_step", step_id, result, ctx=active_ctx)
        self.after_step(step_id, result, active_ctx)
        return result

    def run_s0(
        self,
        step_id: str,
        fn: Callable[..., Any],
        *args: Any,
        ctx: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute a deterministic System-0 callable step."""
        return self._execute_step(step_id, lambda: fn(*args, **kwargs), ctx)

    def run_s1(
        self,
        step_id: str,
        pack_name: str,
        payload: Mapping[str, Any],
        *,
        ctx: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Execute a calibrated System-1 Jev pack step via ``ask_s1_pack``."""
        call_kwargs = dict(kwargs)
        call_kwargs.setdefault(
            "caller_scope", f"smartscript.{self.name}.{pack_name}"
        )
        questions = call_kwargs.pop("questions", None)
        if questions is None:
            if isinstance(payload, Mapping) and "questions" in payload:
                questions = payload["questions"]
            else:
                questions = ()

        def _invoke() -> Any:
            from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

            return ask_s1_pack(
                state=payload,
                questions=questions,
                **call_kwargs,
            )

        return self._execute_step(step_id, _invoke, ctx)

    def run_s2(
        self,
        step_id: str,
        goal: str,
        *,
        context: Mapping[str, Any] | None = None,
        initial_files: Sequence[str] | None = None,
        output_schema: Mapping[str, Any] | None = None,
        ctx: dict[str, Any] | None = None,
    ) -> Any:
        """Execute a System-2 agentic reasoning step via ``self.engine``."""

        def _invoke() -> Any:
            return self.engine.run(
                goal=goal,
                context=dict(context or {}),
                initial_files=(
                    list(initial_files) if initial_files is not None else None
                ),
                output_schema=(
                    dict(output_schema) if output_schema is not None else None
                ),
            )

        return self._execute_step(step_id, _invoke, ctx)

    def execute(
        self,
        inputs: Mapping[str, Any] | None = None,
    ) -> SmartScriptRunReceipt:
        """Run the full SmartScript lifecycle and return a signed receipt."""
        ctx: dict[str, Any] = {
            "inputs": dict(inputs or {}),
            "config": dict(self.config),
            "repo_root": str(self.repo_root),
            "steps_executed": [],
            "hooks_fired": [],
            "telemetry": {
                "step_latencies_ms": {},
                "script_name": self.name,
                "version": self.version,
            },
        }

        prev_ctx = self._active_ctx
        self._active_ctx = ctx
        t0 = time.perf_counter()
        status = "ok"
        error: str | None = None
        outputs: dict[str, Any] = {}

        try:
            self._fire_global_hooks("before_run", ctx=ctx)
            self.before_run(ctx)
            raw_outputs = self.run(ctx)
            if raw_outputs is None:
                outputs = {}
            elif isinstance(raw_outputs, dict):
                outputs = raw_outputs
            else:
                outputs = {"result": raw_outputs}
        except Exception as exc:
            status = "error"
            error = f"{type(exc).__name__}: {exc}"
            outputs = {}
        finally:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            receipt = SmartScriptRunReceipt(
                script_name=self.name,
                version=self.version,
                status=status,
                outputs=outputs,
                steps_executed=list(ctx.get("steps_executed", [])),
                hooks_fired=list(ctx.get("hooks_fired", [])),
                telemetry=dict(ctx.get("telemetry", {})),
                signature_sha256="",
                latency_ms=round(elapsed_ms, 3),
                error=error,
            )
            try:
                self._fire_global_hooks("after_run", receipt, ctx=ctx)
                self.after_run(ctx, receipt)
            finally:
                self._active_ctx = prev_ctx

        # Sync context mutations while preserving mutations made directly on receipt
        ctx_hooks = list(ctx.get("hooks_fired", []))
        if len(ctx_hooks) >= len(receipt.hooks_fired):
            receipt.hooks_fired = ctx_hooks
        ctx_steps = list(ctx.get("steps_executed", []))
        if len(ctx_steps) >= len(receipt.steps_executed):
            receipt.steps_executed = ctx_steps
        ctx_telemetry = ctx.get("telemetry", {})
        if isinstance(ctx_telemetry, dict):
            merged_telemetry = dict(ctx_telemetry)
            merged_telemetry.update(receipt.telemetry)
            receipt.telemetry = merged_telemetry

        unsigned = receipt.to_dict()
        unsigned.pop("signature_sha256", None)
        receipt.signature_sha256 = _compute_receipt_signature(unsigned)
        return receipt
