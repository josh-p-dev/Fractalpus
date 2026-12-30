"""Budget validation, accounting, deterministic RNG, and artifact digest helpers."""

from __future__ import annotations

import hashlib
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any


def _require_positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be a positive integer")  # noqa: TRY004
    if value <= 0:
        raise ValueError(f"{name} must be strictly > 0, got {value}")
    return value


def _require_positive_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")  # noqa: TRY004
    fval = float(value)
    if not math.isfinite(fval) or fval <= 0.0:
        raise ValueError(f"{name} must be finite and strictly > 0, got {value}")
    return fval


@dataclass(frozen=True)
class BudgetSpec:
    """Hard matched budget caps enforced identically across every arm."""

    max_tokens: int = 24000  # anti-spoon-exempt: deterministic offline matched-budget arena control
    max_wall_clock_s: float = 120.0
    max_tool_calls: int = 40

    def __post_init__(self) -> None:
        _require_positive_int(self.max_tokens, "max_tokens")
        _require_positive_float(self.max_wall_clock_s, "max_wall_clock_s")
        _require_positive_int(self.max_tool_calls, "max_tool_calls")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_tokens": self.max_tokens,
            "max_wall_clock_s": round(float(self.max_wall_clock_s), 6),
            "max_tool_calls": self.max_tool_calls,
        }


@dataclass
class BudgetUsage:
    """Zero-leakage accounting of every token, second, and tool call consumed."""

    tokens_used: int = 0
    wall_clock_s: float = 0.0
    tool_calls: int = 0
    coordination_tokens: int = 0
    verifier_tokens: int = 0

    def is_within(self, spec: BudgetSpec) -> bool:
        if (
            self.tokens_used < 0
            or self.tool_calls < 0
            or self.coordination_tokens < 0
            or self.verifier_tokens < 0
        ):
            return False
        if not math.isfinite(self.wall_clock_s) or self.wall_clock_s < 0.0:
            return False
        if self.coordination_tokens + self.verifier_tokens > self.tokens_used:
            return False
        return (
            self.tokens_used <= spec.max_tokens
            and self.wall_clock_s <= spec.max_wall_clock_s
            and self.tool_calls <= spec.max_tool_calls
        )

    def assert_within(self, spec: BudgetSpec) -> None:
        if (
            self.tokens_used < 0
            or self.tool_calls < 0
            or self.coordination_tokens < 0
            or self.verifier_tokens < 0
        ):
            raise ValueError(f"Negative budget usage recorded: {self.to_dict()}")
        if not math.isfinite(self.wall_clock_s) or self.wall_clock_s < 0.0:
            raise ValueError(f"Invalid wall_clock_s in budget usage: {self.wall_clock_s}")
        if self.coordination_tokens + self.verifier_tokens > self.tokens_used:
            raise ValueError(
                "Budget accounting mismatch: coordination_tokens + verifier_tokens "
                f"({self.coordination_tokens + self.verifier_tokens}) > tokens_used ({self.tokens_used})"
            )
        if self.tokens_used > spec.max_tokens:
            raise ValueError(
                f"Token budget exceeded: {self.tokens_used} > {spec.max_tokens}"
            )
        if self.wall_clock_s > spec.max_wall_clock_s:
            raise ValueError(
                f"Wall-clock budget exceeded: {self.wall_clock_s:.6f} > {spec.max_wall_clock_s:.6f}"
            )
        if self.tool_calls > spec.max_tool_calls:
            raise ValueError(
                f"Tool-call budget exceeded: {self.tool_calls} > {spec.max_tool_calls}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "tokens_used": int(self.tokens_used),
            "wall_clock_s": round(float(self.wall_clock_s), 6),
            "tool_calls": int(self.tool_calls),
            "coordination_tokens": int(self.coordination_tokens),
            "verifier_tokens": int(self.verifier_tokens),
        }


def _try_charge(
    usage: BudgetUsage,
    spec: BudgetSpec,
    *,
    tokens: int = 0,
    wall_clock_s: float = 0.0,
    tool_calls: int = 0,
    coordination_tokens: int = 0,
    verifier_tokens: int = 0,
) -> bool:
    """Atomically charge an operation if and only if it fits within BudgetSpec."""
    if (
        tokens < 0
        or wall_clock_s < 0.0
        or tool_calls < 0
        or coordination_tokens < 0
        or verifier_tokens < 0
    ):
        return False
    if coordination_tokens + verifier_tokens > tokens:
        return False
    new_tokens = usage.tokens_used + tokens
    new_wall = usage.wall_clock_s + wall_clock_s
    new_tools = usage.tool_calls + tool_calls
    if (
        new_tokens > spec.max_tokens
        or new_wall > spec.max_wall_clock_s
        or new_tools > spec.max_tool_calls
    ):
        return False
    usage.tokens_used = new_tokens
    usage.wall_clock_s = new_wall
    usage.tool_calls = new_tools
    usage.coordination_tokens += coordination_tokens
    usage.verifier_tokens += verifier_tokens
    return True


def _derive_rng(*parts: Any) -> random.Random:
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _artifact_digest(task_id: str, solved_slices: int, resolved_edges: Sequence[str]) -> str:
    payload = f"{task_id}:{solved_slices}:{','.join(sorted(resolved_edges))}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
