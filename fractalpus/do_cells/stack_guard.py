"""GEN3-FM-04 stack recursion, depth, and cost-budget guard cell.

`MAX_DO_DEPTH` is a halting-safety invariant against infinite self-referential
recursion in `do` verb dispatch — it is NOT a concurrency cap.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote

if TYPE_CHECKING:
    from collections.abc import MutableMapping
    from types import TracebackType

CELL_META: dict[str, Any] = {"name": "stack_guard", "phase": "guard", "priority": 5}

STACK_ENV_VAR = "FRACTALPUS_DO_STACK"

# Halting-safety invariant against infinite recursion (NOT a concurrency cap).
MAX_DO_DEPTH = 4

_FLOAT_BUDGET_EPSILON = 1e-12


class DoCycleDetectedError(RuntimeError):
    """Raised when a `do` frame key is already active on the execution stack."""

    code = "DO_CYCLE_DETECTED"


class DoDepthExceededError(RuntimeError):
    """Raised when pushing a `do` frame would exceed the halting-safety depth limit."""

    code = "DO_DEPTH_EXCEEDED"


class DoBudgetExceededError(RuntimeError):
    """Raised when a `do` trace would exceed its USD cost or S2 call budget."""

    code = "DO_BUDGET_EXCEEDED"


def compute_frame_key(verb_id: str, sha256: str, args: Any) -> str:
    """Build a canonical deterministic frame key for cycle detection."""
    canonical_args = json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)
    args_digest = hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()
    return f"{verb_id}@{sha256}:{args_digest[:16]}"


def _parse_env_stack(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [unquote(item.strip()) for item in raw.split(",") if item.strip()]


class DoStackGuard:
    """Context manager enforcing cycle-freedom and bounded recursion depth."""

    def __init__(
        self,
        frame_key: str,
        *,
        max_depth: int = MAX_DO_DEPTH,
        env: MutableMapping[str, str] | None = None,
        stack: list[str] | None = None,
    ) -> None:
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 0:
            raise ValueError(f"max_depth must be a non-negative integer, got {max_depth!r}")
        self.frame_key = frame_key
        self.max_depth = max_depth
        self._env: MutableMapping[str, str] = os.environ if env is None else env
        self._stack = stack
        self._entered = False
        self._had_env_key = False
        self._prev_env_value: str | None = None
        self._pushed_to_stack = False

    def enter(self) -> DoStackGuard:
        """Validate cycle and depth invariants, then push this frame."""
        if self._entered:
            return self

        raw_env = self._env.get(STACK_ENV_VAR)
        env_frames = _parse_env_stack(raw_env)
        mem_frames = [item for item in self._stack if item] if self._stack is not None else []

        if self.frame_key in env_frames or self.frame_key in mem_frames:
            raise DoCycleDetectedError(
                f"{DoCycleDetectedError.code}: cycle detected for frame {self.frame_key!r}"
            )

        current_depth = max(len(env_frames), len(mem_frames))
        if current_depth + 1 > self.max_depth:
            raise DoDepthExceededError(
                f"{DoDepthExceededError.code}: depth {current_depth + 1} exceeds "
                f"max_depth={self.max_depth} for frame {self.frame_key!r}"
            )

        self._had_env_key = STACK_ENV_VAR in self._env
        self._prev_env_value = self._env.get(STACK_ENV_VAR)

        next_env_frames = [*env_frames, self.frame_key]
        self._env[STACK_ENV_VAR] = ",".join(
            quote(item, safe="@:._-/+") for item in next_env_frames
        )

        if self._stack is not None:
            self._stack.append(self.frame_key)
            self._pushed_to_stack = True

        self._entered = True
        return self

    def exit(self) -> None:
        """Restore env and in-memory stack state if `enter()` succeeded."""
        if not self._entered:
            return

        try:
            if self._had_env_key and self._prev_env_value is not None:
                self._env[STACK_ENV_VAR] = self._prev_env_value
            else:
                self._env.pop(STACK_ENV_VAR, None)
        finally:
            if self._pushed_to_stack and self._stack is not None:
                if self._stack and self._stack[-1] == self.frame_key:
                    self._stack.pop()
                elif self.frame_key in self._stack:
                    self._stack.remove(self.frame_key)
                self._pushed_to_stack = False
            self._entered = False

    def __enter__(self) -> DoStackGuard:
        return self.enter()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        self.exit()


def _validate_non_negative_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"{name} must be a non-negative finite number, got {value!r}")
    return result


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


class DoCostLedger:
    """Cumulative USD cost and S2 call ledger scoped to a `root_trace_id`."""

    def __init__(
        self,
        root_trace_id: str,
        max_cost_usd: float | None = None,
        max_s2_calls: int | None = None,
        ledger_path: Path | None = None,
    ) -> None:
        self.root_trace_id = root_trace_id
        self.max_cost_usd = (
            None if max_cost_usd is None else _validate_non_negative_float(max_cost_usd, "max_cost_usd")
        )
        self.max_s2_calls = (
            None if max_s2_calls is None else _validate_non_negative_int(max_s2_calls, "max_s2_calls")
        )
        self.ledger_path = Path(ledger_path) if ledger_path is not None else None
        self._spent_usd = 0.0
        self._s2_calls = 0

        if self.ledger_path is not None and self.ledger_path.exists():
            self._load_entry()

    def _read_ledger_map(self) -> dict[str, dict[str, Any]]:
        if self.ledger_path is None or not self.ledger_path.exists():
            return {}
        raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        return raw

    def _load_entry(self) -> None:
        data = self._read_ledger_map()
        entry = data.get(self.root_trace_id)
        if isinstance(entry, dict):
            self._spent_usd = _validate_non_negative_float(entry.get("spent_usd", 0.0), "spent_usd")
            self._s2_calls = _validate_non_negative_int(entry.get("s2_calls", 0), "s2_calls")

    def _persist_entry(self) -> None:
        if self.ledger_path is None:
            return
        data = self._read_ledger_map()
        data[self.root_trace_id] = {
            "spent_usd": self._spent_usd,
            "s2_calls": self._s2_calls,
        }
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.ledger_path.parent,
                prefix=f".{self.ledger_path.name}.",
                suffix=".tmp",
                delete=False,
            ) as tmp:
                tmp_path = tmp.name
                json.dump(data, tmp, sort_keys=True, indent=2)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, self.ledger_path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def charge(self, cost_usd: float = 0.0, s2_calls: int = 0) -> dict[str, Any]:
        """Charge cost/S2 deltas atomically; fail closed before mutating on overrun."""
        delta_usd = _validate_non_negative_float(cost_usd, "cost_usd")
        delta_s2 = _validate_non_negative_int(s2_calls, "s2_calls")

        if self.ledger_path is not None and self.ledger_path.exists():
            self._load_entry()

        projected_usd = self._spent_usd + delta_usd
        projected_s2 = self._s2_calls + delta_s2

        if self.max_cost_usd is not None and projected_usd > self.max_cost_usd + _FLOAT_BUDGET_EPSILON:
            raise DoBudgetExceededError(
                f"{DoBudgetExceededError.code}: projected cost {projected_usd:.6f} USD "
                f"exceeds max_cost_usd={self.max_cost_usd:.6f} for trace {self.root_trace_id!r}"
            )
        if self.max_s2_calls is not None and projected_s2 > self.max_s2_calls:
            raise DoBudgetExceededError(
                f"{DoBudgetExceededError.code}: projected s2_calls {projected_s2} "
                f"exceeds max_s2_calls={self.max_s2_calls} for trace {self.root_trace_id!r}"
            )

        self._spent_usd = projected_usd
        self._s2_calls = projected_s2
        self._persist_entry()
        return self.snapshot()

    def snapshot(self) -> dict[str, Any]:
        """Return the current ledger state for this trace."""
        return {
            "root_trace_id": self.root_trace_id,
            "spent_usd": self._spent_usd,
            "s2_calls": self._s2_calls,
            "max_cost_usd": self.max_cost_usd,
            "max_s2_calls": self.max_s2_calls,
        }


def handle(ctx: dict[str, Any]) -> dict[str, Any]:
    """Run stack-recursion, depth, and optional cost-ledger checks on `ctx`."""
    stack_ctx = ctx.get("stack_context")
    env: MutableMapping[str, str] | None = ctx.get("env")
    stack: list[str] | None = ctx.get("stack")
    max_depth: int = ctx.get("max_depth", MAX_DO_DEPTH)
    frame_key: str | None = ctx.get("frame_key")
    verb_id: str | None = ctx.get("verb_id")

    if isinstance(stack_ctx, dict):
        if env is None and isinstance(stack_ctx.get("env"), dict):
            env = stack_ctx["env"]
        if stack is None and isinstance(stack_ctx.get("stack"), list):
            stack = stack_ctx["stack"]
        if "max_depth" in stack_ctx and "max_depth" not in ctx:
            max_depth = stack_ctx["max_depth"]
        if frame_key is None and isinstance(stack_ctx.get("frame_key"), str):
            frame_key = stack_ctx["frame_key"]
        if verb_id is None and isinstance(stack_ctx.get("verb_id"), str):
            verb_id = stack_ctx["verb_id"]
    elif isinstance(stack_ctx, list) and stack is None:
        stack = stack_ctx

    effective_env: MutableMapping[str, str] = os.environ if env is None else env
    env_frames = _parse_env_stack(effective_env.get(STACK_ENV_VAR))
    mem_frames = [item for item in stack if item] if isinstance(stack, list) else []
    current_depth = max(len(env_frames), len(mem_frames))

    if frame_key is None and verb_id is not None:
        frame_key = compute_frame_key(
            str(verb_id),
            str(ctx.get("sha256", "")),
            ctx.get("args"),
        )

    if frame_key is not None:
        try:
            with DoStackGuard(
                frame_key,
                max_depth=max_depth,
                env=effective_env,
                stack=stack if isinstance(stack, list) else None,
            ):
                pass
        except (DoCycleDetectedError, DoDepthExceededError) as exc:
            return {
                "cell": "stack_guard",
                "ok": False,
                "code": exc.code,
                "error": str(exc),
            }

    cost_ledger = ctx.get("cost_ledger")
    if isinstance(cost_ledger, DoCostLedger):
        try:
            cost_usd = ctx.get("cost_usd", 0.0)
            s2_calls = ctx.get("s2_calls", 0)
            cost_ledger.charge(cost_usd=cost_usd, s2_calls=s2_calls)
        except DoBudgetExceededError as exc:
            return {
                "cell": "stack_guard",
                "ok": False,
                "code": exc.code,
                "error": str(exc),
            }

    return {"cell": "stack_guard", "ok": True, "depth": current_depth}
