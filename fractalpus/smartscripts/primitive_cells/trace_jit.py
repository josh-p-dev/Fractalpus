"""Guarded trace execution and Stack-Descent Tracing JIT v3.0 primitives.

Extracted verbatim from ``fractalpus/smartscripts/_primitives.py``.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from fractalpus.cognitive_profiler import canonical_digest, safe_exc_str

from .common import _utc_now_iso
from .memo_guards import IRTGuard

__all__ = [
    "TraceStep",
    "SnapBailout",
    "TraceExecutionResult",
    "GuardedTrace",
    "VALID_SIDE_EFFECTS",
    "_COMMIT_MUTATING_KEYWORDS",
    "_PURE_KEYWORDS",
    "PIC_K_MAX",
    "TRACE_MAX_ABORTS",
    "_extract_step_field",
    "classify_step_effect",
    "compute_commit_point_index",
    "evaluate_deopt_disposition",
    "build_non_replay_receipt",
    "TraceAbortTracker",
    "PolymorphicInlineCache",
]


@dataclass(frozen=True)
class TraceStep:
    """A single step in a GuardedTrace with pre-execution guards."""

    name: str
    guards: tuple[IRTGuard, ...]
    action: Callable[[dict[str, Any]], dict[str, Any]]

    def __init__(
        self,
        name: str,
        guards: Sequence[IRTGuard],
        action: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "guards", tuple(guards))
        object.__setattr__(self, "action", action)


@dataclass(frozen=True)
class SnapBailout:
    """Snapshot captured on a guard failure or exception (LuaJIT SNAP side-exit)."""

    step_index: int
    guard_name: str
    expected: str
    observed: Any
    snapshot_state: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "guard_name": self.guard_name,
            "expected": self.expected,
            "observed": self.observed,
            "snapshot_state": copy.deepcopy(self.snapshot_state),
        }


@dataclass(frozen=True)
class TraceExecutionResult:
    """Result of executing a GuardedTrace."""

    succeeded: bool
    final_state: dict[str, Any]
    steps_executed: int
    guard_result: str
    bailout: SnapBailout | None
    tokens_used: int
    wall_clock_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": self.succeeded,
            "final_state": copy.deepcopy(self.final_state),
            "steps_executed": self.steps_executed,
            "guard_result": self.guard_result,
            "bailout": self.bailout.to_dict() if self.bailout is not None else None,
            "tokens_used": self.tokens_used,
            "wall_clock_ms": self.wall_clock_ms,
        }


class GuardedTrace:
    """Linear sequence of guarded steps with SNAP side-exit bailout to T4."""

    def __init__(
        self,
        name: str,
        steps: Sequence[TraceStep],
        *,
        trace_signature_hash: str | None = None,
    ) -> None:
        self.name = name
        self.steps: tuple[TraceStep, ...] = tuple(steps)
        self.trace_signature_hash = trace_signature_hash or canonical_digest(
            [(step.name, [g.name for g in step.guards]) for step in self.steps]
        )

    def execute(
        self,
        initial_state: dict[str, Any],
        fallback_t4: Callable[[SnapBailout], dict[str, Any]] | None = None,
        *,
        fallback_tokens: int = 1000,
    ) -> TraceExecutionResult:
        """Execute all guards before each step's action; bail out on first failure."""
        start = time.perf_counter()
        state = copy.deepcopy(initial_state)
        steps_executed = 0

        for step_index, step in enumerate(self.steps):
            for guard in step.guards:
                try:
                    ok = bool(guard.predicate(copy.deepcopy(state)))
                except Exception as exc:
                    observed = f"<EXCEPTION: {safe_exc_str(exc)}>"
                    bailout = SnapBailout(
                        step_index=step_index,
                        guard_name=guard.name,
                        expected=guard.expected_description,
                        observed=observed,
                        snapshot_state=copy.deepcopy(state),
                    )
                    if fallback_t4 is not None:
                        final_state = copy.deepcopy(fallback_t4(copy.deepcopy(bailout)))
                        tokens_used = fallback_tokens
                    else:
                        final_state = copy.deepcopy(state)
                        tokens_used = 0
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
                    return TraceExecutionResult(
                        succeeded=fallback_t4 is not None,
                        final_state=final_state,
                        steps_executed=steps_executed,
                        guard_result="bailout",
                        bailout=bailout,
                        tokens_used=tokens_used,
                        wall_clock_ms=elapsed_ms,
                    )

                if not ok:
                    raw_observed: Any = None
                    obs_called = False
                    try:
                        if guard.observe_fn is not None:
                            raw_observed = guard.observe_fn(copy.deepcopy(state))
                            obs_called = True
                            observed = copy.deepcopy(raw_observed)
                        else:
                            observed = "<GUARD_FALSE>"
                    except Exception as obs_exc:
                        if obs_called:
                            try:
                                observed = repr(raw_observed)
                            except Exception:
                                observed = f"<unserializable:{type(raw_observed).__name__}>"
                        else:
                            observed = f"<OBSERVE_ERROR: {safe_exc_str(obs_exc)}>"
                    bailout = SnapBailout(
                        step_index=step_index,
                        guard_name=guard.name,
                        expected=guard.expected_description,
                        observed=observed,
                        snapshot_state=copy.deepcopy(state),
                    )
                    if fallback_t4 is not None:
                        final_state = copy.deepcopy(fallback_t4(copy.deepcopy(bailout)))
                        tokens_used = fallback_tokens
                    else:
                        final_state = copy.deepcopy(state)
                        tokens_used = 0
                    elapsed_ms = (time.perf_counter() - start) * 1000.0
                    return TraceExecutionResult(
                        succeeded=fallback_t4 is not None,
                        final_state=final_state,
                        steps_executed=steps_executed,
                        guard_result="bailout",
                        bailout=bailout,
                        tokens_used=tokens_used,
                        wall_clock_ms=elapsed_ms,
                    )

            state = copy.deepcopy(step.action(state))
            steps_executed += 1

        elapsed_ms = (time.perf_counter() - start) * 1000.0
        return TraceExecutionResult(
            succeeded=True,
            final_state=state,
            steps_executed=steps_executed,
            guard_result="pass",
            bailout=None,
            tokens_used=0,
            wall_clock_ms=elapsed_ms,
        )


# ===========================================================================
# Stack-Descent Tracing JIT v3.0 Upgrades
# ===========================================================================

VALID_SIDE_EFFECTS: tuple[str, ...] = ("PURE", "IDEMPOTENT", "COMMIT_MUTATING")

_COMMIT_MUTATING_KEYWORDS: tuple[str, ...] = (
    "git push",
    "gh pr merge",
    "commit_mutating",
    "write",
    "delete",
    "submit",
    "post",
    "deploy",
    "merge",
    "push",
    "unlink",
    "overwrite",
    "remove",
    "destroy",
    "publish",
    "release",
)

_PURE_KEYWORDS: tuple[str, ...] = (
    "read",
    "get",
    "list",
    "check",
    "verify",
    "assert",
    "inspect",
    "stat",
    "status",
    "diff",
    "log",
    "show",
    "exists",
    "hash",
    "digest",
    "compute",
    "search",
    "find",
    "grep",
    "cat",
)

PIC_K_MAX: int = 4
TRACE_MAX_ABORTS: int = 3


def _extract_step_field(step: Any, name: str, default: Any = None) -> Any:
    if isinstance(step, Mapping):
        return step.get(name, default)
    return getattr(step, name, default)


def classify_step_effect(step: Any) -> str:
    """Classify a step dict/object as ``PURE``, ``IDEMPOTENT``, or ``COMMIT_MUTATING``."""
    explicit = _extract_step_field(step, "side_effect")
    if isinstance(explicit, str):
        norm = explicit.strip().upper()
        if norm in VALID_SIDE_EFFECTS:
            return norm

    step_kind = str(_extract_step_field(step, "step_kind", "") or "").lower()
    action = str(_extract_step_field(step, "action", "") or "").lower()
    params = _extract_step_field(step, "params", {})
    argv = _extract_step_field(step, "argv", None)

    text_parts = [step_kind, action]
    if isinstance(argv, (list, tuple)):
        text_parts.append(" ".join(str(a) for a in argv).lower())
    elif isinstance(argv, str):
        text_parts.append(argv.lower())
    if isinstance(params, Mapping):
        for k, v in params.items():
            if k in {"cmd", "command", "argv", "args", "method", "operation", "op"}:
                if isinstance(v, (list, tuple)):
                    text_parts.append(" ".join(str(a) for a in v).lower())
                else:
                    text_parts.append(str(v).lower())
    elif isinstance(params, (list, tuple)):
        text_parts.append(" ".join(str(a) for a in params).lower())

    haystack = " ".join(p for p in text_parts if p).strip()

    for kw in _COMMIT_MUTATING_KEYWORDS:
        if kw in haystack:
            return "COMMIT_MUTATING"

    if step_kind == "assertion":
        return "PURE"

    for kw in _PURE_KEYWORDS:
        if kw in action or kw in step_kind:
            return "PURE"

    return "IDEMPOTENT"


def compute_commit_point_index(steps: Sequence[Any]) -> int | None:
    """Return ``c* = min{j | classify_step_effect(steps[j]) == 'COMMIT_MUTATING'}``, or ``None``."""
    for idx, step in enumerate(steps):
        if classify_step_effect(step) == "COMMIT_MUTATING":
            return idx
    return None


def evaluate_deopt_disposition(
    failed_step_index: int,
    commit_point_index: int | None,
) -> str:
    """Return ``'DEOPT_BAILOUT'`` before/at commit point, ``'POST_COMMIT_DEOPT'`` after."""
    if commit_point_index is None or failed_step_index <= commit_point_index:
        return "DEOPT_BAILOUT"
    return "POST_COMMIT_DEOPT"


def build_non_replay_receipt(
    skill_id: str,
    version: str | int,
    failed_step_index: int,
    commit_point_index: int | None,
    reason: str,
    executed_steps: Sequence[Any],
) -> dict[str, Any]:
    """Build a structured non-replay receipt for a post-commit deoptimization."""
    executed_mutating_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(executed_steps):
        effect = classify_step_effect(step)
        if effect == "COMMIT_MUTATING":
            executed_mutating_steps.append(
                {
                    "step_index": int(_extract_step_field(step, "step_index", idx)),
                    "action": str(_extract_step_field(step, "action", "")),
                    "side_effect": effect,
                }
            )
    return {
        "event": "POST_COMMIT_DEOPT",
        "skill_id": str(skill_id),
        "version": str(version),
        "failed_step_index": int(failed_step_index),
        "commit_point_index": int(commit_point_index) if commit_point_index is not None else None,
        "reason": str(reason),
        "non_replay": True,
        "replay_allowed": False,
        "fallback_triggered": True,
        "executed_mutating_steps": executed_mutating_steps,
        "timestamp_utc": _utc_now_iso(),
    }


class TraceAbortTracker:
    """TraceMonkey ``MAX_ABORTS=3`` tracker with exponential cooldown and nested forgiveness."""

    def __init__(
        self,
        *,
        max_aborts: int = TRACE_MAX_ABORTS,
        base_cooldown_s: float = 30.0,
        forgiveness_streak: int = 3,
    ) -> None:
        self.max_aborts = max(1, int(max_aborts))
        self.base_cooldown_s = float(base_cooldown_s)
        self.forgiveness_streak = max(1, int(forgiveness_streak))
        self.abort_count: int = 0
        self.consecutive_successes: int = 0
        self.blacklisted_until_s: float | None = None

    def record_abort(self, now_s: float | None = None) -> str:
        """Record a trace abort and blacklist with exponential cooldown if threshold reached."""
        ts = time.time() if now_s is None else float(now_s)
        self.abort_count += 1
        self.consecutive_successes = 0
        if self.abort_count >= self.max_aborts:
            exponent = max(0, self.abort_count - self.max_aborts)
            cooldown = self.base_cooldown_s * (2 ** exponent)
            self.blacklisted_until_s = ts + cooldown
        return self.state

    def record_success(self, nested_depth: int = 0) -> str:
        """Record a clean execution; nested forgiveness decays/resets abort count."""
        self.consecutive_successes += 1
        depth = max(0, int(nested_depth))
        if depth > 0:
            self.abort_count = max(0, self.abort_count - depth)
            if self.abort_count < self.max_aborts:
                self.blacklisted_until_s = None
        if self.consecutive_successes >= self.forgiveness_streak:
            self.abort_count = max(0, self.abort_count - 1)
            self.consecutive_successes = 0
            if self.abort_count < self.max_aborts:
                self.blacklisted_until_s = None
        return self.state

    def is_blacklisted(self, now_s: float | None = None) -> bool:
        if self.blacklisted_until_s is None:
            return False
        ts = time.time() if now_s is None else float(now_s)
        return ts < self.blacklisted_until_s

    def cooldown_remaining_s(self, now_s: float | None = None) -> float:
        if self.blacklisted_until_s is None:
            return 0.0
        ts = time.time() if now_s is None else float(now_s)
        return max(0.0, self.blacklisted_until_s - ts)

    @property
    def state(self) -> str:
        if self.is_blacklisted():
            return "BLACKLISTED"
        if self.abort_count > 0:
            return "DEGRADED"
        return "HEALTHY"

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_aborts": self.max_aborts,
            "base_cooldown_s": self.base_cooldown_s,
            "forgiveness_streak": self.forgiveness_streak,
            "abort_count": self.abort_count,
            "consecutive_successes": self.consecutive_successes,
            "blacklisted_until_s": self.blacklisted_until_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TraceAbortTracker:
        tracker = cls(
            max_aborts=int(data.get("max_aborts", TRACE_MAX_ABORTS)),
            base_cooldown_s=float(data.get("base_cooldown_s", 30.0)),
            forgiveness_streak=int(data.get("forgiveness_streak", 3)),
        )
        tracker.abort_count = int(data.get("abort_count", 0))
        tracker.consecutive_successes = int(data.get("consecutive_successes", 0))
        raw_until = data.get("blacklisted_until_s")
        tracker.blacklisted_until_s = float(raw_until) if raw_until is not None else None
        return tracker


class PolymorphicInlineCache:
    """V8 ``K_MAX=4`` Polymorphic Inline Cache (PIC) state machine.

    Transitions:
        UNINIT -> PROFILING -> MONOMORPHIC -> PIC (up to K_MAX=4) -> MEGAMORPHIC
        (+ BLACKLISTED when linked TraceAbortTracker is blacklisted)
    """

    def __init__(
        self,
        *,
        k_max: int = PIC_K_MAX,
        abort_tracker: TraceAbortTracker | None = None,
    ) -> None:
        self.k_max = max(1, int(k_max))
        self.abort_tracker = abort_tracker
        self._state: str = "UNINIT"
        self._shapes: dict[str, str] = {}
        self._observations: int = 0

    @property
    def state(self) -> str:
        if self.abort_tracker is not None and self.abort_tracker.is_blacklisted():
            return "BLACKLISTED"
        return self._state

    @property
    def shapes(self) -> dict[str, str]:
        return dict(self._shapes)

    def observe(self, shape_key: str, handler_id: str) -> str:
        """Observe a (shape_key, handler_id) pair and advance the PIC state machine."""
        if self.abort_tracker is not None and self.abort_tracker.is_blacklisted():
            return "BLACKLISTED"

        self._observations += 1
        key = str(shape_key)
        handler = str(handler_id)

        if self._state == "MEGAMORPHIC":
            self._shapes[key] = handler
            return self._state

        self._shapes[key] = handler
        count = len(self._shapes)

        if count == 1:
            if self._state == "UNINIT":
                self._state = "PROFILING"
            elif self._state == "PROFILING":
                self._state = "MONOMORPHIC"
        elif count <= self.k_max:
            self._state = "PIC"
        else:
            self._state = "MEGAMORPHIC"

        return self.state

    def lookup(self, shape_key: str, *, now_s: float | None = None) -> str | None:
        """Return cached handler_id for shape_key, or None if MEGAMORPHIC/BLACKLISTED/miss."""
        if self.abort_tracker is not None and self.abort_tracker.is_blacklisted(now_s=now_s):
            return None
        if self._state == "MEGAMORPHIC":
            return None
        return self._shapes.get(str(shape_key))

    def to_dict(self) -> dict[str, Any]:
        return {
            "k_max": self.k_max,
            "state": self._state,
            "shapes": dict(self._shapes),
            "observations": self._observations,
            "abort_tracker": (
                self.abort_tracker.to_dict() if self.abort_tracker is not None else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PolymorphicInlineCache:
        raw_tracker = data.get("abort_tracker")
        tracker = TraceAbortTracker.from_dict(raw_tracker) if raw_tracker is not None else None
        pic = cls(
            k_max=int(data.get("k_max", PIC_K_MAX)),
            abort_tracker=tracker,
        )
        pic._state = str(data.get("state", "UNINIT"))
        pic._shapes = {str(k): str(v) for k, v in (data.get("shapes") or {}).items()}
        pic._observations = int(data.get("observations", 0))
        return pic
