"""Monotonic, overwrite-proof pivot controller for replanning transitions."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, TypeVar

from .bus_contract import OrgRuntimeBounds

__all__ = [
    "PivotState",
    "PivotEventKind",
    "PivotSeverity",
    "PivotEvent",
    "PivotPlan",
    "PivotDecision",
    "PivotController",
    "create_arena_rotation_event",
]

_HEX_DIGEST_RE = re.compile(r"[0-9a-fA-F]+")

T = TypeVar("T")


class PivotState(str, Enum):
    """Lifecycle states of a monotonic pivot controller."""

    RUNNING = "RUNNING"
    PIVOT_REQUESTED = "PIVOT_REQUESTED"
    REPLANNING = "REPLANNING"
    COMMITTED = "COMMITTED"
    ESCALATED = "ESCALATED"


class PivotEventKind(str, Enum):
    """Canonical event kinds that may trigger a pivot."""

    CONTRACT_BREACH = "CONTRACT_BREACH"
    ASSUMPTION_FALSIFIED = "ASSUMPTION_FALSIFIED"
    DEPENDENCY_BLOCKED = "DEPENDENCY_BLOCKED"
    SAFETY_VIOLATION = "SAFETY_VIOLATION"
    EXTERNAL_DIRECTIVE = "EXTERNAL_DIRECTIVE"
    CEILING_SATURATED = "CEILING_SATURATED"
    CONTAMINATION_DETECTED = "CONTAMINATION_DETECTED"


class PivotSeverity(str, Enum):
    """Severity levels attached to a pivot event."""

    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


@dataclass(frozen=True)
class PivotEvent:
    """Validated event requesting a pivot away from baseline execution."""

    kind: PivotEventKind
    severity: PivotSeverity
    source_id: str
    evidence_hash: str
    reason: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.kind, PivotEventKind):
            raise TypeError("kind must be a PivotEventKind instance")
        if not isinstance(self.severity, PivotSeverity):
            raise TypeError("severity must be a PivotSeverity instance")
        if not isinstance(self.source_id, str) or not self.source_id.strip():
            raise ValueError("source_id must be a non-empty string")
        if (
            not isinstance(self.evidence_hash, str)
            or not self.evidence_hash
            or _HEX_DIGEST_RE.fullmatch(self.evidence_hash) is None
        ):
            raise ValueError("evidence_hash must be a non-empty hexadecimal digest string")
        if not isinstance(self.reason, str):
            raise ValueError("reason must be a string")


@dataclass(frozen=True)
class PivotPlan:
    """Committed replacement plan produced during replanning."""

    plan_id: str
    steps: tuple[str, ...]
    trigger_event: PivotEvent
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.plan_id, str) or not self.plan_id.strip():
            raise ValueError("plan_id must be a non-empty string")
        if not isinstance(self.steps, tuple) or not all(
            isinstance(step, str) and bool(step) for step in self.steps
        ):
            raise ValueError("steps must be a tuple of non-empty strings")
        if not isinstance(self.trigger_event, PivotEvent):
            raise TypeError("trigger_event must be a PivotEvent instance")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata must be a dict")


@dataclass(frozen=True)
class PivotDecision:
    """Outcome returned by ``PivotController.execute_or_pivot``."""

    state: PivotState
    plan: PivotPlan | None
    used_baseline: bool
    result: Any = None
    escalation_reason: str | None = None


def create_arena_rotation_event(
    kind: PivotEventKind,
    suite_id: str,
    evidence_hash: str,
    reason: str = "",
    severity: PivotSeverity = PivotSeverity.HIGH,
) -> PivotEvent:
    """Create a validated arena rotation pivot event."""
    if kind not in (
        PivotEventKind.CEILING_SATURATED,
        PivotEventKind.CONTAMINATION_DETECTED,
    ):
        raise ValueError(
            "kind must be CEILING_SATURATED or CONTAMINATION_DETECTED, "
            f"got {kind!r}"
        )
    return PivotEvent(
        kind=kind,
        severity=severity,
        source_id=suite_id,
        evidence_hash=evidence_hash,
        reason=reason,
    )


class PivotController:
    """Strict, monotonic FSM that prevents baseline overwrite once a pivot starts."""

    def __init__(
        self,
        max_replan_passes: int | None = None,
        bounds: OrgRuntimeBounds | None = None,
    ) -> None:
        if bounds is not None and not isinstance(bounds, OrgRuntimeBounds):
            raise TypeError("bounds must be an OrgRuntimeBounds instance or None")
        if bounds is not None:
            bounds.validate()

        if max_replan_passes is not None:
            validated_bounds = OrgRuntimeBounds(max_replan_passes=max_replan_passes)
            resolved_max = validated_bounds.max_replan_passes
        else:
            resolved_max = None

        if bounds is not None and resolved_max is not None:
            if bounds.max_replan_passes != resolved_max:
                raise ValueError(
                    "max_replan_passes conflicts with bounds.max_replan_passes"
                )

        if bounds is not None:
            self._max_replan_passes = bounds.max_replan_passes
        elif resolved_max is not None:
            self._max_replan_passes = resolved_max
        else:
            self._max_replan_passes = OrgRuntimeBounds().max_replan_passes

        if (
            isinstance(self._max_replan_passes, bool)
            or not isinstance(self._max_replan_passes, int)
            or self._max_replan_passes < 1
        ):
            raise ValueError(
                f"max_replan_passes must be an integer >= 1, got {self._max_replan_passes!r}"
            )

        self._lock = threading.RLock()
        self._state: PivotState = PivotState.RUNNING
        self._committed_plan: PivotPlan | None = None
        self._active_event: PivotEvent | None = None
        self._replan_count: int = 0
        self._escalation_reason: str | None = None
        self._history: list[tuple[PivotState, PivotState, str]] = []

    @property
    def state(self) -> PivotState:
        """Current monotonic FSM state."""
        with self._lock:
            return self._state

    @property
    def committed_plan(self) -> PivotPlan | None:
        """Committed pivot plan, if one has been locked in."""
        with self._lock:
            return self._committed_plan

    @property
    def active_event(self) -> PivotEvent | None:
        """Event that initiated the pivot, if requested."""
        with self._lock:
            return self._active_event

    @property
    def replan_count(self) -> int:
        """Number of replanning passes started so far."""
        with self._lock:
            return self._replan_count

    @property
    def max_replan_passes(self) -> int:
        """Maximum allowed replanning passes before automatic escalation."""
        return self._max_replan_passes

    @property
    def escalation_reason(self) -> str | None:
        """Reason recorded when transitioning to ``ESCALATED``."""
        with self._lock:
            return self._escalation_reason

    @property
    def history(self) -> list[tuple[PivotState, PivotState, str]]:
        """Shallow copy of recorded ``(old_state, new_state, detail)`` transitions."""
        with self._lock:
            return list(self._history)

    def _transition(self, new_state: PivotState, detail: str) -> PivotState:
        old_state = self._state
        self._state = new_state
        self._history.append((old_state, new_state, detail))
        return new_state

    def request_pivot(self, event: PivotEvent) -> PivotState:
        """Transition from ``RUNNING`` to ``PIVOT_REQUESTED``."""
        if not isinstance(event, PivotEvent):
            raise TypeError("event must be a PivotEvent instance")
        with self._lock:
            if self._state != PivotState.RUNNING:
                raise ValueError(
                    f"request_pivot requires state RUNNING, got {self._state.value}"
                )
            self._active_event = event
            return self._transition(PivotState.PIVOT_REQUESTED, event.kind.value)

    def begin_replan(self) -> PivotState:
        """Transition from ``PIVOT_REQUESTED`` or ``REPLANNING`` to ``REPLANNING`` or ``ESCALATED``."""
        with self._lock:
            if self._state not in (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING):
                raise ValueError(
                    "begin_replan requires state PIVOT_REQUESTED or REPLANNING, "
                    f"got {self._state.value}"
                )
            if self._replan_count >= self._max_replan_passes:
                self._escalation_reason = "max_replan_passes_exceeded"
                return self._transition(PivotState.ESCALATED, self._escalation_reason)
            self._replan_count += 1
            return self._transition(
                PivotState.REPLANNING, f"replan_pass_{self._replan_count}"
            )

    def commit_replan(self, plan: PivotPlan) -> PivotState:
        """Lock ``plan`` and transition from ``REPLANNING`` to ``COMMITTED``."""
        if not isinstance(plan, PivotPlan):
            raise TypeError("plan must be a PivotPlan instance")
        with self._lock:
            if self._state != PivotState.REPLANNING:
                raise ValueError(
                    f"commit_replan requires state REPLANNING, got {self._state.value}"
                )
            if plan.trigger_event != self._active_event:
                raise ValueError(
                    "plan.trigger_event must match the active pivot event"
                )
            self._committed_plan = plan
            return self._transition(PivotState.COMMITTED, plan.plan_id)

    def escalate(self, reason: str) -> PivotState:
        """Transition from ``PIVOT_REQUESTED`` or ``REPLANNING`` to ``ESCALATED``."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string")
        with self._lock:
            if self._state not in (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING):
                raise ValueError(
                    "escalate requires state PIVOT_REQUESTED or REPLANNING, "
                    f"got {self._state.value}"
                )
            self._escalation_reason = reason
            return self._transition(PivotState.ESCALATED, reason)

    def trigger_arena_rotation(
        self, event: PivotEvent, plan: PivotPlan | None = None
    ) -> PivotState:
        """Request an arena rotation pivot and optionally replan and commit ``plan``."""
        if not isinstance(event, PivotEvent):
            raise TypeError("event must be a PivotEvent instance")
        if event.kind not in (
            PivotEventKind.CEILING_SATURATED,
            PivotEventKind.CONTAMINATION_DETECTED,
        ):
            raise ValueError(
                "event.kind must be CEILING_SATURATED or CONTAMINATION_DETECTED, "
                f"got {event.kind!r}"
            )
        if plan is not None and not isinstance(plan, PivotPlan):
            raise TypeError("plan must be a PivotPlan instance or None")
        with self._lock:
            state = self.request_pivot(event)
            if plan is None:
                return state
            state = self.begin_replan()
            if state != PivotState.REPLANNING:
                return state
            return self.commit_replan(plan)

    def execute_or_pivot(
        self,
        baseline_synthesis: Callable[[], T],
        pivot_executor: Callable[[PivotPlan], T] | None = None,
    ) -> PivotDecision:
        """Execute baseline only in ``RUNNING``; never overwrite pivot state."""
        with self._lock:
            state = self._state
            committed_plan = self._committed_plan
            escalation_reason = self._escalation_reason
            if state == PivotState.COMMITTED:
                if pivot_executor is not None and not callable(pivot_executor):
                    raise TypeError("pivot_executor must be callable or None")
                assert committed_plan is not None
            elif state == PivotState.ESCALATED:
                return PivotDecision(
                    state=PivotState.ESCALATED,
                    plan=None,
                    used_baseline=False,
                    result=None,
                    escalation_reason=escalation_reason,
                )
            elif state in (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING):
                raise RuntimeError(
                    f"pivot in-flight in state {state.value}; "
                    "baseline synthesis blocked"
                )

        if state == PivotState.COMMITTED:
            assert committed_plan is not None
            result = (
                pivot_executor(committed_plan)
                if pivot_executor is not None
                else committed_plan
            )
            return PivotDecision(
                state=PivotState.COMMITTED,
                plan=committed_plan,
                used_baseline=False,
                result=result,
            )

        result = baseline_synthesis()

        with self._lock:
            post_state = self._state
            committed_plan = self._committed_plan
            escalation_reason = self._escalation_reason
            if post_state == PivotState.COMMITTED:
                if pivot_executor is not None and not callable(pivot_executor):
                    raise TypeError("pivot_executor must be callable or None")
                assert committed_plan is not None
            elif post_state == PivotState.ESCALATED:
                return PivotDecision(
                    state=PivotState.ESCALATED,
                    plan=None,
                    used_baseline=False,
                    result=None,
                    escalation_reason=escalation_reason,
                )
            elif post_state in (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING):
                raise RuntimeError(
                    f"pivot in-flight in state {post_state.value}; "
                    "baseline synthesis blocked"
                )
            else:
                return PivotDecision(
                    state=PivotState.RUNNING,
                    plan=None,
                    used_baseline=True,
                    result=result,
                )

        assert committed_plan is not None
        pivot_result = (
            pivot_executor(committed_plan)
            if pivot_executor is not None
            else committed_plan
        )
        return PivotDecision(
            state=PivotState.COMMITTED,
            plan=committed_plan,
            used_baseline=False,
            result=pivot_result,
        )
