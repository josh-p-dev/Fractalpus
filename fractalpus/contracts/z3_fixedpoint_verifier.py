"""Target-agnostic formal fixed-point arithmetic equivalence and invariant verifier.

Provides exact arbitrary-precision integer rounding helpers, a Z3 SMT verification
backend (when ``z3-solver`` is installed), and a deterministic pure-Python fallback
backend for bounded exhaustive checking and edge-grid counterexample search.

All division semantics match Euclidean (floor) integer division for positive
denominators ``d > 0``, which coincides identically between Python ``//`` and
Z3 integer division ``/`` across negative, zero, and positive numerators.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

CONTRACT_VERIFY_S0_ENV_VAR = "FRACTALPUS_CONTRACT_VERIFY_S0_BIN"
_CONTRACT_VERIFY_S0_TIMEOUT_SEC = 5.0

BackendName = Literal["auto", "blood_s0", "z3", "python_fallback"]
ResolvedBackend = Literal["blood_s0", "z3", "python_fallback"]
VerdictStatus = Literal["PROVED", "COUNTEREXAMPLE", "UNKNOWN"]
RelationOp = Literal["==", "<=", ">=", "<", ">"]

_VALID_BACKENDS: frozenset[str] = frozenset({"auto", "blood_s0", "z3", "python_fallback"})
_VALID_RELATIONS: frozenset[str] = frozenset({"==", "<=", ">=", "<", ">"})

_NAMED_FORMULATIONS: frozenset[str] = frozenset(
    {
        "mul_then_div",
        "div_then_mul",
        "div_b_then_mul",
        "mul_then_floor",
        "mul_then_ceil",
        "mul_then_half_up",
        "mul_then_trunc",
        "naive_half_up",
        "scale_down_then_up",
    }
)

_SMALL_PRIMES: tuple[int, ...] = (
    2,
    3,
    5,
    7,
    11,
    13,
    17,
    19,
    23,
    29,
    31,
    37,
    41,
    43,
    47,
    53,
    59,
    61,
    67,
    71,
    73,
    79,
    83,
    89,
    97,
    101,
    127,
    251,
    257,
    509,
    997,
)

# Thresholds choosing exhaustive enumeration vs. edge-grid sampling in python_fallback.
_CONSERVATION_EXHAUSTIVE_SPAN = 10_000
_EQUIVALENCE_EXHAUSTIVE_TRIPLES = 25_000
_MONOTONICITY_EXHAUSTIVE_STEPS = 50_000

__all__ = [
    "CONTRACT_VERIFY_S0_ENV_VAR",
    "BackendName",
    "FixedPointVerdict",
    "RelationOp",
    "ResolvedBackend",
    "RoundingMode",
    "VerdictStatus",
    "blood_s0_available",
    "find_contract_verify_s0_binary",
    "int_div_round",
    "mul_div",
    "normalize_rounding_mode",
    "resolve_backend",
    "verify_conservation_invariant",
    "verify_monotonicity",
    "verify_mul_div_equivalence",
    "z3_available",
]


class RoundingMode(str, Enum):
    """Exact integer division rounding modes for positive denominators."""

    FLOOR = "FLOOR"
    CEIL = "CEIL"
    HALF_UP = "HALF_UP"
    TRUNC = "TRUNC"


@dataclass(frozen=True)
class FixedPointVerdict:
    """Result returned by fixed-point verification routines."""

    status: VerdictStatus
    backend: ResolvedBackend
    counterexample: dict[str, int] | None
    rounding_mode: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary copy of this verdict."""
        return {
            "status": self.status,
            "backend": self.backend,
            "counterexample": (
                dict(self.counterexample) if self.counterexample is not None else None
            ),
            "rounding_mode": self.rounding_mode,
            "details": dict(self.details),
        }


def normalize_rounding_mode(rounding_mode: RoundingMode | str) -> RoundingMode:
    """Normalize a rounding mode enum or case-insensitive string."""
    if isinstance(rounding_mode, RoundingMode):
        return rounding_mode
    if isinstance(rounding_mode, str):
        candidate = rounding_mode.strip().upper()
        try:
            return RoundingMode(candidate)
        except ValueError as exc:
            valid = ", ".join(m.value for m in RoundingMode)
            raise ValueError(
                f"invalid rounding_mode {rounding_mode!r}; expected one of: {valid}"
            ) from exc
    valid = ", ".join(m.value for m in RoundingMode)
    raise ValueError(
        f"invalid rounding_mode {rounding_mode!r}; expected one of: {valid}"
    )


def find_contract_verify_s0_binary() -> Path | None:
    """Locate the Pure-Blood S0 ``contract_verify_s0`` binary, or None if unavailable/disabled."""
    if CONTRACT_VERIFY_S0_ENV_VAR in os.environ:
        raw_env = os.environ.get(CONTRACT_VERIFY_S0_ENV_VAR, "").strip()
        if not raw_env:
            return None
        candidate = Path(raw_env).expanduser()
        return candidate if candidate.is_file() else None

    exe_names = (
        ("contract_verify_s0.exe", "contract_verify_s0")
        if sys.platform == "win32"
        else ("contract_verify_s0",)
    )
    repo_root = Path(__file__).resolve().parents[2]
    roots: list[Path] = [repo_root]
    cwd = Path.cwd()
    if cwd != repo_root:
        roots.append(cwd)

    rel_dirs = (
        Path("fractalpus-native") / "contract_verify_s0",
        Path("fractalpus-native") / "contract_verify_s0" / "target",
        Path("fractalpus-native") / "contract_verify_s0" / "target" / "release",
        Path("fractalpus-native") / "contract_verify_s0" / "target" / "debug",
    )
    for root in roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                candidate = root / rel_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _invoke_contract_verify_s0(cmd: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """Invoke ``contract_verify_s0 <cmd>`` with JSON stdin and parse JSON stdout.

    Returns ``None`` if the binary is unavailable, exits non-zero, times out,
    or emits invalid JSON.
    """
    binary = find_contract_verify_s0_binary()
    if binary is None:
        return None
    try:
        serialized = json.dumps(payload, allow_nan=False)
    except (ValueError, TypeError):
        return None
    try:
        proc = subprocess.run(
            [str(binary), cmd],
            input=serialized,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=_CONTRACT_VERIFY_S0_TIMEOUT_SEC,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return None
    return parsed


def blood_s0_available() -> bool:
    """Return True when the compiled Pure-Blood S0 ``contract_verify_s0`` binary is available."""
    return find_contract_verify_s0_binary() is not None


def _import_z3() -> Any | None:
    try:
        return importlib.import_module("z3")
    except Exception:  # noqa: BLE001
        return None


def z3_available() -> bool:
    """Return True when the optional ``z3-solver`` package can be imported."""
    return _import_z3() is not None


def resolve_backend(backend: BackendName = "auto") -> ResolvedBackend:
    """Resolve verification backend selection to a concrete backend name."""
    if not isinstance(backend, str) or backend not in _VALID_BACKENDS:
        raise ValueError(
            f"invalid backend {backend!r}; expected one of: auto, blood_s0, z3, python_fallback"
        )
    if backend == "python_fallback":
        return "python_fallback"
    if backend == "blood_s0":
        if blood_s0_available():
            return "blood_s0"
        raise RuntimeError(
            "blood_s0 backend requested but contract_verify_s0 binary is unavailable"
        )
    if backend == "auto" and blood_s0_available():
        return "blood_s0"
    z3_mod = _import_z3()
    if z3_mod is not None:
        return "z3"
    if backend == "z3":
        raise RuntimeError(
            "z3 backend requested but 'z3' (z3-solver) could not be imported"
        )
    return "python_fallback"


def _require_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {type(value).__name__}")  # noqa: TRY004
    return value


def _validate_range(
    bounds: tuple[int, int], name: str, *, min_low: int | None = None
) -> tuple[int, int]:
    if not isinstance(bounds, tuple) or len(bounds) != 2:
        raise ValueError(f"{name} must be a (min, max) tuple of two integers")
    low = _require_int(bounds[0], f"{name}[0]")
    high = _require_int(bounds[1], f"{name}[1]")
    if low > high:
        raise ValueError(f"{name} lower bound {low} exceeds upper bound {high}")
    if min_low is not None and low < min_low:
        raise ValueError(f"{name} lower bound must be >= {min_low}, got {low}")
    return low, high


def _validate_timeout(timeout_ms: int) -> int:
    value = _require_int(timeout_ms, "timeout_ms")
    if value < 0:
        raise ValueError(f"timeout_ms must be >= 0, got {value}")
    return value


def _validate_relation(relation: RelationOp) -> RelationOp:
    if not isinstance(relation, str) or relation not in _VALID_RELATIONS:
        raise ValueError(
            f"invalid relation {relation!r}; expected one of: ==, <=, >=, <, >"
        )
    return relation  # type: ignore[return-value]


def int_div_round(
    numerator: int,
    denominator: int,
    rounding_mode: RoundingMode | str = RoundingMode.FLOOR,
) -> int:
    """Divide ``numerator`` by positive ``denominator`` with exact integer rounding.

    All modes operate on arbitrary-precision Python integers with no floating-point
    intermediate:

    - ``FLOOR``: ``numerator // denominator`` (toward -infinity).
    - ``CEIL``: ``-((-numerator) // denominator)`` (toward +infinity).
    - ``TRUNC``: toward zero.
    - ``HALF_UP``: ``(2 * numerator + denominator) // (2 * denominator)`` (ties
      round toward +infinity for all even and odd positive denominators).
    """
    num = _require_int(numerator, "numerator")
    den = _require_int(denominator, "denominator")
    if den <= 0:
        raise ValueError(f"denominator must be > 0, got {den}")
    mode = normalize_rounding_mode(rounding_mode)
    if mode is RoundingMode.FLOOR:
        return num // den
    if mode is RoundingMode.CEIL:
        return -((-num) // den)
    if mode is RoundingMode.TRUNC:
        return num // den if num >= 0 else -((-num) // den)
    return (2 * num + den) // (2 * den)


def mul_div(
    a: int,
    b: int,
    d: int,
    rounding_mode: RoundingMode | str = RoundingMode.FLOOR,
) -> int:
    """Compute ``int_div_round(a * b, d, rounding_mode)`` in exact integer math."""
    av = _require_int(a, "a")
    bv = _require_int(b, "b")
    return int_div_round(av * bv, d, rounding_mode)


def _z3_div_round(
    numerator: Any,
    denominator: Any,
    mode: RoundingMode,
    z3_mod: Any,
) -> Any:
    """Encode exact integer rounding in Z3 using Euclidean integer division."""
    if mode is RoundingMode.FLOOR:
        return numerator / denominator
    if mode is RoundingMode.CEIL:
        return -((-numerator) / denominator)
    if mode is RoundingMode.TRUNC:
        return z3_mod.If(
            numerator >= 0, numerator / denominator, -((-numerator) / denominator)
        )
    return (2 * numerator + denominator) / (2 * denominator)


def _validate_formulation(
    spec: str | Callable[[Any, Any, Any], Any], label: str
) -> None:
    if isinstance(spec, str):
        if spec not in _NAMED_FORMULATIONS:
            valid = ", ".join(sorted(_NAMED_FORMULATIONS))
            raise ValueError(
                f"unknown {label} formulation {spec!r}; expected one of: {valid}"
            )
        return
    if callable(spec):
        return
    raise ValueError(
        f"{label} must be a supported formulation name or callable, got {type(spec).__name__}"
    )


def _eval_python_formulation(
    spec: str | Callable[[Any, Any, Any], Any],
    a: int,
    b: int,
    d: int,
    mode: RoundingMode,
) -> int:
    if callable(spec):
        return int(spec(a, b, d))
    if spec == "mul_then_div":
        return int_div_round(a * b, d, mode)
    if spec == "div_then_mul":
        return int_div_round(a, d, mode) * b
    if spec == "div_b_then_mul":
        return a * int_div_round(b, d, mode)
    if spec == "mul_then_floor":
        return int_div_round(a * b, d, RoundingMode.FLOOR)
    if spec == "mul_then_ceil":
        return int_div_round(a * b, d, RoundingMode.CEIL)
    if spec == "mul_then_half_up":
        return int_div_round(a * b, d, RoundingMode.HALF_UP)
    if spec == "mul_then_trunc":
        return int_div_round(a * b, d, RoundingMode.TRUNC)
    if spec == "naive_half_up":
        return (a * b + d // 2) // d
    if spec == "scale_down_then_up":
        return int_div_round(a, d, mode) * d
    raise ValueError(f"unknown formulation {spec!r}")


_SYMBOLIC_BRANCH_MSG = (
    "Python truthiness or branching on a symbolic Z3 expression is unsound"
)


class _UnsupportedSymbolicBranchError(TypeError):
    """Raised when a callable attempts Python branching or coercion on symbolic Z3 values."""


class _GuardedSymbolicBool:
    """Proxy wrapping a Z3 BoolRef that forbids Python truthiness and coercion."""

    __slots__ = ("_z3_mod", "raw")

    def __init__(self, raw: Any, z3_mod: Any) -> None:
        self.raw = raw
        self._z3_mod = z3_mod

    def _unwrap_bool(self, other: Any) -> Any:
        if isinstance(other, _GuardedSymbolicBool):
            return other.raw
        if isinstance(other, bool):
            return self._z3_mod.BoolVal(other)
        if self._z3_mod.is_bool(other):
            return other
        return NotImplemented

    def __bool__(self) -> bool:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __int__(self) -> int:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __float__(self) -> float:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __index__(self) -> int:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __and__(self, other: Any) -> _GuardedSymbolicBool:
        rhs = self._unwrap_bool(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self._z3_mod.And(self.raw, rhs), self._z3_mod)

    def __rand__(self, other: Any) -> _GuardedSymbolicBool:
        lhs = self._unwrap_bool(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self._z3_mod.And(lhs, self.raw), self._z3_mod)

    def __or__(self, other: Any) -> _GuardedSymbolicBool:
        rhs = self._unwrap_bool(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self._z3_mod.Or(self.raw, rhs), self._z3_mod)

    def __ror__(self, other: Any) -> _GuardedSymbolicBool:
        lhs = self._unwrap_bool(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self._z3_mod.Or(lhs, self.raw), self._z3_mod)

    def __invert__(self) -> _GuardedSymbolicBool:
        return _GuardedSymbolicBool(self._z3_mod.Not(self.raw), self._z3_mod)

    def __eq__(self, other: object) -> _GuardedSymbolicBool:  # type: ignore[override]
        rhs = self._unwrap_bool(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw == rhs, self._z3_mod)

    def __ne__(self, other: object) -> _GuardedSymbolicBool:  # type: ignore[override]
        rhs = self._unwrap_bool(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw != rhs, self._z3_mod)

    def __repr__(self) -> str:
        return f"_GuardedSymbolicBool({self.raw!r})"


class _GuardedSymbolicInt:
    """Proxy wrapping a Z3 integer expression that forbids Python branching and coercion."""

    __slots__ = ("_z3_mod", "raw")

    def __init__(self, raw: Any, z3_mod: Any) -> None:
        self.raw = raw
        self._z3_mod = z3_mod

    def _unwrap_int(self, other: Any) -> Any:
        if isinstance(other, (bool, _GuardedSymbolicBool)):
            raise TypeError("cannot combine symbolic integer with boolean expression")
        if isinstance(other, _GuardedSymbolicInt):
            return other.raw
        if isinstance(other, int) or self._z3_mod.is_arith(other):
            return other
        return NotImplemented

    def __bool__(self) -> bool:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __index__(self) -> int:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __int__(self) -> int:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __float__(self) -> float:
        raise _UnsupportedSymbolicBranchError(_SYMBOLIC_BRANCH_MSG)

    def __add__(self, other: Any) -> _GuardedSymbolicInt:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self.raw + rhs, self._z3_mod)

    def __radd__(self, other: Any) -> _GuardedSymbolicInt:
        lhs = self._unwrap_int(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(lhs + self.raw, self._z3_mod)

    def __sub__(self, other: Any) -> _GuardedSymbolicInt:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self.raw - rhs, self._z3_mod)

    def __rsub__(self, other: Any) -> _GuardedSymbolicInt:
        lhs = self._unwrap_int(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(lhs - self.raw, self._z3_mod)

    def __mul__(self, other: Any) -> _GuardedSymbolicInt:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self.raw * rhs, self._z3_mod)

    def __rmul__(self, other: Any) -> _GuardedSymbolicInt:
        lhs = self._unwrap_int(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(lhs * self.raw, self._z3_mod)

    def _z3_py_floordiv(self, lhs: Any, rhs: Any) -> Any:
        if isinstance(rhs, int) and rhs != 0:
            return lhs / rhs if rhs > 0 else (-lhs) / (-rhs)
        return self._z3_mod.If(rhs > 0, lhs / rhs, (-lhs) / (-rhs))

    def _z3_py_mod(self, lhs: Any, rhs: Any) -> Any:
        if isinstance(rhs, int) and rhs > 0:
            return lhs % rhs
        q = self._z3_py_floordiv(lhs, rhs)
        return lhs - rhs * q

    def __floordiv__(self, other: Any) -> _GuardedSymbolicInt:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self._z3_py_floordiv(self.raw, rhs), self._z3_mod)

    def __rfloordiv__(self, other: Any) -> _GuardedSymbolicInt:
        lhs = self._unwrap_int(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self._z3_py_floordiv(lhs, self.raw), self._z3_mod)

    def __truediv__(self, other: Any) -> _GuardedSymbolicInt:
        raise TypeError(
            "true division '/' is unsupported for symbolic integer verification; "
            "use '//' or named rounding formulations"
        )

    def __rtruediv__(self, other: Any) -> _GuardedSymbolicInt:
        raise TypeError(
            "true division '/' is unsupported for symbolic integer verification; "
            "use '//' or named rounding formulations"
        )

    def __mod__(self, other: Any) -> _GuardedSymbolicInt:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self._z3_py_mod(self.raw, rhs), self._z3_mod)

    def __rmod__(self, other: Any) -> _GuardedSymbolicInt:
        lhs = self._unwrap_int(other)
        if lhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicInt(self._z3_py_mod(lhs, self.raw), self._z3_mod)

    def __neg__(self) -> _GuardedSymbolicInt:
        return _GuardedSymbolicInt(-self.raw, self._z3_mod)

    def __pos__(self) -> _GuardedSymbolicInt:
        return _GuardedSymbolicInt(+self.raw, self._z3_mod)

    def __abs__(self) -> _GuardedSymbolicInt:
        return _GuardedSymbolicInt(
            self._z3_mod.If(self.raw >= 0, self.raw, -self.raw), self._z3_mod
        )

    def __eq__(self, other: object) -> _GuardedSymbolicBool:  # type: ignore[override]
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw == rhs, self._z3_mod)

    def __ne__(self, other: object) -> _GuardedSymbolicBool:  # type: ignore[override]
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw != rhs, self._z3_mod)

    def __lt__(self, other: Any) -> _GuardedSymbolicBool:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw < rhs, self._z3_mod)

    def __le__(self, other: Any) -> _GuardedSymbolicBool:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw <= rhs, self._z3_mod)

    def __gt__(self, other: Any) -> _GuardedSymbolicBool:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw > rhs, self._z3_mod)

    def __ge__(self, other: Any) -> _GuardedSymbolicBool:
        rhs = self._unwrap_int(other)
        if rhs is NotImplemented:
            return NotImplemented
        return _GuardedSymbolicBool(self.raw >= rhs, self._z3_mod)

    def __repr__(self) -> str:
        return f"_GuardedSymbolicInt({self.raw!r})"


def _wrap_symbolic_int(expr: Any, z3_mod: Any) -> _GuardedSymbolicInt:
    if isinstance(expr, _GuardedSymbolicInt):
        return expr
    return _GuardedSymbolicInt(expr, z3_mod)


def _unwrap_z3_expr(expr: Any, label: str, z3_mod: Any) -> Any:
    if isinstance(expr, (bool, _GuardedSymbolicBool)):
        raise TypeError(f"{label} returned bool instead of integer expression")
    if isinstance(expr, _GuardedSymbolicInt):
        expr = expr.raw
    if z3_mod.is_bool(expr):
        raise TypeError(f"{label} returned bool instead of integer expression")
    return expr


def _eval_z3_formulation(
    spec: str | Callable[[Any, Any, Any], Any],
    a: Any,
    b: Any,
    d: Any,
    mode: RoundingMode,
    z3_mod: Any,
) -> Any:
    if callable(spec):
        return spec(
            _wrap_symbolic_int(a, z3_mod),
            _wrap_symbolic_int(b, z3_mod),
            _wrap_symbolic_int(d, z3_mod),
        )
    if spec == "mul_then_div":
        return _z3_div_round(a * b, d, mode, z3_mod)
    if spec == "div_then_mul":
        return _z3_div_round(a, d, mode, z3_mod) * b
    if spec == "div_b_then_mul":
        return a * _z3_div_round(b, d, mode, z3_mod)
    if spec == "mul_then_floor":
        return _z3_div_round(a * b, d, RoundingMode.FLOOR, z3_mod)
    if spec == "mul_then_ceil":
        return _z3_div_round(a * b, d, RoundingMode.CEIL, z3_mod)
    if spec == "mul_then_half_up":
        return _z3_div_round(a * b, d, RoundingMode.HALF_UP, z3_mod)
    if spec == "mul_then_trunc":
        return _z3_div_round(a * b, d, RoundingMode.TRUNC, z3_mod)
    if spec == "naive_half_up":
        return (a * b + d / 2) / d
    if spec == "scale_down_then_up":
        return _z3_div_round(a, d, mode, z3_mod) * d
    raise ValueError(f"unknown formulation {spec!r}")


def _check_relation(lhs_val: int, rhs_val: int, relation: RelationOp) -> bool:
    if relation == "==":
        return lhs_val == rhs_val
    if relation == "<=":
        return lhs_val <= rhs_val
    if relation == ">=":
        return lhs_val >= rhs_val
    if relation == "<":
        return lhs_val < rhs_val
    return lhs_val > rhs_val


def _z3_relation_violation(lhs_expr: Any, rhs_expr: Any, relation: RelationOp) -> Any:
    if relation == "==":
        return lhs_expr != rhs_expr
    if relation == "<=":
        return lhs_expr > rhs_expr
    if relation == ">=":
        return lhs_expr < rhs_expr
    if relation == "<":
        return lhs_expr >= rhs_expr
    return lhs_expr <= rhs_expr


def _z3_int_val(model: Any, expr: Any, default: int | None = None) -> int:
    evaluated = model.evaluate(expr, model_completion=True)
    if hasattr(evaluated, "as_long"):
        return int(evaluated.as_long())
    if default is not None:
        return default
    return int(str(evaluated))


def _format_mode_label(lhs_mode: RoundingMode, rhs_mode: RoundingMode) -> str:
    if lhs_mode is rhs_mode:
        return lhs_mode.value
    return f"{lhs_mode.value}|{rhs_mode.value}"


def _sample_candidates(
    low: int,
    high: int,
    *,
    extra: Sequence[int] = (),
    even_samples: int = 16,
) -> list[int]:
    """Generate a deduplicated sorted set of edge-rich candidates inside [low, high]."""
    points: set[int] = {low, high}
    for offset in (1, 2):
        points.add(low + offset)
        points.add(high - offset)
    for base in (-2, -1, 0, 1, 2):
        points.add(base)
    for value in extra:
        points.add(value)
    max_abs = max(abs(low), abs(high))
    power = 1
    while power <= max_abs:
        for signed in (power, -power):
            points.add(signed - 1)
            points.add(signed)
            points.add(signed + 1)
        if power > (max_abs // 2 + 1):
            break
        power *= 2
    for prime in _SMALL_PRIMES:
        if prime <= max_abs + 1:
            points.add(prime)
            points.add(-prime)
    span = high - low
    if span > 0 and even_samples > 1:
        for idx in range(even_samples):
            points.add(low + (span * idx) // (even_samples - 1))
    return sorted(p for p in points if low <= p <= high)


def _conservation_candidates(
    total_min: int, total_max: int, denom: int
) -> tuple[list[int], bool]:
    span = total_max - total_min + 1
    if span <= _CONSERVATION_EXHAUSTIVE_SPAN + 1:
        return list(range(total_min, total_max + 1)), True
    extra: list[int] = []
    for base in (denom - 2, denom - 1, denom, denom + 1, denom + 2):
        extra.append(base)
        extra.append(-base)
    for anchor in (total_min, 0, total_max):
        if denom > 0:
            q = anchor // denom
            for dq in (-1, 0, 1):
                mult = (q + dq) * denom
                extra.extend((mult - 1, mult, mult + 1))
    span_len = total_max - total_min
    sample_count = 200
    for idx in range(sample_count):
        sample = total_min + (span_len * idx) // (sample_count - 1)
        extra.append(sample)
        if denom > 0:
            mult = (sample // denom) * denom
            extra.extend((mult - 1, mult, mult + 1))
    candidates = _sample_candidates(total_min, total_max, extra=extra, even_samples=0)
    return candidates, False


def _conservation_counterexample(
    total: int,
    weights: tuple[int, ...],
    denom: int,
    mode: RoundingMode,
) -> dict[str, int]:
    parts = [int_div_round(total * w, denom, mode) for w in weights]
    parts_sum = sum(parts)
    ce: dict[str, int] = {
        "total": total,
        "parts_sum": parts_sum,
        "dust": total - parts_sum,
    }
    for idx, part in enumerate(parts):
        ce[f"part_{idx}"] = part
    return ce


def _s0_int_field(payload: dict[str, Any], key: str) -> int | None:
    val = payload.get(key)
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    return val


def _parse_s0_verdict(
    s0_resp: dict[str, Any] | None,
    ce_key_map: dict[str, str],
    *,
    parts_key: str | None = None,
) -> tuple[VerdictStatus, dict[str, int] | None, int] | None:
    """Validate and extract a ``(status, counterexample, checked_points)`` tuple from S0.

    Returns ``None`` when the S0 payload is missing, contradictory, or malformed.
    """
    if not isinstance(s0_resp, dict):
        return None
    status = s0_resp.get("status")
    if status not in ("PROVED", "COUNTEREXAMPLE"):
        return None
    has_ce = s0_resp.get("has_counterexample")
    if status == "PROVED" and has_ce is True:
        return None
    if status == "COUNTEREXAMPLE" and has_ce is not True:
        return None
    ce: dict[str, int] | None = None
    if status == "COUNTEREXAMPLE":
        ce = {}
        for out_key, raw_key in ce_key_map.items():
            parsed_val = _s0_int_field(s0_resp, raw_key)
            if parsed_val is None:
                return None
            ce[out_key] = parsed_val
        if parts_key is not None and parts_key in s0_resp:
            raw_parts = s0_resp[parts_key]
            if not isinstance(raw_parts, list):
                return None
            for idx, part in enumerate(raw_parts):
                if isinstance(part, bool) or not isinstance(part, int):
                    return None
                ce[f"part_{idx}"] = part
    raw_checked = s0_resp.get("checked_points", 0)
    if isinstance(raw_checked, bool) or not isinstance(raw_checked, int) or raw_checked < 0:
        return None
    return status, ce, raw_checked  # type: ignore[return-value]


def _resolve_weights(
    weights: Sequence[int] | None,
    num_parts: int | None,
    weight_sum_override: int | None,
) -> tuple[tuple[int, ...], int]:
    if weights is None:
        count = 2 if num_parts is None else _require_int(num_parts, "num_parts")
        if count <= 0:
            raise ValueError(f"num_parts must be > 0, got {count}")
        resolved_weights = tuple(1 for _ in range(count))
    else:
        if isinstance(weights, (str, bytes, bytearray)):
            raise ValueError(
                f"weights must be a sequence of integers, got {type(weights).__name__}"
            )
        if num_parts is not None:
            expected = _require_int(num_parts, "num_parts")
            if expected != len(weights):
                raise ValueError(
                    f"num_parts ({expected}) does not match len(weights) ({len(weights)})"
                )
        resolved_weights = tuple(
            _require_int(w, f"weights[{i}]") for i, w in enumerate(weights)
        )
        if not resolved_weights:
            raise ValueError("weights must not be empty")
        if any(w < 0 for w in resolved_weights):
            raise ValueError("weights must be non-negative integers")
        if sum(resolved_weights) <= 0:
            raise ValueError("sum of weights must be > 0")
    denom = (
        sum(resolved_weights)
        if weight_sum_override is None
        else _require_int(weight_sum_override, "weight_sum_override")
    )
    if denom <= 0:
        raise ValueError(f"denominator must be > 0, got {denom}")
    return resolved_weights, denom


def verify_conservation_invariant(
    total_min: int = 0,
    total_max: int = 1000,
    weights: Sequence[int] | None = None,
    num_parts: int | None = None,
    max_dust: int = 0,
    allow_over_allocation: bool = True,
    rounding_mode: RoundingMode | str = RoundingMode.FLOOR,
    weight_sum_override: int | None = None,
    backend: BackendName = "auto",
    timeout_ms: int = 5000,
) -> FixedPointVerdict:
    """Verify proportional split conservation over ``total in [total_min, total_max]``.

    Checks that for ``part_i = int_div_round(total * w_i, denom, rounding_mode)``:
    - ``abs(total - sum(parts)) <= max_dust``
    - and if ``not allow_over_allocation``, ``sum(parts) <= total``.
    """
    t_min, t_max = _validate_range((total_min, total_max), "total_range")
    dust_limit = _require_int(max_dust, "max_dust")
    if dust_limit < 0:
        raise ValueError(f"max_dust must be >= 0, got {dust_limit}")
    timeout = _validate_timeout(timeout_ms)
    mode = normalize_rounding_mode(rounding_mode)
    resolved_weights, denom = _resolve_weights(weights, num_parts, weight_sum_override)
    resolved_backend = resolve_backend(backend)

    base_details: dict[str, Any] = {
        "total_range": [t_min, t_max],
        "weights": list(resolved_weights),
        "denominator": denom,
        "max_dust": dust_limit,
        "allow_over_allocation": bool(allow_over_allocation),
    }

    if resolved_backend == "blood_s0":
        s0_resp = _invoke_contract_verify_s0(
            "verify-conservation",
            {
                "total_min": t_min,
                "total_max": t_max,
                "weights": list(resolved_weights),
                "denominator": denom,
                "max_dust": dust_limit,
                "allow_over_allocation": bool(allow_over_allocation),
                "rounding_mode": mode.value,
            },
        )
        parsed_s0 = _parse_s0_verdict(
            s0_resp,
            {"total": "ce_total", "parts_sum": "ce_parts_sum", "dust": "ce_dust"},
            parts_key="ce_parts",
        )
        if parsed_s0 is not None:
            status, ce, checked_points = parsed_s0
            merged_details = {
                **base_details,
                "bounded_exhaustive": bool(s0_resp.get("bounded_exhaustive", False))
                if isinstance(s0_resp, dict)
                else False,
                "checked_points": checked_points,
            }
            return FixedPointVerdict(
                status=status,
                backend="blood_s0",
                counterexample=ce,
                rounding_mode=mode.value,
                details=merged_details,
            )
        if backend == "blood_s0":
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="blood_s0",
                counterexample=None,
                rounding_mode=mode.value,
                details={
                    **base_details,
                    "reason": (
                        s0_resp.get("reason", "s0_unknown")
                        if isinstance(s0_resp, dict)
                        else "s0_invocation_failed"
                    ),
                    "bounded_exhaustive": False,
                },
            )
        resolved_backend = "z3" if _import_z3() is not None else "python_fallback"

    if resolved_backend == "z3":
        z3_mod = importlib.import_module("z3")
        solver = z3_mod.Solver()
        if timeout > 0:
            solver.set("timeout", timeout)
        total = z3_mod.Int("total")
        solver.add(total >= t_min, total <= t_max)
        part_exprs = [
            _z3_div_round(total * w, denom, mode, z3_mod) for w in resolved_weights
        ]
        parts_sum_expr = (
            part_exprs[0] if len(part_exprs) == 1 else z3_mod.Sum(part_exprs)
        )
        dust_expr = total - parts_sum_expr
        violations = [dust_expr > dust_limit, dust_expr < -dust_limit]
        if not allow_over_allocation:
            violations.append(parts_sum_expr > total)
        solver.add(z3_mod.Or(*violations))
        result = solver.check()
        if result == z3_mod.unsat:
            return FixedPointVerdict(
                status="PROVED",
                backend="z3",
                counterexample=None,
                rounding_mode=mode.value,
                details={**base_details, "bounded_exhaustive": True},
            )
        if result == z3_mod.sat:
            model = solver.model()
            total_val = _z3_int_val(model, total)
            ce = _conservation_counterexample(total_val, resolved_weights, denom, mode)
            return FixedPointVerdict(
                status="COUNTEREXAMPLE",
                backend="z3",
                counterexample=ce,
                rounding_mode=mode.value,
                details={**base_details, "bounded_exhaustive": False},
            )
        return FixedPointVerdict(
            status="UNKNOWN",
            backend="z3",
            counterexample=None,
            rounding_mode=mode.value,
            details={
                **base_details,
                "reason": str(solver.reason_unknown()),
                "bounded_exhaustive": False,
            },
        )

    candidates, exhaustive = _conservation_candidates(t_min, t_max, denom)
    checked = 0
    for total_val in candidates:
        checked += 1
        parts = [int_div_round(total_val * w, denom, mode) for w in resolved_weights]
        parts_sum = sum(parts)
        dust = total_val - parts_sum
        violated = abs(dust) > dust_limit or (
            not allow_over_allocation and parts_sum > total_val
        )
        if violated:
            ce = _conservation_counterexample(total_val, resolved_weights, denom, mode)
            return FixedPointVerdict(
                status="COUNTEREXAMPLE",
                backend="python_fallback",
                counterexample=ce,
                rounding_mode=mode.value,
                details={
                    **base_details,
                    "bounded_exhaustive": exhaustive,
                    "checked_points": checked,
                },
            )
    return FixedPointVerdict(
        status="PROVED" if exhaustive else "UNKNOWN",
        backend="python_fallback",
        counterexample=None,
        rounding_mode=mode.value,
        details={
            **base_details,
            "bounded_exhaustive": exhaustive,
            "checked_points": checked,
            **(
                {}
                if exhaustive
                else {"reason": "non_exhaustive_fallback_no_counterexample"}
            ),
        },
    )


def _equivalence_candidates(
    a_min: int,
    a_max: int,
    b_min: int,
    b_max: int,
    d_min: int,
    d_max: int,
) -> tuple[list[int], list[int], list[int], list[tuple[int, int, int]], bool]:
    a_span = a_max - a_min + 1
    b_span = b_max - b_min + 1
    d_span = d_max - d_min + 1
    if a_span * b_span * d_span <= _EQUIVALENCE_EXHAUSTIVE_TRIPLES:
        a_vals = list(range(a_min, a_max + 1))
        b_vals = list(range(b_min, b_max + 1))
        d_vals = list(range(d_min, d_max + 1))
        return a_vals, b_vals, d_vals, [], True
    d_vals = _sample_candidates(d_min, d_max, even_samples=12)
    a_vals = _sample_candidates(a_min, a_max, even_samples=12)
    b_vals = _sample_candidates(b_min, b_max, even_samples=12)
    targeted: list[tuple[int, int, int]] = []
    for d in d_vals:
        half = d // 2
        edge_values = (
            half - 1,
            half,
            half + 1,
            -(half + 1),
            -half,
            d - 1,
            d,
            d + 1,
            -(d + 1),
            -d,
            -(d - 1),
            2 * d - 1,
            2 * d + 1,
        )
        edge_a = [v for v in edge_values if a_min <= v <= a_max]
        edge_b = [v for v in edge_values if b_min <= v <= b_max]
        for av in edge_a:
            for bv in (b_min, 0, 1, 2, b_max):
                if b_min <= bv <= b_max:
                    targeted.append((av, bv, d))
            for bv in edge_b[:4]:
                targeted.append((av, bv, d))
        for bv in edge_b:
            for av in (a_min, 0, 1, 2, a_max):
                if a_min <= av <= a_max:
                    targeted.append((av, bv, d))
    return a_vals, b_vals, d_vals, targeted, False


def _formulation_label(spec: str | Callable[[Any, Any, Any], Any]) -> str:
    if isinstance(spec, str):
        return spec
    return getattr(spec, "__name__", repr(spec))


def verify_mul_div_equivalence(
    lhs: str | Callable[[Any, Any, Any], Any] = "mul_then_div",
    rhs: str | Callable[[Any, Any, Any], Any] = "div_then_mul",
    relation: RelationOp = "==",
    a_range: tuple[int, int] = (0, 1000),
    b_range: tuple[int, int] = (0, 1000),
    d_range: tuple[int, int] = (1, 100),
    rounding_mode: RoundingMode | str = RoundingMode.FLOOR,
    lhs_rounding: RoundingMode | str | None = None,
    rhs_rounding: RoundingMode | str | None = None,
    backend: BackendName = "auto",
    timeout_ms: int = 5000,
) -> FixedPointVerdict:
    """Verify ``lhs(a, b, d) <relation> rhs(a, b, d)`` over bounded integer domains."""
    _validate_formulation(lhs, "lhs")
    _validate_formulation(rhs, "rhs")
    rel = _validate_relation(relation)
    a_min, a_max = _validate_range(a_range, "a_range")
    b_min, b_max = _validate_range(b_range, "b_range")
    d_min, d_max = _validate_range(d_range, "d_range", min_low=1)
    timeout = _validate_timeout(timeout_ms)
    base_mode = normalize_rounding_mode(rounding_mode)
    eff_lhs_mode = (
        normalize_rounding_mode(lhs_rounding) if lhs_rounding is not None else base_mode
    )
    eff_rhs_mode = (
        normalize_rounding_mode(rhs_rounding) if rhs_rounding is not None else base_mode
    )
    mode_label = _format_mode_label(eff_lhs_mode, eff_rhs_mode)
    resolved_backend = resolve_backend(backend)

    base_details: dict[str, Any] = {
        "lhs": _formulation_label(lhs),
        "rhs": _formulation_label(rhs),
        "relation": rel,
        "a_range": [a_min, a_max],
        "b_range": [b_min, b_max],
        "d_range": [d_min, d_max],
        "lhs_rounding": eff_lhs_mode.value,
        "rhs_rounding": eff_rhs_mode.value,
    }

    if resolved_backend == "blood_s0":
        if isinstance(lhs, str) and isinstance(rhs, str):
            s0_resp = _invoke_contract_verify_s0(
                "verify-equivalence",
                {
                    "lhs": lhs,
                    "rhs": rhs,
                    "relation": rel,
                    "a_min": a_min,
                    "a_max": a_max,
                    "b_min": b_min,
                    "b_max": b_max,
                    "d_min": d_min,
                    "d_max": d_max,
                    "lhs_rounding": eff_lhs_mode.value,
                    "rhs_rounding": eff_rhs_mode.value,
                },
            )
            parsed_s0 = _parse_s0_verdict(
                s0_resp,
                {
                    "a": "ce_a",
                    "b": "ce_b",
                    "d": "ce_d",
                    "lhs": "ce_lhs",
                    "rhs": "ce_rhs",
                },
            )
            if parsed_s0 is not None:
                status, ce, checked_points = parsed_s0
                merged_details = {
                    **base_details,
                    "bounded_exhaustive": bool(s0_resp.get("bounded_exhaustive", False))
                    if isinstance(s0_resp, dict)
                    else False,
                    "checked_points": checked_points,
                }
                return FixedPointVerdict(
                    status=status,
                    backend="blood_s0",
                    counterexample=ce,
                    rounding_mode=mode_label,
                    details=merged_details,
                )
        if backend == "blood_s0":
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="blood_s0",
                counterexample=None,
                rounding_mode=mode_label,
                details={
                    **base_details,
                    "reason": "s0_unsupported_or_unknown",
                    "bounded_exhaustive": False,
                },
            )
        resolved_backend = "z3" if _import_z3() is not None else "python_fallback"

    if resolved_backend == "z3":
        z3_mod = importlib.import_module("z3")
        solver = z3_mod.Solver()
        if timeout > 0:
            solver.set("timeout", timeout)
        if a_min == a_max:
            a_sym = z3_mod.IntVal(a_min)
        else:
            a_sym = z3_mod.Int("a")
            solver.add(a_sym >= a_min, a_sym <= a_max)
        if b_min == b_max:
            b_sym = z3_mod.IntVal(b_min)
        else:
            b_sym = z3_mod.Int("b")
            solver.add(b_sym >= b_min, b_sym <= b_max)
        if d_min == d_max:
            d_sym = z3_mod.IntVal(d_min)
        else:
            d_sym = z3_mod.Int("d")
            solver.add(d_sym >= d_min, d_sym <= d_max)
        try:
            lhs_expr = _unwrap_z3_expr(
                _eval_z3_formulation(lhs, a_sym, b_sym, d_sym, eff_lhs_mode, z3_mod),
                "formulation",
                z3_mod,
            )
            rhs_expr = _unwrap_z3_expr(
                _eval_z3_formulation(rhs, a_sym, b_sym, d_sym, eff_rhs_mode, z3_mod),
                "formulation",
                z3_mod,
            )
            solver.add(_z3_relation_violation(lhs_expr, rhs_expr, rel))
        except _UnsupportedSymbolicBranchError as exc:
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="z3",
                counterexample=None,
                rounding_mode=mode_label,
                details={
                    **base_details,
                    "reason": "unsupported_symbolic_branch",
                    "error": f"{type(exc).__name__}: {exc}",
                    "bounded_exhaustive": False,
                },
            )
        except (TypeError, z3_mod.Z3Exception) as exc:
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="z3",
                counterexample=None,
                rounding_mode=mode_label,
                details={
                    **base_details,
                    "reason": "z3_expression_error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "bounded_exhaustive": False,
                },
            )
        result = solver.check()
        if result == z3_mod.unsat:
            return FixedPointVerdict(
                status="PROVED",
                backend="z3",
                counterexample=None,
                rounding_mode=mode_label,
                details={**base_details, "bounded_exhaustive": True},
            )
        if result == z3_mod.sat:
            model = solver.model()
            a_val = a_min if a_min == a_max else _z3_int_val(model, a_sym)
            b_val = b_min if b_min == b_max else _z3_int_val(model, b_sym)
            d_val = d_min if d_min == d_max else _z3_int_val(model, d_sym)
            try:
                lhs_val = _eval_python_formulation(
                    lhs, a_val, b_val, d_val, eff_lhs_mode
                )
                rhs_val = _eval_python_formulation(
                    rhs, a_val, b_val, d_val, eff_rhs_mode
                )
            except Exception:  # noqa: BLE001
                lhs_val = _z3_int_val(model, lhs_expr)
                rhs_val = _z3_int_val(model, rhs_expr)
            return FixedPointVerdict(
                status="COUNTEREXAMPLE",
                backend="z3",
                counterexample={
                    "a": a_val,
                    "b": b_val,
                    "d": d_val,
                    "lhs": lhs_val,
                    "rhs": rhs_val,
                },
                rounding_mode=mode_label,
                details={**base_details, "bounded_exhaustive": False},
            )
        return FixedPointVerdict(
            status="UNKNOWN",
            backend="z3",
            counterexample=None,
            rounding_mode=mode_label,
            details={
                **base_details,
                "reason": str(solver.reason_unknown()),
                "bounded_exhaustive": False,
            },
        )

    a_vals, b_vals, d_vals, targeted, exhaustive = _equivalence_candidates(
        a_min, a_max, b_min, b_max, d_min, d_max
    )
    checked = 0
    seen: set[tuple[int, int, int]] = set()
    for av, bv, dv in targeted:
        triple = (av, bv, dv)
        if triple in seen:
            continue
        seen.add(triple)
        checked += 1
        lhs_val = _eval_python_formulation(lhs, av, bv, dv, eff_lhs_mode)
        rhs_val = _eval_python_formulation(rhs, av, bv, dv, eff_rhs_mode)
        if not _check_relation(lhs_val, rhs_val, rel):
            return FixedPointVerdict(
                status="COUNTEREXAMPLE",
                backend="python_fallback",
                counterexample={
                    "a": av,
                    "b": bv,
                    "d": dv,
                    "lhs": lhs_val,
                    "rhs": rhs_val,
                },
                rounding_mode=mode_label,
                details={
                    **base_details,
                    "bounded_exhaustive": exhaustive,
                    "checked_points": checked,
                },
            )
    for dv in d_vals:
        for av in a_vals:
            for bv in b_vals:
                if not exhaustive:
                    triple = (av, bv, dv)
                    if triple in seen:
                        continue
                    seen.add(triple)
                checked += 1
                lhs_val = _eval_python_formulation(lhs, av, bv, dv, eff_lhs_mode)
                rhs_val = _eval_python_formulation(rhs, av, bv, dv, eff_rhs_mode)
                if not _check_relation(lhs_val, rhs_val, rel):
                    return FixedPointVerdict(
                        status="COUNTEREXAMPLE",
                        backend="python_fallback",
                        counterexample={
                            "a": av,
                            "b": bv,
                            "d": dv,
                            "lhs": lhs_val,
                            "rhs": rhs_val,
                        },
                        rounding_mode=mode_label,
                        details={
                            **base_details,
                            "bounded_exhaustive": exhaustive,
                            "checked_points": checked,
                        },
                    )
    return FixedPointVerdict(
        status="PROVED" if exhaustive else "UNKNOWN",
        backend="python_fallback",
        counterexample=None,
        rounding_mode=mode_label,
        details={
            **base_details,
            "bounded_exhaustive": exhaustive,
            "checked_points": checked,
            **(
                {}
                if exhaustive
                else {"reason": "non_exhaustive_fallback_no_counterexample"}
            ),
        },
    )


def verify_monotonicity(
    operation: str | Callable[[Any, Any, Any], Any] = "mul_then_div",
    x_range: tuple[int, int] = (0, 1000),
    b_value: int | None = None,
    d_value: int | None = None,
    b_range: tuple[int, int] = (0, 1000),
    d_range: tuple[int, int] = (1, 100),
    rounding_mode: RoundingMode | str = RoundingMode.FLOOR,
    backend: BackendName = "auto",
    timeout_ms: int = 5000,
) -> FixedPointVerdict:
    """Verify non-decreasing monotonicity ``op(x1, b, d) <= op(x2, b, d)`` for ``x1 <= x2``."""
    _validate_formulation(operation, "operation")
    x_min, x_max = _validate_range(x_range, "x_range")
    eff_b_range = (
        (_require_int(b_value, "b_value"), _require_int(b_value, "b_value"))
        if b_value is not None
        else b_range
    )
    eff_d_range = (
        (_require_int(d_value, "d_value"), _require_int(d_value, "d_value"))
        if d_value is not None
        else d_range
    )
    b_min, b_max = _validate_range(eff_b_range, "b_range")
    d_min, d_max = _validate_range(eff_d_range, "d_range", min_low=1)
    timeout = _validate_timeout(timeout_ms)
    mode = normalize_rounding_mode(rounding_mode)
    resolved_backend = resolve_backend(backend)

    base_details: dict[str, Any] = {
        "operation": _formulation_label(operation),
        "x_range": [x_min, x_max],
        "b_range": [b_min, b_max],
        "d_range": [d_min, d_max],
    }

    if resolved_backend == "blood_s0":
        if isinstance(operation, str):
            s0_resp = _invoke_contract_verify_s0(
                "verify-monotonicity",
                {
                    "operation": operation,
                    "x_min": x_min,
                    "x_max": x_max,
                    "b_min": b_min,
                    "b_max": b_max,
                    "d_min": d_min,
                    "d_max": d_max,
                    "rounding_mode": mode.value,
                },
            )
            parsed_s0 = _parse_s0_verdict(
                s0_resp,
                {
                    "x1": "ce_x1",
                    "x2": "ce_x2",
                    "b": "ce_b",
                    "d": "ce_d",
                    "y1": "ce_y1",
                    "y2": "ce_y2",
                },
            )
            if parsed_s0 is not None:
                status, ce, checked_points = parsed_s0
                merged_details = {
                    **base_details,
                    "bounded_exhaustive": bool(s0_resp.get("bounded_exhaustive", False))
                    if isinstance(s0_resp, dict)
                    else False,
                    "checked_points": checked_points,
                }
                return FixedPointVerdict(
                    status=status,
                    backend="blood_s0",
                    counterexample=ce,
                    rounding_mode=mode.value,
                    details=merged_details,
                )
        if backend == "blood_s0":
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="blood_s0",
                counterexample=None,
                rounding_mode=mode.value,
                details={
                    **base_details,
                    "reason": "s0_unsupported_or_unknown",
                    "bounded_exhaustive": False,
                },
            )
        resolved_backend = "z3" if _import_z3() is not None else "python_fallback"

    if resolved_backend == "z3":
        z3_mod = importlib.import_module("z3")
        solver = z3_mod.Solver()
        if timeout > 0:
            solver.set("timeout", timeout)
        x1 = z3_mod.Int("x1")
        x2 = z3_mod.Int("x2")
        solver.add(x_min <= x1, x1 <= x2, x2 <= x_max)
        if b_min == b_max:
            b_sym = z3_mod.IntVal(b_min)
        else:
            b_sym = z3_mod.Int("b")
            solver.add(b_sym >= b_min, b_sym <= b_max)
        if d_min == d_max:
            d_sym = z3_mod.IntVal(d_min)
        else:
            d_sym = z3_mod.Int("d")
            solver.add(d_sym >= d_min, d_sym <= d_max)
        try:
            y1_expr = _unwrap_z3_expr(
                _eval_z3_formulation(operation, x1, b_sym, d_sym, mode, z3_mod),
                "operation",
                z3_mod,
            )
            y2_expr = _unwrap_z3_expr(
                _eval_z3_formulation(operation, x2, b_sym, d_sym, mode, z3_mod),
                "operation",
                z3_mod,
            )
            solver.add(y1_expr > y2_expr)
        except _UnsupportedSymbolicBranchError as exc:
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="z3",
                counterexample=None,
                rounding_mode=mode.value,
                details={
                    **base_details,
                    "reason": "unsupported_symbolic_branch",
                    "error": f"{type(exc).__name__}: {exc}",
                    "bounded_exhaustive": False,
                },
            )
        except (TypeError, z3_mod.Z3Exception) as exc:
            return FixedPointVerdict(
                status="UNKNOWN",
                backend="z3",
                counterexample=None,
                rounding_mode=mode.value,
                details={
                    **base_details,
                    "reason": "z3_expression_error",
                    "error": f"{type(exc).__name__}: {exc}",
                    "bounded_exhaustive": False,
                },
            )
        result = solver.check()
        if result == z3_mod.unsat:
            return FixedPointVerdict(
                status="PROVED",
                backend="z3",
                counterexample=None,
                rounding_mode=mode.value,
                details={**base_details, "bounded_exhaustive": True},
            )
        if result == z3_mod.sat:
            model = solver.model()
            x1_val = _z3_int_val(model, x1)
            x2_val = _z3_int_val(model, x2)
            b_val = b_min if b_min == b_max else _z3_int_val(model, b_sym)
            d_val = d_min if d_min == d_max else _z3_int_val(model, d_sym)
            try:
                y1_val = _eval_python_formulation(operation, x1_val, b_val, d_val, mode)
                y2_val = _eval_python_formulation(operation, x2_val, b_val, d_val, mode)
            except Exception:  # noqa: BLE001
                y1_val = _z3_int_val(model, y1_expr)
                y2_val = _z3_int_val(model, y2_expr)
            return FixedPointVerdict(
                status="COUNTEREXAMPLE",
                backend="z3",
                counterexample={
                    "x1": x1_val,
                    "x2": x2_val,
                    "b": b_val,
                    "d": d_val,
                    "y1": y1_val,
                    "y2": y2_val,
                },
                rounding_mode=mode.value,
                details={**base_details, "bounded_exhaustive": False},
            )
        return FixedPointVerdict(
            status="UNKNOWN",
            backend="z3",
            counterexample=None,
            rounding_mode=mode.value,
            details={
                **base_details,
                "reason": str(solver.reason_unknown()),
                "bounded_exhaustive": False,
            },
        )

    x_span = x_max - x_min + 1
    b_span = b_max - b_min + 1
    d_span = d_max - d_min + 1
    adj_steps = max(1, x_span - 1) * b_span * d_span
    exhaustive = adj_steps <= _MONOTONICITY_EXHAUSTIVE_STEPS

    checked = 0
    if exhaustive:
        for dv in range(d_min, d_max + 1):
            for bv in range(b_min, b_max + 1):
                prev_x = x_min
                prev_y = _eval_python_formulation(operation, prev_x, bv, dv, mode)
                checked += 1
                for cur_x in range(x_min + 1, x_max + 1):
                    cur_y = _eval_python_formulation(operation, cur_x, bv, dv, mode)
                    checked += 1
                    if prev_y > cur_y:
                        return FixedPointVerdict(
                            status="COUNTEREXAMPLE",
                            backend="python_fallback",
                            counterexample={
                                "x1": prev_x,
                                "x2": cur_x,
                                "b": bv,
                                "d": dv,
                                "y1": prev_y,
                                "y2": cur_y,
                            },
                            rounding_mode=mode.value,
                            details={
                                **base_details,
                                "bounded_exhaustive": True,
                                "checked_points": checked,
                            },
                        )
                    prev_x, prev_y = cur_x, cur_y
        return FixedPointVerdict(
            status="PROVED",
            backend="python_fallback",
            counterexample=None,
            rounding_mode=mode.value,
            details={
                **base_details,
                "bounded_exhaustive": True,
                "checked_points": checked,
            },
        )

    b_vals = _sample_candidates(b_min, b_max, even_samples=10)
    d_vals = _sample_candidates(d_min, d_max, even_samples=10)
    for dv in d_vals:
        x_extra = (dv - 1, dv, dv + 1, -(dv + 1), -dv, -(dv - 1))
        x_vals = _sample_candidates(x_min, x_max, extra=x_extra, even_samples=16)
        for bv in b_vals:
            for xv in x_vals:
                if xv + 1 <= x_max:
                    y1 = _eval_python_formulation(operation, xv, bv, dv, mode)
                    y2 = _eval_python_formulation(operation, xv + 1, bv, dv, mode)
                    checked += 1
                    if y1 > y2:
                        return FixedPointVerdict(
                            status="COUNTEREXAMPLE",
                            backend="python_fallback",
                            counterexample={
                                "x1": xv,
                                "x2": xv + 1,
                                "b": bv,
                                "d": dv,
                                "y1": y1,
                                "y2": y2,
                            },
                            rounding_mode=mode.value,
                            details={
                                **base_details,
                                "bounded_exhaustive": False,
                                "checked_points": checked,
                            },
                        )
            y_cache = [
                (xv, _eval_python_formulation(operation, xv, bv, dv, mode))
                for xv in x_vals
            ]
            for i in range(len(y_cache)):
                x1, y1 = y_cache[i]
                for j in range(i + 1, len(y_cache)):
                    x2, y2 = y_cache[j]
                    checked += 1
                    if y1 > y2:
                        return FixedPointVerdict(
                            status="COUNTEREXAMPLE",
                            backend="python_fallback",
                            counterexample={
                                "x1": x1,
                                "x2": x2,
                                "b": bv,
                                "d": dv,
                                "y1": y1,
                                "y2": y2,
                            },
                            rounding_mode=mode.value,
                            details={
                                **base_details,
                                "bounded_exhaustive": False,
                                "checked_points": checked,
                            },
                        )
    return FixedPointVerdict(
        status="UNKNOWN",
        backend="python_fallback",
        counterexample=None,
        rounding_mode=mode.value,
        details={
            **base_details,
            "bounded_exhaustive": False,
            "checked_points": checked,
            "reason": "non_exhaustive_fallback_no_counterexample",
        },
    )
