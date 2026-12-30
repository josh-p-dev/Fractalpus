"""Loop synthesis cell for repeated observe/wait/poll/retry trajectory runs.

Collapses consecutive repeated steps (or 2-step observe+check pairs) into a
single annotated loop node with a dynamic bound derived from the observed
trajectory repetitions plus headroom. G9 safe: emits no clock/timer keys.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.ghost_hands.trajectory_cells.base import (
    CellContext,
    TrajectoryCell,
    register_trajectory_cell,
)

_LOOP_ELIGIBLE_PHASES: frozenset[str] = frozenset({"observe", "verify_delta"})
_LOOP_ELIGIBLE_ACTIONS: frozenset[str] = frozenset(
    {"observe", "wait", "poll", "retry", "check", "check_state", "verify", "verify_delta", "assert"}
)


def _step_signature(step: Mapping[str, Any]) -> tuple[str, str, str]:
    phase = str(step.get("phase", "")).strip().lower()
    action = str(step.get("action", "")).strip().lower()
    selector = str(step.get("selector", "")).strip()
    if not selector and isinstance(step.get("target"), Mapping):
        selector = str(step["target"].get("selector", "")).strip()
    return (phase, action, selector)


def _is_loop_eligible(step: Mapping[str, Any]) -> bool:
    phase = str(step.get("phase", "")).strip().lower()
    action = str(step.get("action", "")).strip().lower()
    return phase in _LOOP_ELIGIBLE_PHASES or action in _LOOP_ELIGIBLE_ACTIONS


@dataclass(frozen=True)
class LoopPolicy:
    """Dynamic loop-bound derivation policy (no invented global hard caps)."""

    headroom_iterations: int = 2
    min_repetitions: int = 2
    default_mode: str = "until"
    explicit_max_iterations: int | None = None

    def __post_init__(self) -> None:
        if self.headroom_iterations < 0:
            raise ValueError("headroom_iterations must be >= 0")
        if self.min_repetitions < 2:
            raise ValueError("min_repetitions must be >= 2")
        if self.default_mode not in ("until", "while"):
            raise ValueError("default_mode must be 'until' or 'while'")
        if self.explicit_max_iterations is not None and self.explicit_max_iterations < 1:
            raise ValueError("explicit_max_iterations must be >= 1 when provided")


@dataclass
class LoopPredicate:
    """Convergence predicate attached to a synthesized loop step."""

    mode: str
    condition: dict[str, Any]
    max_iterations: int
    convergence_key: str
    bound_source: str
    requires_post_state_verification: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "condition": dict(self.condition),
            "max_iterations": int(self.max_iterations),
            "convergence_key": self.convergence_key,
            "bound_source": self.bound_source,
            "requires_post_state_verification": bool(self.requires_post_state_verification),
        }


@dataclass
class LoopSpec:
    """Summary specification of a synthesized loop."""

    node_id: str
    step_indices: list[int]
    observed_repetitions: int
    predicate: LoopPredicate
    body_actions: list[str] = field(default_factory=list)
    requires_post_state_verification: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "step_indices": list(self.step_indices),
            "observed_repetitions": int(self.observed_repetitions),
            "predicate": self.predicate.to_dict(),
            "body_actions": list(self.body_actions),
            "requires_post_state_verification": bool(self.requires_post_state_verification),
        }


def _derive_bound(observed_repetitions: int, policy: LoopPolicy) -> tuple[int, str]:
    if policy.explicit_max_iterations is not None:
        return int(policy.explicit_max_iterations), "explicit_policy"
    return int(observed_repetitions + policy.headroom_iterations), "trajectory_observed_plus_headroom"


def _extract_condition(final_step: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    expected = final_step.get("expected_post_state")
    if isinstance(expected, Mapping) and expected:
        cond = copy.deepcopy(dict(expected))
        key = str(next(iter(cond.keys())))
        return cond, key
    delta = final_step.get("verified_delta")
    if isinstance(delta, Mapping) and delta:
        cond = copy.deepcopy(dict(delta))
        key = str(next(iter(cond.keys())))
        return cond, key
    return (
        {
            "ready": False,
            "unverified_post_state": True,
            "reason": "missing_expected_post_state_and_verified_delta",
        },
        "unverified_post_state",
    )


def synthesize_loops(
    steps: Sequence[Mapping[str, Any]],
    *,
    policy: LoopPolicy | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collapse repeated observe/wait/poll/retry runs into bounded loop steps."""
    active_policy = policy or LoopPolicy()
    items = [copy.deepcopy(dict(step)) for step in steps]
    out_steps: list[dict[str, Any]] = []
    loop_specs: list[dict[str, Any]] = []
    n = len(items)
    i = 0

    while i < n:
        current = items[i]
        sig = _step_signature(current)

        # 1) Check consecutive single-step repetitions
        if _is_loop_eligible(current):
            j = i + 1
            while j < n and _step_signature(items[j]) == sig:
                j += 1
            count = j - i
            if count >= active_policy.min_repetitions:
                final_step = items[j - 1]
                indices = [int(items[k].get("index", k)) for k in range(i, j)]
                max_iters, bound_source = _derive_bound(count, active_policy)
                condition, conv_key = _extract_condition(final_step)
                requires_post_state_verification = bool(
                    conv_key == "unverified_post_state" or condition.get("unverified_post_state")
                )
                predicate = LoopPredicate(
                    mode=active_policy.default_mode,
                    condition=condition,
                    max_iterations=max_iters,
                    convergence_key=conv_key,
                    bound_source=bound_source,
                    requires_post_state_verification=requires_post_state_verification,
                )
                node_id = str(current.get("node_id") or f"step_{indices[0]}")
                collapsed = copy.deepcopy(current)
                collapsed["is_loop"] = True
                collapsed["observed_repetitions"] = count
                collapsed["loop_predicate"] = predicate.to_dict()
                if requires_post_state_verification:
                    collapsed["requires_post_state_verification"] = True
                if "expected_post_state" in final_step:
                    collapsed["expected_post_state"] = copy.deepcopy(final_step["expected_post_state"])
                out_steps.append(collapsed)
                loop_specs.append(
                    LoopSpec(
                        node_id=node_id,
                        step_indices=indices,
                        observed_repetitions=count,
                        predicate=predicate,
                        body_actions=[sig[1]],
                        requires_post_state_verification=requires_post_state_verification,
                    ).to_dict()
                )
                i = j
                continue

        # 2) Check consecutive 2-step observe+check sequence repetitions
        if i + 3 < n and _is_loop_eligible(current) and _is_loop_eligible(items[i + 1]):
            pair_sig = (sig, _step_signature(items[i + 1]))
            j = i + 2
            while (
                j + 1 < n
                and (_step_signature(items[j]), _step_signature(items[j + 1])) == pair_sig
            ):
                j += 2
            count = (j - i) // 2
            if count >= active_policy.min_repetitions:
                final_step = items[j - 1]
                indices = [int(items[k].get("index", k)) for k in range(i, j)]
                max_iters, bound_source = _derive_bound(count, active_policy)
                condition, conv_key = _extract_condition(final_step)
                requires_post_state_verification = bool(
                    conv_key == "unverified_post_state" or condition.get("unverified_post_state")
                )
                predicate = LoopPredicate(
                    mode=active_policy.default_mode,
                    condition=condition,
                    max_iterations=max_iters,
                    convergence_key=conv_key,
                    bound_source=bound_source,
                    requires_post_state_verification=requires_post_state_verification,
                )
                node_id = str(current.get("node_id") or f"step_{indices[0]}")
                collapsed = copy.deepcopy(current)
                collapsed["is_loop"] = True
                collapsed["observed_repetitions"] = count
                collapsed["loop_predicate"] = predicate.to_dict()
                if requires_post_state_verification:
                    collapsed["requires_post_state_verification"] = True
                if "expected_post_state" in final_step:
                    collapsed["expected_post_state"] = copy.deepcopy(final_step["expected_post_state"])
                out_steps.append(collapsed)
                loop_specs.append(
                    LoopSpec(
                        node_id=node_id,
                        step_indices=indices,
                        observed_repetitions=count,
                        predicate=predicate,
                        body_actions=[pair_sig[0][1], pair_sig[1][1]],
                        requires_post_state_verification=requires_post_state_verification,
                    ).to_dict()
                )
                i = j
                continue

        out_steps.append(current)
        i += 1

    return out_steps, loop_specs


@register_trajectory_cell
class LoopSynthesizerCell(TrajectoryCell):
    """Drop-in cell that synthesizes bounded loops in ``context.steps``."""

    cell_id = "loop_synthesizer"
    stage = "synthesize_loops"
    priority = 20

    def apply(self, context: CellContext) -> CellContext:
        raw_policy = context.metadata.get("loop_policy")
        policy = raw_policy if isinstance(raw_policy, LoopPolicy) else None
        collapsed_steps, loop_specs = synthesize_loops(context.steps, policy=policy)
        context.steps = collapsed_steps
        context.loop_specs = loop_specs
        return context


__all__ = [
    "LoopPolicy",
    "LoopPredicate",
    "LoopSpec",
    "LoopSynthesizerCell",
    "synthesize_loops",
]
