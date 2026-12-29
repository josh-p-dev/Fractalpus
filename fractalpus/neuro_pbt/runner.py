"""Zero-dependency Property-Based Testing Runner & PGS-Inspired Counterexample Shrinker."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
import copy
from dataclasses import dataclass, fields as dc_fields, is_dataclass
import importlib
import importlib.util
import inspect
import json
import math
from pathlib import Path
import random
import sys
import tempfile
import time
import types
from typing import Any

from fractalpus.neuro_pbt.synthesizer import InvariantSpec, synthesize_invariants

_BOUNDARY_INTS: tuple[int, ...] = (0, 1, -1, 2, -2, 7, -7, 42, -42, 1024, -1024)
_BOUNDARY_FLOATS: tuple[float, ...] = (0.0, 1.0, -1.0, 0.5, -0.5, 1e-6, -1e-6, 1e6, -1e6)
_BOUNDARY_STRS: tuple[str, ...] = ("", "a", " ", "  hello  ", "AbC", "0", "é🚀", "line1\nline2")
_ALPHABET = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-"
_FLOAT_SHRINK_EPS = 1e-12


def _json_safe(obj: Any) -> Any:
    """Convert arbitrary values into strictly RFC-8259 JSON-safe representations."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if math.isnan(obj):
            return "NaN"
        if math.isinf(obj):
            return "Infinity" if obj > 0 else "-Infinity"
        return obj
    if isinstance(obj, (bytes, bytearray)):
        return obj.hex()
    if isinstance(obj, dict):
        return {str(k): _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(x) for x in obj]
    if isinstance(obj, (set, frozenset)):
        items = [_json_safe(x) for x in obj]
        return sorted(items, key=lambda x: json.dumps(x, sort_keys=True, allow_nan=False))
    return repr(obj)


@dataclass(frozen=True)
class ShrinkResult:
    """Result of structurally shrinking a failing counterexample."""

    original_input: dict[str, Any]
    minimal_counterexample: dict[str, Any]
    shrink_steps: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_input": _json_safe(self.original_input),
            "minimal_counterexample": _json_safe(self.minimal_counterexample),
            "shrink_steps": self.shrink_steps,
        }


@dataclass(frozen=True)
class Counterexample:
    """A failing invariant witness with both original and 1-minimal shrunk inputs."""

    spec_name: str
    kind: str
    error: str
    original_input: dict[str, Any]
    minimal_counterexample: dict[str, Any]
    shrink_steps: int
    seed: int | None = None
    trial_index: int | None = None
    predicate_expr: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec_name": self.spec_name,
            "kind": self.kind,
            "error": self.error,
            "original_input": _json_safe(self.original_input),
            "minimal_counterexample": _json_safe(self.minimal_counterexample),
            "shrink_steps": self.shrink_steps,
            "seed": self.seed,
            "trial_index": self.trial_index,
            "predicate_expr": self.predicate_expr,
        }


@dataclass(frozen=True)
class SpecRunResult:
    """Execution outcome for a single InvariantSpec."""

    spec_name: str
    kind: str
    passed: bool
    trials_run: int
    counterexample: Counterexample | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "spec_name": self.spec_name,
            "kind": self.kind,
            "passed": self.passed,
            "trials_run": self.trials_run,
            "counterexample": self.counterexample.to_dict() if self.counterexample else None,
        }


@dataclass(frozen=True)
class PBTReport:
    """Aggregate report for a property-based test suite execution."""

    passed: int
    failed: int
    total: int
    results: tuple[SpecRunResult, ...]
    counterexamples: tuple[Counterexample, ...]
    seed: int
    trials: int
    elapsed_ms: float
    extraction_mode: str = "deterministic_fallback"

    @property
    def ok(self) -> bool:
        return self.failed == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "passed": self.passed,
            "failed": self.failed,
            "total": self.total,
            "seed": self.seed,
            "trials": self.trials,
            "elapsed_ms": _json_safe(round(self.elapsed_ms, 3)),
            "extraction_mode": self.extraction_mode,
            "results": [r.to_dict() for r in self.results],
            "counterexamples": [c.to_dict() for c in self.counterexamples],
        }


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in text:
        if ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        if ch == sep and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def generate_value(
    type_hint: str | Any,
    rng: random.Random,
    size: int = 8,
    *,
    custom_generators: dict[str, Callable[[random.Random, int], Any]] | None = None,
    _depth: int = 0,
) -> Any:
    """Deterministically generate a value conforming to ``type_hint``."""
    hint_str = type_hint if isinstance(type_hint, str) else getattr(type_hint, "__name__", str(type_hint))
    hint_str = hint_str.strip() or "Any"

    if custom_generators and hint_str in custom_generators:
        return custom_generators[hint_str](rng, size)

    # Dataclass type object support
    if not isinstance(type_hint, str) and is_dataclass(type_hint) and isinstance(type_hint, type):
        kwargs = {
            f.name: generate_value(f.type, rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
            for f in dc_fields(type_hint)
        }
        return type_hint(**kwargs)

    # Union / Optional syntax: `A | B`, `Optional[T]`, `Union[A, B]`
    if hint_str.startswith("Optional[") and hint_str.endswith("]"):
        inner = hint_str[len("Optional[") : -1].strip()
        if rng.random() < 0.25:
            return None
        return generate_value(inner, rng, size, custom_generators=custom_generators, _depth=_depth + 1)

    if hint_str.startswith("Union[") and hint_str.endswith("]"):
        options = _split_top_level(hint_str[len("Union[") : -1], ",")
        chosen = rng.choice(options) if options else "Any"
        return generate_value(chosen, rng, size, custom_generators=custom_generators, _depth=_depth + 1)

    if "|" in hint_str and "[" not in hint_str:
        options = _split_top_level(hint_str, "|")
        chosen = rng.choice(options) if options else "Any"
        return generate_value(chosen, rng, size, custom_generators=custom_generators, _depth=_depth + 1)

    if hint_str in {"None", "NoneType"}:
        return None

    if hint_str == "bool":
        return rng.choice((False, True))

    if hint_str == "int":
        if rng.random() < 0.35:
            return rng.choice(_BOUNDARY_INTS)
        bound = max(4, size * 8)
        return rng.randint(-bound, bound)

    if hint_str == "float":
        if rng.random() < 0.35:
            return rng.choice(_BOUNDARY_FLOATS)
        val = rng.uniform(-float(max(4, size * 4)), float(max(4, size * 4)))
        return val if math.isfinite(val) else 0.0

    if hint_str == "str":
        if rng.random() < 0.35:
            return rng.choice(_BOUNDARY_STRS)
        length = rng.randint(0, max(1, size))
        return "".join(rng.choice(_ALPHABET) for _ in range(length))

    if hint_str == "bytes":
        length = rng.randint(0, max(1, size))
        return bytes(rng.randint(0, 255) for _ in range(length))

    # Parameterized collections
    low = hint_str.lower()
    if low.startswith("list"):
        inner = "int"
        if "[" in hint_str and hint_str.endswith("]"):
            inner = hint_str[hint_str.index("[") + 1 : -1].strip()
        max_len = 0 if _depth >= 3 else max(0, size)
        length = rng.randint(0, max_len)
        return [
            generate_value(inner, rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
            for _ in range(length)
        ]

    if low.startswith("tuple"):
        if "[" in hint_str and hint_str.endswith("]"):
            inner = hint_str[hint_str.index("[") + 1 : -1].strip()
            parts = _split_top_level(inner, ",")
            if len(parts) == 2 and parts[1] == "...":
                length = rng.randint(0, 0 if _depth >= 3 else max(0, size))
                return tuple(
                    generate_value(parts[0], rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
                    for _ in range(length)
                )
            return tuple(
                generate_value(p, rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
                for p in parts
            )
        return tuple(rng.randint(-10, 10) for _ in range(rng.randint(0, max(1, size))))

    if low.startswith("dict"):
        k_type, v_type = "str", "int"
        if "[" in hint_str and hint_str.endswith("]"):
            parts = _split_top_level(hint_str[hint_str.index("[") + 1 : -1], ",")
            if len(parts) == 2:
                k_type, v_type = parts[0], parts[1]
        length = rng.randint(0, 0 if _depth >= 3 else max(0, size // 2 + 1))
        out: dict[Any, Any] = {}
        for _ in range(length):
            k = generate_value(k_type, rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
            v = generate_value(v_type, rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
            out[k] = v
        return out

    if low.startswith("set"):
        inner = "int"
        if "[" in hint_str and hint_str.endswith("]"):
            inner = hint_str[hint_str.index("[") + 1 : -1].strip()
        length = rng.randint(0, 0 if _depth >= 3 else max(0, size))
        return {
            generate_value(inner, rng, max(1, size // 2), custom_generators=custom_generators, _depth=_depth + 1)
            for _ in range(length)
        }

    # Fallback for Any / unknown type
    fallback_type = rng.choice(("int", "str", "float", "bool", "list[int]"))
    return generate_value(fallback_type, rng, size, custom_generators=custom_generators, _depth=_depth + 1)


def _shrink_float(value: float) -> Iterator[float]:
    """Yield simpler finite float candidates bounded by ``_FLOAT_SHRINK_EPS``."""
    if value == 0.0 or not math.isfinite(value):
        return
    yield 0.0
    if value < 0:
        yield -value
    if abs(value) <= _FLOAT_SHRINK_EPS:
        return
    if abs(value) > 1.0:
        yield math.copysign(1.0, value)
    half = value / 2.0
    if abs(half) >= _FLOAT_SHRINK_EPS and half != value and abs(half) < abs(value):
        yield half
    truncated = float(int(value))
    if truncated != value and abs(truncated) < abs(value):
        yield truncated


def shrink_value(value: Any) -> Iterator[Any]:
    """Yield strictly simpler structural candidates for ``value`` (PGS-inspired)."""
    if isinstance(value, bool):
        if value:
            yield False
        return

    if isinstance(value, int):
        if value == 0:
            return
        yield 0
        if value < 0:
            yield -value
        # Binary-search toward 0
        step = value // 2
        if step != value and step != 0:
            yield step
        toward_zero = value - 1 if value > 0 else value + 1
        if toward_zero != 0 and toward_zero != step:
            yield toward_zero
        return

    if isinstance(value, float):
        yield from _shrink_float(value)
        return

    if isinstance(value, str):
        n = len(value)
        if n == 0:
            return
        yield ""
        if n > 1:
            mid = n // 2
            yield value[:mid]
            yield value[mid:]
        for i in range(n):
            yield value[:i] + value[i + 1 :]
        for i, ch in enumerate(value):
            if ch != "a":
                yield value[:i] + "a" + value[i + 1 :]
        return

    if isinstance(value, bytes):
        n = len(value)
        if n == 0:
            return
        yield b""
        if n > 1:
            mid = n // 2
            yield value[:mid]
            yield value[mid:]
        for i in range(n):
            yield value[:i] + value[i + 1 :]
        return

    if isinstance(value, list):
        n = len(value)
        if n == 0:
            return
        yield []
        if n > 1:
            mid = n // 2
            yield value[:mid]
            yield value[mid:]
        for i in range(n):
            yield value[:i] + value[i + 1 :]
        for i, elem in enumerate(value):
            for shrunk_elem in shrink_value(elem):
                candidate = list(value)
                candidate[i] = shrunk_elem
                yield candidate
        return

    if isinstance(value, tuple):
        for shrunk_list in shrink_value(list(value)):
            yield tuple(shrunk_list)
        return

    if isinstance(value, dict):
        keys = list(value.keys())
        n = len(keys)
        if n == 0:
            return
        yield {}
        if n > 1:
            mid = n // 2
            yield {k: value[k] for k in keys[:mid]}
            yield {k: value[k] for k in keys[mid:]}
        for k in keys:
            yield {kk: vv for kk, vv in value.items() if kk != k}
        for k in keys:
            for shrunk_v in shrink_value(value[k]):
                candidate = dict(value)
                candidate[k] = shrunk_v
                yield candidate
        return

    if isinstance(value, set):
        items = list(value)
        if not items:
            return
        yield set()
        for i in range(len(items)):
            yield set(items[:i] + items[i + 1 :])
        return


def shrink_counterexample(
    failing_inputs: dict[str, Any],
    still_fails: Callable[[dict[str, Any]], bool],
    *,
    max_steps: int | None = None,
) -> ShrinkResult:
    """Shrink ``failing_inputs`` until a 1-minimal counterexample is reached."""
    original = dict(failing_inputs)
    current = dict(failing_inputs)
    steps = 0

    while True:
        if max_steps is not None and steps >= max_steps:
            break
        improved = False
        for key in list(current.keys()):
            for candidate_val in shrink_value(current[key]):
                trial = dict(current)
                trial[key] = candidate_val
                if still_fails(trial):
                    current = trial
                    steps += 1
                    improved = True
                    break
            if improved:
                break
        if not improved:
            break

    return ShrinkResult(
        original_input=original,
        minimal_counterexample=current,
        shrink_steps=steps,
    )


def _check_return_type(value: Any, return_type: str | None) -> bool:
    if not return_type or return_type == "Any":
        return True
    rt = return_type.strip()
    if rt == "None":
        return value is None
    if rt.startswith("Optional[") and rt.endswith("]"):
        if value is None:
            return True
        return _check_return_type(value, rt[len("Optional[") : -1])
    if rt == "bool":
        return isinstance(value, bool)
    if rt == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if rt == "float":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if rt == "str":
        return isinstance(value, str)
    if rt == "bytes":
        return isinstance(value, bytes)
    if rt.lower().startswith("list"):
        return isinstance(value, list)
    if rt.lower().startswith("dict"):
        return isinstance(value, dict)
    if rt.lower().startswith("tuple"):
        return isinstance(value, tuple)
    if rt.lower().startswith("set"):
        return isinstance(value, set)
    return True


def _load_module(module_or_path: types.ModuleType | str | Path) -> tuple[types.ModuleType, str | Path | None]:
    if isinstance(module_or_path, types.ModuleType):
        return module_or_path, getattr(module_or_path, "__file__", None)
    p = Path(module_or_path)
    if p.is_file():
        spec = importlib.util.spec_from_file_location(f"_neuro_pbt_{p.stem}", p)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load Python module from {p}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod, p
    mod = importlib.import_module(str(module_or_path))
    return mod, getattr(mod, "__file__", None)


def _is_finite_real(value: Any) -> bool:
    """Return True iff *value* is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return not (isinstance(value, float) and not math.isfinite(value))


def _check_round_trip(mod: types.ModuleType, spec: InvariantSpec, args: list[Any]) -> tuple[bool, str]:
    fwd = getattr(mod, spec.target_functions[0])
    inv = getattr(mod, spec.target_functions[1])
    orig_snapshot = copy.deepcopy(args[0])
    call_args = [copy.deepcopy(a) for a in args]
    encoded = fwd(*call_args)
    decoded = inv(encoded)
    if decoded != orig_snapshot:
        return (
            False,
            f"round_trip mismatch: {spec.target_functions[1]}({spec.target_functions[0]}(x))={decoded!r} != {orig_snapshot!r}",
        )
    return True, ""


def _check_length_preservation(fn: Callable[..., Any], args: list[Any]) -> tuple[bool, str]:
    orig_snapshot = copy.deepcopy(args[0])
    orig_len = len(orig_snapshot)
    call_args = [copy.deepcopy(args[0]), *args[1:]]
    out = fn(*call_args)
    if len(out) != orig_len:
        return False, f"length_preservation violated: len(out)={len(out)} != len(in)={orig_len}"
    if call_args[0] != orig_snapshot:
        return False, f"length_preservation violated: input mutated in-place (state_aliasing): {orig_snapshot!r} -> {call_args[0]!r}"
    return True, ""


def _check_numeric_bound(fn: Callable[..., Any], spec: InvariantSpec, args: list[Any]) -> tuple[bool, str]:
    out = fn(*args)
    if not _is_finite_real(out):
        return False, f"{spec.kind} violated: non-finite result {out!r}"
    if spec.kind == "non_negativity":
        if out < 0:
            return False, f"non_negativity violated: {out!r} < 0"
        return True, ""
    lo = spec.metadata.get("min_bound")
    hi = spec.metadata.get("max_bound")
    if (lo is not None and out < lo) or (hi is not None and out > hi):
        return False, f"boundedness violated: {out!r} not in [{lo}, {hi}]"
    return True, ""


def _evaluate_spec_once(
    mod: types.ModuleType,
    spec: InvariantSpec,
    inputs: dict[str, Any],
) -> tuple[bool, str]:
    """Evaluate ``spec`` on a single input mapping. Returns ``(ok, error_msg)``."""
    expected_raises = set(spec.metadata.get("expected_raises", ()))
    args = [inputs[k] for k in spec.param_types.keys()]

    try:
        if spec.kind == "round_trip":
            return _check_round_trip(mod, spec, args)

        fn = getattr(mod, spec.target_functions[0])

        if spec.kind == "length_preservation":
            return _check_length_preservation(fn, args)
        if spec.kind in {"non_negativity", "boundedness"}:
            return _check_numeric_bound(fn, spec, args)
        if spec.kind == "idempotence":
            first = fn(*args)
            second = fn(first)
            if second != first:
                return False, f"idempotence violated: f(f(x))={second!r} != f(x)={first!r}"
            return True, ""
        if spec.kind == "commutativity":
            r1 = fn(args[0], args[1])
            r2 = fn(args[1], args[0])
            if r1 != r2:
                return False, f"commutativity violated: f(a,b)={r1!r} != f(b,a)={r2!r}"
            return True, ""
        if spec.kind == "monotonicity":
            out = fn(*args)
            for i in range(len(out) - 1):
                if out[i] > out[i + 1]:
                    return False, f"monotonicity violated at index {i}: {out[i]!r} > {out[i + 1]!r}"
            return True, ""
        if spec.kind == "permutation_invariance":
            out1 = fn(list(args[0]))
            out2 = fn(list(reversed(args[0])))
            if out1 != out2:
                return False, f"permutation_invariance violated: {out1!r} != {out2!r}"
            return True, ""
        if spec.kind == "type_contract":
            out = fn(*args)
            if not _check_return_type(out, spec.return_type):
                return False, f"type_contract violated: got {type(out).__name__}, expected {spec.return_type}"
            return True, ""
        if spec.kind == "totality":
            fn(*args)
        return True, ""
    except Exception as exc:
        if type(exc).__name__ in expected_raises:
            return True, ""
        return False, f"{type(exc).__name__}: {exc}"


def run_pbt_suite(
    module_or_path: types.ModuleType | str | Path,
    specs: tuple[InvariantSpec, ...] | list[InvariantSpec] | None = None,
    *,
    trials: int = 50,
    seed: int = 42,
    use_jev: bool = False,
    custom_generators: dict[str, Callable[[random.Random, int], Any]] | None = None,
    ach_mutation_gate: bool = False,
) -> PBTReport:
    """Execute a suite of InvariantSpecs against a Python module with shrinking."""
    t0 = time.perf_counter()
    mod, source_path = _load_module(module_or_path)
    extraction_mode = "deterministic_fallback"

    if specs is None:
        if source_path is None:
            raise ValueError("Cannot auto-synthesize specs for a module without __file__")
        synth = synthesize_invariants(source_path, use_jev=use_jev)
        active_specs = list(synth.specs)
        extraction_mode = synth.extraction_mode
    else:
        active_specs = list(specs)

    rng = random.Random(seed)
    results: list[SpecRunResult] = []
    counterexamples: list[Counterexample] = []

    for spec in active_specs:
        failed_ce: Counterexample | None = None
        trials_run = 0
        for trial_idx in range(trials):
            trials_run = trial_idx + 1
            size = min(32, 2 + trial_idx // 2)
            inputs = {
                p_name: generate_value(p_type, rng, size=size, custom_generators=custom_generators)
                for p_name, p_type in spec.param_types.items()
            }
            ok, err = _evaluate_spec_once(mod, spec, inputs)
            if not ok:
                shrink_res = shrink_counterexample(
                    inputs,
                    lambda cand, _s=spec: not _evaluate_spec_once(mod, _s, cand)[0],
                )
                failed_ce = Counterexample(
                    spec_name=spec.name,
                    kind=spec.kind,
                    error=err,
                    original_input=shrink_res.original_input,
                    minimal_counterexample=shrink_res.minimal_counterexample,
                    shrink_steps=shrink_res.shrink_steps,
                    seed=seed,
                    trial_index=trial_idx,
                    predicate_expr=spec.predicate_expr,
                )
                counterexamples.append(failed_ce)
                break

        results.append(
            SpecRunResult(
                spec_name=spec.name,
                kind=spec.kind,
                passed=failed_ce is None,
                trials_run=trials_run,
                counterexample=failed_ce,
            )
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    passed_count = sum(1 for r in results if r.passed)
    failed_count = len(results) - passed_count
    if ach_mutation_gate and source_path is not None:
        run_ach_verified_pbt_suite(
            source_path,
            module_name=getattr(mod, "__name__", "target_module"),
            seed=seed,
            trials=trials,
        )
    return PBTReport(
        passed=passed_count,
        failed=failed_count,
        total=len(results),
        results=tuple(results),
        counterexamples=tuple(counterexamples),
        seed=seed,
        trials=trials,
        elapsed_ms=elapsed_ms,
        extraction_mode=extraction_mode,
    )


def run_ach_verified_pbt_suite(
    module_or_path: types.ModuleType | str | Path,
    *,
    module_name: str = "target_module",
    contract_description: str = "",
    seed: int = 42,
    trials: int = 25,
    holdout_fraction: float = 0.3,
    min_kill_score: float = 0.80,
    record_telemetry: bool = True,
) -> Any:
    """Synthesize and verify an ACH mutation-guided PBT suite for a module or file."""
    from fractalpus.neuro_pbt.ach_mutation_synthesizer import synthesize_ach_mutation_pbt

    if isinstance(module_or_path, types.ModuleType):
        try:
            source = inspect.getsource(module_or_path)
        except (OSError, TypeError):
            mod_file = getattr(module_or_path, "__file__", None)
            if mod_file and Path(mod_file).is_file():
                source = Path(mod_file).read_text(encoding="utf-8")
            else:
                raise
    else:
        path = Path(module_or_path)
        if path.is_file():
            source = path.read_text(encoding="utf-8")
        else:
            mod, src_path = _load_module(module_or_path)
            if src_path is not None and Path(src_path).is_file():
                source = Path(src_path).read_text(encoding="utf-8")
            else:
                source = inspect.getsource(mod)

    result = synthesize_ach_mutation_pbt(
        source,
        module_name=module_name,
        contract_description=contract_description,
        seed=seed,
        trials=trials,
        holdout_fraction=holdout_fraction,
        min_kill_score=min_kill_score,
    )

    if record_telemetry:
        from fractalpus.octopus_ledger import record_organ_activation

        effective = bool(result.passed_all_gates)
        record_organ_activation(
            "neuro_pbt.runner.ach_verified_pbt_suite",
            phase="pre_tool_use",
            invoked=True,
            effective=effective,
            provenance="live_execution",
            detail={
                "surface": "pre_tool_use",
                "event": "ach_verified_pbt_suite",
                "module_name": module_name,
                "mutation_kill_score": result.witness.mutation_kill_score,
                "holdout_kill_score": result.witness.holdout_kill_score,
                "passed_all_gates": effective,
            },
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": "neuro_pbt.runner.ach_verified_pbt_suite",
                "identified_consumer": "fractalpus.neuro_pbt.runner.run_ach_verified_pbt_suite",
                "activation_mechanism": "ach_mutation_gate",
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "crashed": False,
                "behavioral_delta": {
                    "before": 0.0,
                    "after": result.witness.mutation_kill_score,
                    "holdout_kill_score": result.witness.holdout_kill_score,
                    "passed_all_gates": result.passed_all_gates,
                },
            },
        )

    return result


_FIREWALL_RUNNER_SRC = '''import argparse
import json
from pathlib import Path
import sys

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--trials", type=int, default=50)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--specs-json", default="")
    parser.add_argument("--evaluator-manifest", default="")
    args = parser.parse_args()

    sys.path.insert(0, args.repo_root)
    from fractalpus.neuro_pbt.runner import run_pbt_suite
    from fractalpus.neuro_pbt.synthesizer import InvariantSpec

    specs = None
    if args.specs_json:
        raw_specs = json.loads(Path(args.specs_json).read_text(encoding="utf-8"))
        specs = [
            InvariantSpec(
                name=s["name"],
                kind=s["kind"],
                target_functions=tuple(s["target_functions"]),
                param_types=dict(s["param_types"]),
                return_type=s.get("return_type"),
                description=s.get("description", ""),
                predicate_expr=s.get("predicate_expr", ""),
                confidence=float(s.get("confidence", 0.85)),
                source=s.get("source", "ast_symbolic"),
                metadata=dict(s.get("metadata", {})),
            )
            for s in raw_specs
        ]

    report = run_pbt_suite(args.target, specs=specs, trials=args.trials, seed=args.seed)
    payload = report.to_dict()
    payload["score"] = 1.0 if report.ok else 0.0
    print(json.dumps(payload, allow_nan=False))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''


def _failed_firewall_report(
    error: str,
    *,
    seed: int,
    trials: int,
    elapsed_ms: float,
) -> PBTReport:
    ce = Counterexample(
        spec_name="firewall_execution",
        kind="firewall",
        error=error,
        original_input={},
        minimal_counterexample={},
        shrink_steps=0,
        seed=seed,
        trial_index=None,
        predicate_expr="",
    )
    res = SpecRunResult(
        spec_name="firewall_execution",
        kind="firewall",
        passed=False,
        trials_run=0,
        counterexample=ce,
    )
    return PBTReport(
        passed=0,
        failed=1,
        total=1,
        results=(res,),
        counterexamples=(ce,),
        seed=seed,
        trials=trials,
        elapsed_ms=elapsed_ms,
        extraction_mode="firewalled_subprocess",
    )


def _counterexample_from_dict(data: dict[str, Any]) -> Counterexample:
    return Counterexample(
        spec_name=str(data.get("spec_name", "")),
        kind=str(data.get("kind", "")),
        error=str(data.get("error", "")),
        original_input=dict(data.get("original_input", {})),
        minimal_counterexample=dict(data.get("minimal_counterexample", {})),
        shrink_steps=int(data.get("shrink_steps", 0)),
        seed=data.get("seed"),
        trial_index=data.get("trial_index"),
        predicate_expr=str(data.get("predicate_expr", "")),
    )


def _report_from_dict(data: dict[str, Any]) -> PBTReport:
    results: list[SpecRunResult] = []
    for item in data["results"]:
        raw_ce = item.get("counterexample")
        ce = _counterexample_from_dict(raw_ce) if isinstance(raw_ce, dict) else None
        results.append(
            SpecRunResult(
                spec_name=str(item["spec_name"]),
                kind=str(item["kind"]),
                passed=bool(item["passed"]),
                trials_run=int(item["trials_run"]),
                counterexample=ce,
            )
        )
    counterexamples = [_counterexample_from_dict(c) for c in data.get("counterexamples", [])]
    return PBTReport(
        passed=int(data["passed"]),
        failed=int(data["failed"]),
        total=int(data["total"]),
        results=tuple(results),
        counterexamples=tuple(counterexamples),
        seed=int(data["seed"]),
        trials=int(data["trials"]),
        elapsed_ms=float(data.get("elapsed_ms", 0.0)),
        extraction_mode=str(data.get("extraction_mode", "firewalled_subprocess")),
    )


def _prepare_firewall_cmd(
    tmp_path: Path,
    target: Path,
    specs: Sequence[InvariantSpec] | None,
    *,
    trials: int,
    seed: int,
) -> tuple[list[str], list[Path]]:
    repo_root = str(Path(__file__).resolve().parents[2])
    runner_script = tmp_path / "pbt_fw_runner.py"
    runner_script.write_text(_FIREWALL_RUNNER_SRC, encoding="utf-8")
    pinned: list[Path] = [runner_script]
    cmd = [
        sys.executable,
        "-B",
        str(runner_script),
        "--repo-root",
        repo_root,
        "--target",
        str(target),
        "--trials",
        str(trials),
        "--seed",
        str(seed),
    ]
    if specs is not None:
        specs_path = tmp_path / "specs.json"
        specs_path.write_text(
            json.dumps([s.to_dict() for s in specs], allow_nan=False),
            encoding="utf-8",
        )
        pinned.append(specs_path)
        cmd.extend(["--specs-json", str(specs_path)])
    return cmd, pinned


def run_firewalled_pbt_suite(
    module_path: str | Path,
    specs: Sequence[InvariantSpec] | None = None,
    *,
    trials: int = 50,
    seed: int = 42,
    timeout_sec: float = 15.0,
) -> PBTReport:
    """Run the pinned suite and consume only a validated subprocess verdict."""
    from fractalpus.neuro_pbt import _pbt_decision, _verify_firewall_verdict

    with _pbt_decision(__name__, "pbt_suite_firewall_verdict", _verify_firewall_verdict) as delta:
        report = _execute_firewalled_suite(module_path, specs, trials, seed, timeout_sec)
        if report.results and all(result.trials_run > 0 for result in report.results):
            delta.update(
                before="pending",
                after="allow" if report.ok else "block",
                passed=report.passed,
                failed=report.failed,
            )
        return report


def _execute_firewalled_suite(
    module_path: str | Path,
    specs: Sequence[InvariantSpec] | None,
    trials: int,
    seed: int,
    timeout_sec: float,
) -> PBTReport:
    # Only the parent needs the evaluator and its platform configuration.
    from fractalpus.eval_firewall import pin_evaluator_manifest, run_firewalled_evaluation, sha256_file
    from fractalpus.neuro_pbt import _verify_firewall_verdict

    t0 = time.perf_counter()
    target = Path(module_path).resolve()
    if not target.is_file():
        return _failed_firewall_report(
            f"target_module_missing: {target}",
            seed=seed,
            trials=trials,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # Pin AST-only synthesis with the evaluator. The child has a scrubbed
    # environment and must not write receipts to a different workspace.
    if specs is None:
        try:
            specs = synthesize_invariants(target, use_jev=False).specs
        except (OSError, SyntaxError, ValueError) as exc:
            return _failed_firewall_report(
                f"firewall_unavailable: {type(exc).__name__}: {exc}",
                seed=seed,
                trials=trials,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )
    candidate_digest = sha256_file(target)
    with tempfile.TemporaryDirectory(prefix="fractalpus_pbt_fw_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        cmd, pinned = _prepare_firewall_cmd(tmp_path, target, specs, trials=trials, seed=seed)
        manifest = pin_evaluator_manifest(pinned, allowed_root=tmp_path)
        receipt = run_firewalled_evaluation(
            cmd,
            manifest,
            candidate_digest=candidate_digest,
            timeout_sec=timeout_sec,
        )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if receipt.tamper_detected or receipt.unauthorized_effect:
        return _failed_firewall_report(
            f"firewall_tamper_detected: {list(receipt.tamper_reasons)}",
            seed=seed,
            trials=trials,
            elapsed_ms=elapsed_ms,
        )
    if receipt.unavailable or receipt.returncode != 0:
        detail = receipt.unavailable_reason or f"exit_{receipt.returncode}"
        stderr_snip = receipt.evaluator_stderr.strip()[:240]
        err = f"firewall_unavailable: {detail}" + (f" ({stderr_snip})" if stderr_snip else "")
        return _failed_firewall_report(err, seed=seed, trials=trials, elapsed_ms=elapsed_ms)

    try:
        parsed = json.loads(receipt.evaluator_stdout)
        if not isinstance(parsed, dict) or "results" not in parsed:
            raise ValueError("missing_results_field")
        report = _report_from_dict(parsed)
        _verify_firewall_verdict(report, score=receipt.score, trials=trials, seed=seed)
        if [r.spec_name for r in report.results] != [spec.name for spec in specs]:
            raise ValueError("firewall spec mismatch")
        return report
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return _failed_firewall_report(
            f"firewall_invalid_json: {type(exc).__name__}: {exc}",
            seed=seed,
            trials=trials,
            elapsed_ms=elapsed_ms,
        )
