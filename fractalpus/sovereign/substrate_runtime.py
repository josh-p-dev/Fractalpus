"""Sovereign Harness-Agnostic Executive Runtime & Circuit-Breaker Failover.

Pure Python 3.10+ stdlib with lazy integration to `HyperSquadRunner` for
OpenRouter `:floor` price-sorted S2 execution. Zero invented worker,
concurrency, `max_tokens`, or USD budget caps.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import time
from typing import Any, Literal, Protocol, runtime_checkable

from fractalpus.sovereign.harness_adapter import (
    AntigravityHarnessAdapter,
    ClaudeCodeHarnessAdapter,
    CodexCliHarnessAdapter,
    DEFAULT_MISSION_REL_PATH,
    ExecutiveDispatchReceipt,
    ExecutiveDispatchRequest,
    SovereignStandaloneAdapter,
)
from fractalpus.sovereign.harness_telemetry import (
    HarnessTelemetryEvent,
    HarnessTelemetryLogger,
    utc_now_iso,
)

CircuitStateName = Literal["closed", "open", "half_open"]

DEFAULT_CODEX_MODEL = "gpt-6.3-astra"
DEFAULT_OPENROUTER_FLOOR_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
DEFAULT_OPENROUTER_KEY_FILE = Path.home() / ".config" / "fractalpus" / "openrouter_api_key"

DEFAULT_SUBSTRATE_ORDER: tuple[str, ...] = (
    "antigravity_bus",
    "codex_cli",
    "claude_code",
    "openrouter_floor",
    "sovereign_standalone",
)


@dataclass(frozen=True, slots=True)
class SubstrateHealth:
    """Health probe snapshot for a single executive substrate."""

    substrate_id: str
    healthy: bool
    latency_ms: float
    reason: str
    checked_at_utc: str
    circuit_state: CircuitStateName = "closed"
    consecutive_failures: int = 0
    retry_after_seconds: float | None = None
    pricing_tier: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "substrate_id": self.substrate_id,
            "healthy": bool(self.healthy),
            "latency_ms": float(self.latency_ms),
            "reason": self.reason,
            "checked_at_utc": self.checked_at_utc,
            "circuit_state": self.circuit_state,
            "consecutive_failures": int(self.consecutive_failures),
            "retry_after_seconds": self.retry_after_seconds,
            "pricing_tier": self.pricing_tier,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class SubstrateExecutionResult:
    """Normalized execution result with failover provenance."""

    ok: bool
    substrate_id: str
    attempted_substrates: tuple[str, ...]
    failover_events: tuple[dict[str, Any], ...]
    dispatch_receipt: ExecutiveDispatchReceipt | None
    output: dict[str, Any]
    latency_ms: float
    error: str = ""
    status_code: int | None = None
    retry_after_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "substrate_id": self.substrate_id,
            "attempted_substrates": list(self.attempted_substrates),
            "failover_events": [dict(ev) for ev in self.failover_events],
            "dispatch_receipt": (
                self.dispatch_receipt.to_dict()
                if self.dispatch_receipt is not None
                else None
            ),
            "output": dict(self.output),
            "latency_ms": float(self.latency_ms),
            "error": self.error,
            "status_code": self.status_code,
            "retry_after_seconds": self.retry_after_seconds,
        }


@runtime_checkable
class SubstrateRuntimeAdapter(Protocol):
    """Protocol implemented by every executable sovereign substrate adapter."""

    substrate_id: str
    display_name: str
    pricing_tier: str

    def probe_health(
        self,
        *,
        repo_root: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 2.0,
    ) -> SubstrateHealth:
        """Probe whether this substrate is reachable and ready."""
        ...

    def execute(
        self,
        request: ExecutiveDispatchRequest,
        *,
        dry_run: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> SubstrateExecutionResult:
        """Execute (or dry-run plan) an executive dispatch request."""
        ...


ProberFn = Callable[[Path | None, Mapping[str, str], float], tuple[bool, str, Mapping[str, Any]]]
ExecutorFn = Callable[
    [ExecutiveDispatchRequest, ExecutiveDispatchReceipt, bool, Mapping[str, str]],
    SubstrateExecutionResult,
]


def _elapsed_ms(start_ns: int) -> float:
    return round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 3)


class _BaseSubstrateAdapter:
    """Shared scaffolding for concrete substrate adapters."""

    substrate_id: str = ""
    display_name: str = ""
    pricing_tier: str = ""

    def __init__(
        self,
        *,
        prober: ProberFn | None = None,
        executor: ExecutorFn | None = None,
    ) -> None:
        self._prober = prober
        self._executor = executor

    def _default_probe(
        self,
        repo_root: Path | None,
        env: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[bool, str, Mapping[str, Any]]:
        return False, f"probe_unconfigured:{self.substrate_id}", {}

    def _build_receipt(self, request: ExecutiveDispatchRequest) -> ExecutiveDispatchReceipt:
        return ExecutiveDispatchReceipt(
            harness_id=self.substrate_id,
            transport=self.substrate_id,
            argv=("fractalpus", "sovereign", "exec", "--role", request.role),
            env_overrides={
                "FRACTALPUS_EXECUTIVE_HARNESS": self.substrate_id,
                "FRACTALPUS_GOAL_MODE": "1" if request.goal_mode else "0",
            },
            mission_handoff_path=str(Path(request.repo_root) / DEFAULT_MISSION_REL_PATH),
            notes=f"Default dispatch receipt for {self.substrate_id}.",
        )

    def _default_execute(
        self,
        request: ExecutiveDispatchRequest,
        receipt: ExecutiveDispatchReceipt,
        dry_run: bool,
        env: Mapping[str, str],
    ) -> SubstrateExecutionResult:
        start_ns = time.perf_counter_ns()
        return SubstrateExecutionResult(
            ok=True,
            substrate_id=self.substrate_id,
            attempted_substrates=(self.substrate_id,),
            failover_events=(),
            dispatch_receipt=receipt,
            output={
                "mode": "dry_run" if dry_run else "planned_dispatch",
                "transport": receipt.transport,
                "argv": list(receipt.argv),
                "pricing_tier": self.pricing_tier,
            },
            latency_ms=_elapsed_ms(start_ns),
        )

    def probe_health(
        self,
        *,
        repo_root: Path | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s: float = 2.0,
    ) -> SubstrateHealth:
        effective_env = env if env is not None else os.environ
        start_ns = time.perf_counter_ns()
        try:
            if self._prober is not None:
                healthy, reason, meta = self._prober(repo_root, effective_env, timeout_s)
            else:
                healthy, reason, meta = self._default_probe(repo_root, effective_env, timeout_s)
        except Exception as exc:  # pragma: no cover - defensive boundary
            healthy = False
            reason = f"probe_exception: {exc}"
            meta = {}
        return SubstrateHealth(
            substrate_id=self.substrate_id,
            healthy=bool(healthy),
            latency_ms=_elapsed_ms(start_ns),
            reason=str(reason),
            checked_at_utc=utc_now_iso(),
            pricing_tier=self.pricing_tier,
            metadata=dict(meta),
        )

    def execute(
        self,
        request: ExecutiveDispatchRequest,
        *,
        dry_run: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> SubstrateExecutionResult:
        effective_env = env if env is not None else os.environ
        receipt = self._build_receipt(request)
        if self._executor is not None:
            return self._executor(request, receipt, dry_run, effective_env)
        return self._default_execute(request, receipt, dry_run, effective_env)


class AntigravityBusSubstrate(_BaseSubstrateAdapter):
    """Subscription zero-marginal substrate wrapping `AntigravityHarnessAdapter`."""

    substrate_id: str = "antigravity_bus"
    display_name: str = "Antigravity Bus"
    pricing_tier: str = "subscription_zero_marginal"

    def __init__(
        self,
        *,
        prober: ProberFn | None = None,
        executor: ExecutorFn | None = None,
    ) -> None:
        super().__init__(prober=prober, executor=executor)
        self._harness = AntigravityHarnessAdapter()

    def _default_probe(
        self,
        repo_root: Path | None,
        env: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[bool, str, Mapping[str, Any]]:
        detected = self._harness.detect(env=env, repo_root=repo_root)
        bus_reachable = detected or bool(shutil.which("fractalpus"))
        reason = "antigravity_env_detected" if detected else (
            "fractalpus_cli_available" if bus_reachable else "antigravity_bus_unavailable"
        )
        return bus_reachable, reason, {"detected_env": detected}

    def _build_receipt(self, request: ExecutiveDispatchRequest) -> ExecutiveDispatchReceipt:
        return self._harness.build_dispatch(request)


class CodexCliSubstrate(_BaseSubstrateAdapter):
    """Subscription zero-marginal substrate wrapping `CodexCliHarnessAdapter`."""

    substrate_id: str = "codex_cli"
    display_name: str = "Codex CLI"
    pricing_tier: str = "subscription_zero_marginal"

    def __init__(
        self,
        *,
        default_model: str = DEFAULT_CODEX_MODEL,
        prober: ProberFn | None = None,
        executor: ExecutorFn | None = None,
    ) -> None:
        super().__init__(prober=prober, executor=executor)
        self._harness = CodexCliHarnessAdapter()
        self.default_model = default_model

    def _default_probe(
        self,
        repo_root: Path | None,
        env: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[bool, str, Mapping[str, Any]]:
        codex_bin = shutil.which("codex")
        detected = self._harness.detect(env=env, repo_root=repo_root)
        healthy = bool(codex_bin) or detected
        reason = "codex_cli_available" if healthy else "codex_cli_not_found"
        return healthy, reason, {"binary_found": bool(codex_bin), "detected_env": detected}

    def _build_receipt(self, request: ExecutiveDispatchRequest) -> ExecutiveDispatchReceipt:
        effective_request = request
        if not request.model_hint and self.default_model:
            effective_request = ExecutiveDispatchRequest(
                role=request.role,
                prompt=request.prompt,
                repo_root=request.repo_root,
                worktree_path=request.worktree_path,
                model_hint=self.default_model,
                goal_mode=request.goal_mode,
                metadata=request.metadata,
            )
        return self._harness.build_dispatch(effective_request)


class OpenRouterFloorSubstrate(_BaseSubstrateAdapter):
    """OpenRouter `:floor` price-sorted S2 substrate with ZERO invented caps."""

    substrate_id: str = "openrouter_floor"
    display_name: str = "OpenRouter Floor S2"
    pricing_tier: str = "openrouter_floor_s2"

    def __init__(
        self,
        *,
        default_model: str = DEFAULT_OPENROUTER_FLOOR_MODEL,
        provider_sort: str = "price",
        key_file: Path | None = None,
        prober: ProberFn | None = None,
        executor: ExecutorFn | None = None,
    ) -> None:
        super().__init__(prober=prober, executor=executor)
        self.default_model = default_model
        self.provider_sort = provider_sort
        self._key_file = Path(key_file) if key_file is not None else DEFAULT_OPENROUTER_KEY_FILE

    def _has_openrouter_key(self, env: Mapping[str, str]) -> tuple[bool, str]:
        if (env.get("OPENROUTER_API_KEY") or "").strip():
            return True, "env_var_present"
        if self._key_file.is_file() and self._key_file.stat().st_size > 0:
            return True, "key_file_present"
        return False, "openrouter_key_missing"

    def _default_probe(
        self,
        repo_root: Path | None,
        env: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[bool, str, Mapping[str, Any]]:
        has_key, source = self._has_openrouter_key(env)
        return (
            has_key,
            source,
            {
                "model": self.default_model,
                "provider_sort": self.provider_sort,
                "uncapped": True,
            },
        )

    def _build_receipt(self, request: ExecutiveDispatchRequest) -> ExecutiveDispatchReceipt:
        model = request.model_hint or self.default_model
        argv: list[str] = [
            "fractalpus",
            "sovereign",
            "openrouter-exec",
            "--model",
            model,
            "--provider-sort",
            self.provider_sort,
            "--role",
            request.role,
        ]
        if request.worktree_path:
            argv.extend(["--worktree", request.worktree_path])
        return ExecutiveDispatchReceipt(
            harness_id=self.substrate_id,
            transport="openrouter_floor_http",
            argv=tuple(argv),
            env_overrides={
                "FRACTALPUS_EXECUTIVE_HARNESS": self.substrate_id,
                "FRACTALPUS_OPENROUTER_PROVIDER_SORT": self.provider_sort,
                "FRACTALPUS_GOAL_MODE": "1" if request.goal_mode else "0",
            },
            mission_handoff_path=str(Path(request.repo_root) / DEFAULT_MISSION_REL_PATH),
            notes="Routes S2 via OpenRouter :floor with provider.sort='price' and zero invented caps.",
        )

    def _default_execute(
        self,
        request: ExecutiveDispatchRequest,
        receipt: ExecutiveDispatchReceipt,
        dry_run: bool,
        env: Mapping[str, str],
    ) -> SubstrateExecutionResult:
        start_ns = time.perf_counter_ns()
        if not dry_run:
            # Lazy import keeps module import fast while verifying HyperSquadRunner bridge exists.
            from fractalpus.sovereign.hyper_squad_runner import HyperSquadRunner

            runner_cls_name = HyperSquadRunner.__name__
        else:
            runner_cls_name = "HyperSquadRunner(lazy)"
        return SubstrateExecutionResult(
            ok=True,
            substrate_id=self.substrate_id,
            attempted_substrates=(self.substrate_id,),
            failover_events=(),
            dispatch_receipt=receipt,
            output={
                "mode": "dry_run" if dry_run else "openrouter_floor_ready",
                "model": request.model_hint or self.default_model,
                "provider_sort": self.provider_sort,
                "runner_bridge": runner_cls_name,
                "pricing_tier": self.pricing_tier,
            },
            latency_ms=_elapsed_ms(start_ns),
        )


class ClaudeCodeSubstrate(_BaseSubstrateAdapter):
    """Subscription zero-marginal substrate wrapping `ClaudeCodeHarnessAdapter`."""

    substrate_id: str = "claude_code"
    display_name: str = "Claude Code"
    pricing_tier: str = "subscription_zero_marginal"

    def __init__(
        self,
        *,
        prober: ProberFn | None = None,
        executor: ExecutorFn | None = None,
    ) -> None:
        super().__init__(prober=prober, executor=executor)
        self._harness = ClaudeCodeHarnessAdapter()

    def _default_probe(
        self,
        repo_root: Path | None,
        env: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[bool, str, Mapping[str, Any]]:
        claude_bin = shutil.which("claude")
        detected = self._harness.detect(env=env, repo_root=repo_root)
        healthy = bool(claude_bin) or detected
        reason = "claude_code_available" if healthy else "claude_code_not_found"
        return healthy, reason, {"binary_found": bool(claude_bin), "detected_env": detected}

    def _build_receipt(self, request: ExecutiveDispatchRequest) -> ExecutiveDispatchReceipt:
        return self._harness.build_dispatch(request)


class SovereignStandaloneSubstrate(_BaseSubstrateAdapter):
    """Always-healthy local standalone fallback wrapping `SovereignStandaloneAdapter`."""

    substrate_id: str = "sovereign_standalone"
    display_name: str = "Sovereign Standalone CLI"
    pricing_tier: str = "local_standalone"

    def __init__(
        self,
        *,
        prober: ProberFn | None = None,
        executor: ExecutorFn | None = None,
    ) -> None:
        super().__init__(prober=prober, executor=executor)
        self._harness = SovereignStandaloneAdapter()

    def _default_probe(
        self,
        repo_root: Path | None,
        env: Mapping[str, str],
        timeout_s: float,
    ) -> tuple[bool, str, Mapping[str, Any]]:
        return True, "local_standalone_always_ready", {"local_fallback": True}

    def _build_receipt(self, request: ExecutiveDispatchRequest) -> ExecutiveDispatchReceipt:
        return self._harness.build_dispatch(request)


@dataclass(frozen=True, slots=True)
class CircuitBreakerPolicy:
    """Configuration for per-substrate circuit-breaker transitions."""

    failure_threshold: int = 2
    cooldown_seconds: float = 30.0
    trip_on_429: bool = True

    def __post_init__(self) -> None:
        if self.failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if self.cooldown_seconds < 0.0:
            raise ValueError("cooldown_seconds must be >= 0.0")


@dataclass
class CircuitBreakerState:
    """Mutable per-substrate circuit breaker state with injectable monotonic clock."""

    substrate_id: str
    policy: CircuitBreakerPolicy = field(default_factory=CircuitBreakerPolicy)
    state: CircuitStateName = "closed"
    consecutive_failures: int = 0
    opened_at_monotonic: float | None = None
    cooldown_seconds: float = 0.0
    last_reason: str = ""
    last_status_code: int | None = None
    last_retry_after_seconds: float | None = None

    def evaluate_state(self, now: float) -> CircuitStateName:
        """Advance `open` -> `half_open` if cooldown has elapsed."""
        if self.state == "open" and self.opened_at_monotonic is not None:
            if (now - self.opened_at_monotonic) >= self.cooldown_seconds:
                self.state = "half_open"
        return self.state

    def is_available(self, now: float) -> bool:
        """Return True if a request may be attempted (closed or half_open)."""
        current = self.evaluate_state(now)
        return current in ("closed", "half_open")

    def record_success(self) -> tuple[CircuitStateName, CircuitStateName]:
        prev = self.state
        self.state = "closed"
        self.consecutive_failures = 0
        self.opened_at_monotonic = None
        self.cooldown_seconds = 0.0
        self.last_reason = ""
        self.last_status_code = None
        self.last_retry_after_seconds = None
        return prev, self.state

    def record_failure(
        self,
        now: float,
        reason: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> tuple[CircuitStateName, CircuitStateName]:
        prev = self.state
        self.consecutive_failures += 1
        self.last_reason = reason
        self.last_status_code = status_code
        self.last_retry_after_seconds = retry_after_seconds

        should_open = (
            prev == "half_open"
            or (self.policy.trip_on_429 and status_code == 429)
            or self.consecutive_failures >= self.policy.failure_threshold
        )
        if should_open:
            effective_cooldown = self.policy.cooldown_seconds
            if retry_after_seconds is not None and retry_after_seconds >= 0.0:
                effective_cooldown = float(retry_after_seconds)
            self.state = "open"
            self.opened_at_monotonic = now
            self.cooldown_seconds = effective_cooldown
        return prev, self.state

    def to_dict(self, now: float) -> dict[str, Any]:
        current = self.evaluate_state(now)
        remaining = 0.0
        if current == "open" and self.opened_at_monotonic is not None:
            remaining = max(0.0, round(self.cooldown_seconds - (now - self.opened_at_monotonic), 3))
        return {
            "substrate_id": self.substrate_id,
            "state": current,
            "consecutive_failures": self.consecutive_failures,
            "cooldown_remaining_seconds": remaining,
            "last_reason": self.last_reason,
            "last_status_code": self.last_status_code,
            "last_retry_after_seconds": self.last_retry_after_seconds,
        }


class SovereignExecutiveRuntime:
    """Harness-agnostic executive runtime with circuit-breaker failover."""

    def __init__(
        self,
        *,
        adapters: Sequence[SubstrateRuntimeAdapter] = (),
        policy: CircuitBreakerPolicy | None = None,
        telemetry: HarnessTelemetryLogger | None = None,
        repo_root: Path | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._adapters: dict[str, SubstrateRuntimeAdapter] = {}
        self._breakers: dict[str, CircuitBreakerState] = {}
        self._policy = policy or CircuitBreakerPolicy()
        self._repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self._telemetry = telemetry or HarnessTelemetryLogger(repo_root=self._repo_root)
        self._clock: Callable[[], float] = clock or time.monotonic
        for adapter in adapters:
            self.register_adapter(adapter)

    @property
    def telemetry(self) -> HarnessTelemetryLogger:
        return self._telemetry

    @classmethod
    def default_runtime(
        cls,
        *,
        repo_root: Path | None = None,
        telemetry_path: Path | None = None,
        policy: CircuitBreakerPolicy | None = None,
        clock: Callable[[], float] | None = None,
    ) -> SovereignExecutiveRuntime:
        """Create a runtime pre-registered with all 5 built-in sovereign substrates."""
        root = Path(repo_root) if repo_root is not None else Path.cwd()
        telemetry = HarnessTelemetryLogger(path=telemetry_path, repo_root=root)
        return cls(
            adapters=(
                AntigravityBusSubstrate(),
                CodexCliSubstrate(),
                ClaudeCodeSubstrate(),
                OpenRouterFloorSubstrate(),
                SovereignStandaloneSubstrate(),
            ),
            policy=policy,
            telemetry=telemetry,
            repo_root=root,
            clock=clock,
        )

    def register_adapter(self, adapter: SubstrateRuntimeAdapter) -> None:
        if not isinstance(adapter, SubstrateRuntimeAdapter):
            raise TypeError(f"{adapter!r} does not implement SubstrateRuntimeAdapter")
        self._adapters[adapter.substrate_id] = adapter
        self._breakers.setdefault(
            adapter.substrate_id,
            CircuitBreakerState(substrate_id=adapter.substrate_id, policy=self._policy),
        )

    def get_adapter(self, substrate_id: str) -> SubstrateRuntimeAdapter:
        key = substrate_id.strip()
        if key not in self._adapters:
            valid = ", ".join(sorted(self._adapters))
            raise KeyError(f"Unknown substrate_id {substrate_id!r}; registered: {valid}")
        return self._adapters[key]

    def list_adapters(self) -> tuple[SubstrateRuntimeAdapter, ...]:
        return tuple(self._adapters.values())

    def get_circuit_state(self, substrate_id: str) -> CircuitStateName:
        breaker = self._breakers[substrate_id]
        prev = breaker.state
        current = breaker.evaluate_state(self._clock())
        if prev == "open" and current == "half_open":
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="circuit_half_open",
                    substrate_id=substrate_id,
                    timestamp_utc=utc_now_iso(),
                    latency_ms=0.0,
                    ok=True,
                    reason="cooldown_elapsed",
                )
            )
        return current

    def probe_all(
        self,
        *,
        repo_root: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, SubstrateHealth]:
        """Probe all registered substrates and record telemetry."""
        root = Path(repo_root) if repo_root is not None else self._repo_root
        results: dict[str, SubstrateHealth] = {}
        for substrate_id, adapter in self._adapters.items():
            raw_health = adapter.probe_health(repo_root=root, env=env)
            breaker = self._breakers[substrate_id]
            c_state = self.get_circuit_state(substrate_id)
            enriched = SubstrateHealth(
                substrate_id=raw_health.substrate_id,
                healthy=raw_health.healthy and c_state != "open",
                latency_ms=raw_health.latency_ms,
                reason=raw_health.reason,
                checked_at_utc=raw_health.checked_at_utc,
                circuit_state=c_state,
                consecutive_failures=breaker.consecutive_failures,
                retry_after_seconds=breaker.last_retry_after_seconds,
                pricing_tier=raw_health.pricing_tier,
                metadata=raw_health.metadata,
            )
            results[substrate_id] = enriched
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="probe",
                    substrate_id=substrate_id,
                    timestamp_utc=enriched.checked_at_utc,
                    latency_ms=enriched.latency_ms,
                    ok=enriched.healthy,
                    reason=enriched.reason,
                    metadata={"circuit_state": c_state, "pricing_tier": enriched.pricing_tier},
                )
            )
        return results

    def record_failure(
        self,
        substrate_id: str,
        reason: str,
        *,
        status_code: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> CircuitStateName:
        breaker = self._breakers[substrate_id]
        prev, current = breaker.record_failure(
            self._clock(),
            reason,
            status_code=status_code,
            retry_after_seconds=retry_after_seconds,
        )
        if current == "open" and prev != "open":
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="circuit_open",
                    substrate_id=substrate_id,
                    timestamp_utc=utc_now_iso(),
                    latency_ms=0.0,
                    ok=False,
                    reason=reason,
                    metadata={
                        "status_code": status_code,
                        "retry_after_seconds": retry_after_seconds,
                        "consecutive_failures": breaker.consecutive_failures,
                    },
                )
            )
        return current

    def record_success(self, substrate_id: str, latency_ms: float = 0.0) -> CircuitStateName:
        breaker = self._breakers[substrate_id]
        prev, current = breaker.record_success()
        if prev in ("open", "half_open") and current == "closed":
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="circuit_closed",
                    substrate_id=substrate_id,
                    timestamp_utc=utc_now_iso(),
                    latency_ms=float(latency_ms),
                    ok=True,
                    reason="recovered_from_" + prev,
                )
            )
        return current

    def _resolve_order(self, preferred_order: Sequence[str] | None) -> list[str]:
        if preferred_order is not None:
            return [sid for sid in preferred_order if sid in self._adapters]
        ordered = [sid for sid in DEFAULT_SUBSTRATE_ORDER if sid in self._adapters]
        for sid in self._adapters:
            if sid not in ordered:
                ordered.append(sid)
        return ordered

    def dispatch_with_failover(
        self,
        request: ExecutiveDispatchRequest,
        *,
        preferred_order: Sequence[str] | None = None,
        dry_run: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> SubstrateExecutionResult:
        """Execute request with zero-downtime circuit-breaker failover."""
        start_ns = time.perf_counter_ns()
        order = self._resolve_order(preferred_order)
        attempted: list[str] = []
        failover_events: list[dict[str, Any]] = []
        last_error = "no substrates available"
        last_status_code: int | None = None
        last_retry_after: float | None = None

        for idx, substrate_id in enumerate(order):
            c_state = self.get_circuit_state(substrate_id)
            if c_state == "open":
                ev = {
                    "from_substrate": substrate_id,
                    "reason": "circuit_open_skipped",
                    "circuit_state": c_state,
                }
                failover_events.append(ev)
                self._telemetry.record(
                    HarnessTelemetryEvent(
                        event_type="failover",
                        substrate_id=substrate_id,
                        timestamp_utc=utc_now_iso(),
                        latency_ms=0.0,
                        ok=False,
                        reason="circuit_open_skipped",
                        metadata=ev,
                    )
                )
                continue

            adapter = self._adapters[substrate_id]
            attempted.append(substrate_id)
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="dispatch_attempt",
                    substrate_id=substrate_id,
                    timestamp_utc=utc_now_iso(),
                    latency_ms=0.0,
                    ok=True,
                    reason=f"attempt_{len(attempted)}",
                    metadata={"circuit_state": c_state, "dry_run": dry_run},
                )
            )

            try:
                res = adapter.execute(request, dry_run=dry_run, env=env)
            except Exception as exc:
                res = SubstrateExecutionResult(
                    ok=False,
                    substrate_id=substrate_id,
                    attempted_substrates=(substrate_id,),
                    failover_events=(),
                    dispatch_receipt=None,
                    output={},
                    latency_ms=0.0,
                    error=str(exc),
                )

            if res.ok:
                self.record_success(substrate_id, latency_ms=res.latency_ms)
                self._telemetry.record(
                    HarnessTelemetryEvent(
                        event_type="dispatch_success",
                        substrate_id=substrate_id,
                        timestamp_utc=utc_now_iso(),
                        latency_ms=res.latency_ms,
                        ok=True,
                        reason="ok",
                        metadata={"attempted_count": len(attempted)},
                    )
                )
                return SubstrateExecutionResult(
                    ok=True,
                    substrate_id=substrate_id,
                    attempted_substrates=tuple(attempted),
                    failover_events=tuple(failover_events),
                    dispatch_receipt=res.dispatch_receipt,
                    output=dict(res.output),
                    latency_ms=_elapsed_ms(start_ns),
                    error="",
                    status_code=res.status_code,
                    retry_after_seconds=res.retry_after_seconds,
                )

            last_error = res.error or f"substrate {substrate_id} failed"
            last_status_code = res.status_code
            last_retry_after = res.retry_after_seconds
            new_state = self.record_failure(
                substrate_id,
                last_error,
                status_code=res.status_code,
                retry_after_seconds=res.retry_after_seconds,
            )
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="dispatch_failure",
                    substrate_id=substrate_id,
                    timestamp_utc=utc_now_iso(),
                    latency_ms=res.latency_ms,
                    ok=False,
                    reason=last_error,
                    metadata={
                        "status_code": res.status_code,
                        "retry_after_seconds": res.retry_after_seconds,
                        "circuit_state": new_state,
                    },
                )
            )
            next_substrate = order[idx + 1] if (idx + 1) < len(order) else None
            fev = {
                "from_substrate": substrate_id,
                "to_substrate": next_substrate,
                "reason": last_error,
                "status_code": res.status_code,
                "retry_after_seconds": res.retry_after_seconds,
                "circuit_state": new_state,
            }
            failover_events.append(fev)
            self._telemetry.record(
                HarnessTelemetryEvent(
                    event_type="failover",
                    substrate_id=substrate_id,
                    timestamp_utc=utc_now_iso(),
                    latency_ms=res.latency_ms,
                    ok=False,
                    reason=last_error,
                    metadata=fev,
                )
            )

        return SubstrateExecutionResult(
            ok=False,
            substrate_id=attempted[-1] if attempted else "",
            attempted_substrates=tuple(attempted),
            failover_events=tuple(failover_events),
            dispatch_receipt=None,
            output={},
            latency_ms=_elapsed_ms(start_ns),
            error=last_error,
            status_code=last_status_code,
            retry_after_seconds=last_retry_after,
        )

    def snapshot_status(
        self,
        *,
        repo_root: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Return a complete live status snapshot of substrates, breakers, and telemetry."""
        health = self.probe_all(repo_root=repo_root, env=env)
        now = self._clock()
        return {
            "timestamp_utc": utc_now_iso(),
            "substrates": {sid: h.to_dict() for sid, h in health.items()},
            "circuit_breakers": {
                sid: breaker.to_dict(now) for sid, breaker in self._breakers.items()
            },
            "telemetry": self._telemetry.summarize(),
        }


__all__ = [
    "AntigravityBusSubstrate",
    "CircuitBreakerPolicy",
    "CircuitBreakerState",
    "CircuitStateName",
    "ClaudeCodeSubstrate",
    "CodexCliSubstrate",
    "DEFAULT_CODEX_MODEL",
    "DEFAULT_OPENROUTER_FLOOR_MODEL",
    "DEFAULT_SUBSTRATE_ORDER",
    "OpenRouterFloorSubstrate",
    "SovereignExecutiveRuntime",
    "SovereignStandaloneSubstrate",
    "SubstrateExecutionResult",
    "SubstrateHealth",
    "SubstrateRuntimeAdapter",
]
