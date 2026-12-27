"""Property-Guided Structural (PGS) delta-debugging & AST-aware counterexample shrinker."""

from __future__ import annotations

import ast
from collections.abc import Callable
import copy
from dataclasses import dataclass
import math
import time
from typing import Any

from fractalpus.octopus_ledger import record_organ_activation

__all__ = [
    "PGSShrinkResult",
    "ShrinkBudget",
    "ShrinkMetric",
    "compute_shrink_metric",
    "pgs_shrink",
    "pgs_shrink_python_ast",
]


@dataclass(frozen=True, order=True)
class ShrinkMetric:
    """Strictly decreasing ordering metric for counterexample shrinking."""

    node_count: int
    depth: int
    magnitude_score: float

    def as_tuple(self) -> tuple[int, int, float]:
        """Return the metric components as a comparable tuple."""
        return (self.node_count, self.depth, self.magnitude_score)

    def to_dict(self) -> dict[str, int | float]:
        """Return a JSON-serializable dictionary representation."""
        mag = self.magnitude_score if math.isfinite(self.magnitude_score) else 1e308
        return {
            "node_count": int(self.node_count),
            "depth": int(self.depth),
            "magnitude_score": float(mag),
        }


@dataclass
class ShrinkBudget:
    """Resource caps enforced during counterexample shrinking."""

    max_evals: int = 500
    max_steps: int = 200
    time_budget_ms: float = 50.0

    def __post_init__(self) -> None:
        if isinstance(self.max_evals, bool) or self.max_evals < 0:
            raise ValueError(f"max_evals must be non-negative, got {self.max_evals!r}")
        if isinstance(self.max_steps, bool) or self.max_steps < 0:
            raise ValueError(f"max_steps must be non-negative, got {self.max_steps!r}")
        if (
            isinstance(self.time_budget_ms, bool)
            or math.isnan(self.time_budget_ms)
            or self.time_budget_ms < 0
        ):
            raise ValueError(
                f"time_budget_ms must be non-negative, got {self.time_budget_ms!r}"
            )


def _json_safe_key(key: Any) -> str:
    """Convert any dictionary key to a JSON-safe string."""
    if isinstance(key, str):
        return key
    if isinstance(key, float):
        if math.isnan(key):
            return "NaN"
        if math.isinf(key):
            return "Infinity" if key > 0 else "-Infinity"
    return str(key)


def _json_safe(value: Any) -> Any:
    """Convert an arbitrary Python value to an RFC-8259 JSON-safe value."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return value
    if isinstance(value, (bytes, bytearray)):
        return {"__type__": "bytes", "hex": value.hex()}
    if isinstance(value, (set, frozenset)):
        items = [_json_safe(v) for v in value]
        items.sort(key=lambda x: repr(x))
        return items
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, dict):
        return {_json_safe_key(k): _json_safe(v) for k, v in value.items()}
    return repr(value)


@dataclass(frozen=True)
class PGSShrinkResult:
    """Outcome of a PGS counterexample shrinking run."""

    original_input: Any
    minimal_counterexample: Any
    original_metric: ShrinkMetric
    minimal_metric: ShrinkMetric
    shrink_steps: int
    evaluations: int
    budget_exhausted: bool
    elapsed_ms: float
    shrunk: bool

    def to_dict(self) -> dict[str, Any]:
        """Return an RFC-8259 JSON-safe dict (compatible with allow_nan=False)."""
        elapsed = float(self.elapsed_ms) if math.isfinite(self.elapsed_ms) else 0.0
        return {
            "original_input": _json_safe(self.original_input),
            "minimal_counterexample": _json_safe(self.minimal_counterexample),
            "original_metric": self.original_metric.to_dict(),
            "minimal_metric": self.minimal_metric.to_dict(),
            "shrink_steps": int(self.shrink_steps),
            "evaluations": int(self.evaluations),
            "budget_exhausted": bool(self.budget_exhausted),
            "elapsed_ms": elapsed,
            "shrunk": bool(self.shrunk),
        }


def _ast_metrics(tree: ast.AST) -> tuple[int, int]:
    """Return (node_count, max_depth) for a parsed Python AST iteratively."""
    node_count = 0
    max_depth = 0
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        node_count += 1
        if depth > max_depth:
            max_depth = depth
        next_depth = depth + 1
        for child in ast.iter_child_nodes(node):
            stack.append((child, next_depth))
    return node_count, max_depth


def compute_shrink_metric(value: Any, *, ast_mode: bool = False) -> ShrinkMetric:
    """Compute the deterministic ShrinkMetric for a counterexample value."""
    if value is None:
        return ShrinkMetric(1, 0, 0.0)
    if isinstance(value, bool):
        return ShrinkMetric(1, 0, 0.0 if value is False else 1.0)
    if isinstance(value, int):
        try:
            mag = float(abs(value)) + (0.25 if value < 0 else 0.0)
        except OverflowError:
            mag = 1e308 + (0.25 if value < 0 else 0.0)
        return ShrinkMetric(1, 0, mag)
    if isinstance(value, float):
        base = abs(value) if math.isfinite(value) else 1e308
        neg_penalty = 0.25 if (not math.isnan(value) and math.copysign(1.0, value) < 0) else 0.0
        return ShrinkMetric(1, 0, base + neg_penalty)
    if isinstance(value, str):
        char_weight = sum(ord(c) for c in value) / (max(1, len(value)) * 1_200_000.0)
        if ast_mode:
            try:
                tree = ast.parse(value)
            except (SyntaxError, ValueError):
                pass
            else:
                ast_nodes, ast_depth = _ast_metrics(tree)
                return ShrinkMetric(ast_nodes, ast_depth, float(len(value)) + char_weight)
        return ShrinkMetric(1 + len(value), 0, float(len(value)) + char_weight)
    if isinstance(value, (bytes, bytearray)):
        byte_weight = sum(value) / (max(1, len(value)) * 1000.0)
        return ShrinkMetric(1 + len(value), 0, float(len(value)) + byte_weight)
    if isinstance(value, (list, tuple, set, frozenset)):
        if not value:
            return ShrinkMetric(1, 0, 0.0)
        child_metrics = [compute_shrink_metric(c) for c in value]
        return ShrinkMetric(
            1 + sum(c.node_count for c in child_metrics),
            1 + max(c.depth for c in child_metrics),
            sum(c.magnitude_score for c in child_metrics),
        )
    if isinstance(value, dict):
        if not value:
            return ShrinkMetric(1, 0, 0.0)
        node_sum = 1
        max_depth = 0
        mag_sum = 0.0
        for k, v in value.items():
            km = compute_shrink_metric(k)
            vm = compute_shrink_metric(v)
            node_sum += km.node_count + vm.node_count
            d = km.depth if km.depth >= vm.depth else vm.depth
            if d > max_depth:
                max_depth = d
            mag_sum += km.magnitude_score + vm.magnitude_score
        return ShrinkMetric(node_sum, 1 + max_depth, mag_sum)
    return ShrinkMetric(1, 0, float(len(repr(value))))


def _float_differs(a: float, b: float) -> bool:
    """Return True if two floats differ in value or sign bit (distinguishing -0.0 and +0.0)."""
    if a != b:
        return True
    return a == 0.0 and math.copysign(1.0, a) != math.copysign(1.0, b)


def _canonical_key(value: Any) -> Any:
    """Return a hashable canonical structural key preserving exact Python type distinctions."""
    if value is None:
        return ("N",)
    if isinstance(value, bool):
        return ("B", value)
    if isinstance(value, int):
        return ("I", value)
    if isinstance(value, float):
        if math.isnan(value):
            return ("F", "nan")
        return ("F", math.copysign(1.0, value) < 0, value)
    if isinstance(value, str):
        return ("S", value)
    if isinstance(value, bytes):
        return ("Y", value)
    if isinstance(value, bytearray):
        return ("A", bytes(value))
    if isinstance(value, list):
        return ("L", tuple(_canonical_key(x) for x in value))
    if isinstance(value, tuple):
        return ("T", tuple(_canonical_key(x) for x in value))
    if isinstance(value, set):
        return ("E", frozenset(_canonical_key(x) for x in value))
    if isinstance(value, frozenset):
        return ("Z", frozenset(_canonical_key(x) for x in value))
    if isinstance(value, dict):
        return ("D", frozenset((_canonical_key(k), _canonical_key(v)) for k, v in value.items()))
    return ("O", type(value).__qualname__, repr(value))


def _record_shrink_telemetry(
    *,
    ast_mode: bool,
    budget_exhausted: bool,
    shrunk: bool,
    original_metric: ShrinkMetric,
    minimal_metric: ShrinkMetric,
    shrink_steps: int,
    evaluations: int,
) -> None:
    """Emit a DecisionContractV1 / DecisionEffectV1 ledger activation."""
    organ_id = "neuro_pbt.counterexample_shrinker"
    record_organ_activation(
        organ_id,
        phase="pre_tool_use",
        invoked=True,
        effective=shrunk,
        provenance="live_execution",
        detail={
            "surface": "pre_tool_use",
            "event": "pgs_shrink_complete",
            "ast_mode": ast_mode,
            "budget_exhausted": budget_exhausted,
        },
        decision_contract={
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": "fractalpus.neuro_pbt.runner",
            "activation_mechanism": "pgs_shrink",
            "default_on": True,
        },
        decision_effect={
            "schema_version": "DecisionEffectV1",
            "claimed_state": "EFFECTIVE" if shrunk else "INVOKED",
            "crashed": False,
            "behavioral_delta": (
                {
                    "before": original_metric.to_dict(),
                    "after": minimal_metric.to_dict(),
                    "shrink_steps": shrink_steps,
                    "evaluations": evaluations,
                }
                if shrunk
                else {}
            ),
        },
    )


class _PGSEngine:
    """Stateful shrinking engine enforcing budget, memoization, and strict metric descent."""

    def __init__(
        self,
        initial: Any,
        predicate: Callable[[Any], bool],
        budget: ShrinkBudget,
        *,
        ast_mode: bool = False,
    ) -> None:
        self.original = copy.deepcopy(initial)
        self.current = copy.deepcopy(initial)
        self.predicate = predicate
        self.budget = budget
        self.ast_mode = ast_mode
        self.t0 = time.perf_counter()
        self.original_metric = compute_shrink_metric(self.original, ast_mode=ast_mode)
        self.current_metric = self.original_metric
        self.seen: dict[Any, bool] = {}
        self.evaluations = 0
        self.shrink_steps = 0
        self.budget_exhausted = False

    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000.0

    def _check_budget(self) -> bool:
        if (
            self.evaluations >= self.budget.max_evals
            or self.shrink_steps >= self.budget.max_steps
            or self.elapsed_ms() >= self.budget.time_budget_ms
        ):
            self.budget_exhausted = True
            return False
        return True

    def eval_initial(self) -> bool:
        if self.budget.max_evals <= 0 or self.budget.time_budget_ms <= 0.0:
            self.budget_exhausted = True
            return False
        key = _canonical_key(self.original)
        try:
            ok = bool(self.predicate(copy.deepcopy(self.original)))
        except Exception:
            ok = False
        self.evaluations += 1
        self.seen[key] = ok
        return ok

    def try_candidate(self, candidate: Any, *, ast_validated: bool = False) -> bool:
        """Accept candidate iff budget remains, metric strictly decreases, and predicate holds."""
        if not self._check_budget():
            return False
        if self.ast_mode and not ast_validated and isinstance(candidate, str):
            try:
                ast.parse(candidate)
            except (SyntaxError, ValueError):
                return False
        cand_metric = compute_shrink_metric(candidate, ast_mode=self.ast_mode)
        if not (cand_metric < self.current_metric):
            return False
        key = _canonical_key(candidate)
        cached = self.seen.get(key)
        if cached is not None:
            if cached:
                self.current = copy.deepcopy(candidate)
                self.current_metric = cand_metric
                self.shrink_steps += 1
                return True
            return False
        try:
            ok = bool(self.predicate(copy.deepcopy(candidate)))
        except Exception:
            ok = False
        self.evaluations += 1
        self.seen[key] = ok
        if ok:
            self.current = copy.deepcopy(candidate)
            self.current_metric = cand_metric
            self.shrink_steps += 1
            return True
        return False

    def _ddmin_list(
        self,
        items: list[Any],
        build: Callable[[list[Any]], Any],
        *,
        allow_empty: bool = True,
        min_len: int = 0,
    ) -> list[Any]:
        """Delta-debugging chunk removal over a sequence of items."""
        cur = list(items)
        if allow_empty and min_len == 0 and cur:
            if self.try_candidate(build([])):
                return []
            if self.budget_exhausted:
                return cur

        n_chunks = 2
        while len(cur) > min_len and not self.budget_exhausted:
            m = len(cur)
            if n_chunks > m:
                n_chunks = m
            chunk_size = (m + n_chunks - 1) // n_chunks
            progressed = False

            # When n_chunks > 2, try single chunks first for fast isolation of tiny witnesses.
            if n_chunks > 2:
                for start in range(0, m, chunk_size):
                    chunk = cur[start : start + chunk_size]
                    if len(chunk) >= min_len and len(chunk) < m:
                        if self.try_candidate(build(chunk)):
                            cur = chunk
                            n_chunks = 2
                            progressed = True
                            break
                        if self.budget_exhausted:
                            return cur

            if not progressed:
                for start in range(0, m, chunk_size):
                    end = start + chunk_size
                    complement = cur[:start] + cur[end:]
                    if len(complement) >= min_len and len(complement) < m:
                        if self.try_candidate(build(complement)):
                            cur = complement
                            n_chunks = max(n_chunks - 1, 2)
                            progressed = True
                            break
                        if self.budget_exhausted:
                            return cur

            if not progressed:
                if n_chunks >= m:
                    break
                n_chunks = min(m, n_chunks * 2)
        return cur

    def _shrink_int(self, val: int, wrap: Callable[[int], Any]) -> int:
        if val == 0 or self.budget_exhausted:
            return val
        if self.try_candidate(wrap(0)):
            return 0
        if self.budget_exhausted:
            return val
        cur = val
        if cur < 0 and self.try_candidate(wrap(-cur)):
            cur = -cur
        if self.budget_exhausted:
            return cur
        if abs(cur) > 1 and self.try_candidate(wrap(1)):
            return 1
        if cur < -1 and self.try_candidate(wrap(-1)):
            return -1
        if self.budget_exhausted:
            return cur

        sign = -1 if cur < 0 else 1
        lo = 0
        hi = abs(cur)
        while lo + 1 < hi and not self.budget_exhausted:
            mid = (lo + hi) // 2
            cand = sign * mid
            if self.try_candidate(wrap(cand)):
                cur = cand
                hi = mid
            else:
                lo = mid
        if cur < 0 and not self.budget_exhausted:
            if self.try_candidate(wrap(-cur)):
                cur = -cur
        return cur

    def _shrink_float(self, val: float, wrap: Callable[[float], Any]) -> float:
        if self.budget_exhausted:
            return val
        if not math.isfinite(val):
            for seed in (0.0, 1.0, -1.0, 10.0, 100.0, 1e10):
                if self.try_candidate(wrap(seed)):
                    val = seed
                    break
                if self.budget_exhausted:
                    return val
            if not math.isfinite(val):
                return val

        if val == 0.0:
            if math.copysign(1.0, val) < 0 and self.try_candidate(wrap(0.0)):
                return 0.0
            return val
        if self.try_candidate(wrap(0.0)):
            return 0.0
        if self.budget_exhausted:
            return val
        cur = val
        if cur < 0.0 and self.try_candidate(wrap(-cur)):
            cur = -cur
        if self.budget_exhausted:
            return cur

        # Try truncating/rounding before binary search.
        for cand in (float(int(cur)), round(cur, 2), round(cur, 1)):
            if _float_differs(cand, cur) and self.try_candidate(wrap(cand)):
                cur = cand
                if cur == 0.0:
                    if math.copysign(1.0, cur) < 0 and not self.budget_exhausted:
                        if self.try_candidate(wrap(0.0)):
                            return 0.0
                    return cur
            if self.budget_exhausted:
                return cur

        sign = -1.0 if cur < 0.0 else 1.0
        lo = 0.0
        hi = abs(cur)
        for _ in range(24):
            if self.budget_exhausted or hi - lo <= 1e-6:
                break
            mid = (lo + hi) / 2.0
            if mid == lo or mid == hi:
                break
            cand = sign * mid
            if self.try_candidate(wrap(cand)):
                cur = cand
                hi = mid
            else:
                # Try integer floor inside [lo, mid] if helpful.
                lo = mid

        if cur != 0.0 and not self.budget_exhausted:
            for cand in (round(cur, 2), round(cur, 1), float(int(cur))):
                if _float_differs(cand, cur) and self.try_candidate(wrap(cand)):
                    cur = cand
                if self.budget_exhausted:
                    break
        if cur < 0.0 and not self.budget_exhausted:
            if self.try_candidate(wrap(-cur)):
                cur = -cur
        if cur == 0.0 and math.copysign(1.0, cur) < 0 and not self.budget_exhausted:
            if self.try_candidate(wrap(0.0)):
                return 0.0
        return cur

    def _shrink_str(self, val: str, wrap: Callable[[str], Any]) -> str:
        if not val or self.budget_exhausted:
            return val
        if self.try_candidate(wrap("")):
            return ""
        if self.budget_exhausted:
            return val

        chars = self._ddmin_list(list(val), lambda cs: wrap("".join(cs)))
        if not chars or self.budget_exhausted:
            return "".join(chars)

        # Quick bulk simplification before per-character passes.
        for target in ("a", "0", " "):
            cand = target * len(chars)
            if cand != "".join(chars):
                if self.try_candidate(wrap(cand)):
                    chars = list(cand)
                    break
            if self.budget_exhausted:
                return "".join(chars)

        # Simplify each character toward smaller ordinals ('a', '0', ' ').
        for i in range(len(chars)):
            if self.budget_exhausted:
                break
            orig_ord = ord(chars[i])
            for target in ("a", "0", " "):
                if ord(target) < orig_ord:
                    trial = chars.copy()
                    trial[i] = target
                    if self.try_candidate(wrap("".join(trial))):
                        chars = trial
                        break
                    if self.budget_exhausted:
                        break
        return "".join(chars)

    def _shrink_bytes(
        self, val: bytes | bytearray, wrap: Callable[[bytes | bytearray], Any]
    ) -> bytes | bytearray:
        if not val or self.budget_exhausted:
            return val
        ctor = bytearray if isinstance(val, bytearray) else bytes
        if self.try_candidate(wrap(ctor())):
            return ctor()
        if self.budget_exhausted:
            return val

        arr = self._ddmin_list(list(val), lambda bs: wrap(ctor(bs)))
        if not arr or self.budget_exhausted:
            return ctor(arr)

        zeros = ctor(len(arr))
        if list(zeros) != arr and self.try_candidate(wrap(zeros)):
            return zeros

        for i in range(len(arr)):
            if self.budget_exhausted:
                break
            if arr[i] != 0:
                trial = arr.copy()
                trial[i] = 0
                if self.try_candidate(wrap(ctor(trial))):
                    arr = trial
        return ctor(arr)

    def _shrink_value(self, val: Any, wrap: Callable[[Any], Any]) -> Any:
        if self.budget_exhausted:
            return val
        if val is None:
            return val
        if isinstance(val, bool):
            if val is True:
                if self.try_candidate(wrap(False)):
                    return False
            return val
        if isinstance(val, int):
            return self._shrink_int(val, wrap)
        if isinstance(val, float):
            return self._shrink_float(val, wrap)
        if isinstance(val, str):
            return self._shrink_str(val, wrap)
        if isinstance(val, (bytes, bytearray)):
            return self._shrink_bytes(val, wrap)
        if isinstance(val, (list, tuple)):
            ctor = list if isinstance(val, list) else tuple
            if not val:
                return val
            if self.try_candidate(wrap(ctor())):
                return ctor()
            if self.budget_exhausted:
                return val
            # Try promoting a single element directly.
            for item in val:
                if self.try_candidate(wrap(item)):
                    return item
                if self.budget_exhausted:
                    return val
            items = self._ddmin_list(list(val), lambda xs: wrap(ctor(xs)))
            if not items or self.budget_exhausted:
                return ctor(items)
            for idx in range(len(items)):
                if self.budget_exhausted:
                    break
                cur_items = items

                def _replace_at(new_item: Any, _i: int = idx, _base: list[Any] = cur_items) -> Any:
                    updated = _base.copy()
                    updated[_i] = new_item
                    return wrap(ctor(updated))

                new_el = self._shrink_value(items[idx], _replace_at)
                if new_el is not items[idx]:
                    items = items.copy()
                    items[idx] = new_el
            return ctor(items)
        if isinstance(val, (set, frozenset)):
            ctor = set if isinstance(val, set) else frozenset
            if not val:
                return val
            if self.try_candidate(wrap(ctor())):
                return ctor()
            if self.budget_exhausted:
                return val
            # Promote single element if smaller than set.
            ordered = sorted(val, key=lambda x: repr(_canonical_key(x)))
            for item in ordered:
                if self.try_candidate(wrap(item)):
                    return item
                if self.budget_exhausted:
                    return val
            kept = self._ddmin_list(ordered, lambda xs: wrap(ctor(xs)))
            if not kept or self.budget_exhausted:
                return ctor(kept)
            # Shrink individual hashable elements inside the set.
            for idx in range(len(kept)):
                if self.budget_exhausted:
                    break
                cur_kept = kept
                orig_item = cur_kept[idx]

                def _replace_set_item(
                    new_item: Any, _i: int = idx, _base: list[Any] = cur_kept
                ) -> Any:
                    updated = _base.copy()
                    updated[_i] = new_item
                    return wrap(ctor(updated))

                try:
                    new_item = self._shrink_value(orig_item, _replace_set_item)
                except TypeError:
                    continue
                if new_item is not orig_item:
                    try:
                        hash(new_item)
                    except TypeError:
                        continue
                    kept = kept.copy()
                    kept[idx] = new_item
            return ctor(kept)
        if isinstance(val, dict):
            if not val:
                return val
            if self.try_candidate(wrap({})):
                return {}
            if self.budget_exhausted:
                return val
            # Try promoting a single value directly.
            keys = list(val.keys())
            for k in keys:
                if self.try_candidate(wrap(val[k])):
                    return val[k]
                if self.budget_exhausted:
                    return val
            # ddmin drop irrelevant keys.
            kept_keys = self._ddmin_list(
                keys,
                lambda ks: wrap({k: val[k] for k in ks}),
            )
            cur_dict = {k: val[k] for k in kept_keys}
            if not cur_dict or self.budget_exhausted:
                return cur_dict
            # Shrink values in-place.
            for k in list(cur_dict.keys()):
                if self.budget_exhausted:
                    break
                if k not in cur_dict:
                    continue
                snapshot = cur_dict

                def _replace_val(new_v: Any, _k: Any = k, _snap: dict[Any, Any] = snapshot) -> Any:
                    updated = _snap.copy()
                    updated[_k] = new_v
                    return wrap(updated)

                new_v = self._shrink_value(cur_dict[k], _replace_val)
                if new_v is not cur_dict[k]:
                    cur_dict = cur_dict.copy()
                    cur_dict[k] = new_v
            return cur_dict
        return val

    # ------------------------------------------------------------------
    # AST-aware shrinking (Python source strings)
    # ------------------------------------------------------------------

    def _try_ast(self, tree: ast.AST) -> str | None:
        """Unparse, syntax-verify, and evaluate a mutated AST."""
        if not self._check_budget():
            return None
        try:
            ast.fix_missing_locations(tree)
            source = ast.unparse(tree)
            ast.parse(source)
        except Exception:
            return None
        if self.try_candidate(source, ast_validated=True):
            return source
        return None

    def _shrink_ast_const(self, val: Any) -> list[Any]:
        """Generate simpler constant candidates for an ast.Constant value."""
        cands: list[Any] = []
        if val is None or val is False or val == 0 or val == "" or val == b"":
            return cands
        if isinstance(val, bool):
            if val is True:
                cands.append(False)
            return cands
        if isinstance(val, int):
            cands.append(0)
            if val < 0:
                cands.append(-val)
            if abs(val) > 1:
                cands.append(1)
            mid = val // 2
            if mid != val and mid not in (0, 1):
                cands.append(mid)
            return cands
        if isinstance(val, float):
            cands.append(0.0)
            if math.isfinite(val):
                if val < 0.0:
                    cands.append(-val)
                iv = float(int(val))
                if iv != val:
                    cands.append(iv)
                half = val / 2.0
                if half != val and half != 0.0:
                    cands.append(half)
            else:
                cands.extend([1.0, 0.0])
            return cands
        if isinstance(val, str):
            cands.append("")
            if len(val) > 1:
                mid = len(val) // 2
                cands.append(val[:mid])
                cands.append(val[mid:])
                cands.append("a")
            elif val != "a":
                cands.append("a")
            return cands
        if isinstance(val, bytes):
            cands.append(b"")
            if len(val) > 1:
                cands.append(val[: len(val) // 2])
            return cands
        return cands

    def _shrink_ast_stmt_lists(self, source: str) -> str:
        """Apply ddmin statement deletion and block collapsing across AST statement lists."""
        tree = ast.parse(source)
        # Collect path descriptors to statement list attributes.
        list_specs: list[tuple[tuple[tuple[str, int | None], ...], str, bool]] = []

        def _walk_stmt_lists(
            node: ast.AST, path: tuple[tuple[str, int | None], ...]
        ) -> None:
            for attr, allow_empty in (
                ("body", isinstance(node, ast.Module)),
                ("orelse", True),
                ("finalbody", True),
            ):
                val = getattr(node, attr, None)
                if isinstance(val, list) and val:
                    list_specs.append((path, attr, allow_empty))
                    for i, stmt in enumerate(val):
                        _walk_stmt_lists(stmt, path + ((attr, i),))
            handlers = getattr(node, "handlers", None)
            if isinstance(handlers, list):
                for i, h in enumerate(handlers):
                    _walk_stmt_lists(h, path + (("handlers", i),))

        _walk_stmt_lists(tree, ())

        def _get_parent(root: ast.AST, path: tuple[tuple[str, int | None], ...]) -> ast.AST:
            cur = root
            for field_name, idx in path:
                nxt = getattr(cur, field_name)
                cur = nxt[idx] if idx is not None else nxt
            return cur

        for path, attr, allow_empty in list_specs:
            if self.budget_exhausted:
                break
            cur_tree = ast.parse(source)
            try:
                parent = _get_parent(cur_tree, path)
                stmts = getattr(parent, attr)
            except (AttributeError, IndexError, TypeError):
                continue
            if not isinstance(stmts, list) or not stmts:
                continue

            # 1. Try dropping entire list (or replacing with [pass]).
            if allow_empty:
                trial = copy.deepcopy(cur_tree)
                setattr(_get_parent(trial, path), attr, [])
                accepted = self._try_ast(trial)
                if accepted is not None:
                    source = accepted
                    continue
            elif not (len(stmts) == 1 and isinstance(stmts[0], ast.Pass)):
                trial = copy.deepcopy(cur_tree)
                setattr(_get_parent(trial, path), attr, [ast.Pass()])
                accepted = self._try_ast(trial)
                if accepted is not None:
                    source = accepted
                    continue

            if self.budget_exhausted:
                break

            # 2. Try block collapsing / unwrapping on individual statements in this list.
            for idx in range(len(stmts)):
                if self.budget_exhausted:
                    break
                cur_tree = ast.parse(source)
                try:
                    parent = _get_parent(cur_tree, path)
                    stmts = getattr(parent, attr)
                    if idx >= len(stmts):
                        break
                    stmt = stmts[idx]
                except (AttributeError, IndexError, TypeError):
                    break

                replacements: list[list[ast.stmt]] = []
                if isinstance(stmt, ast.If):
                    replacements.append(stmt.body)
                    if stmt.orelse:
                        replacements.append(stmt.orelse)
                        no_else = copy.deepcopy(stmt)
                        no_else.orelse = []
                        replacements.append([no_else])
                elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                    replacements.append(stmt.body)
                elif isinstance(stmt, (ast.For, ast.AsyncFor, ast.While)):
                    replacements.append(stmt.body)
                    if stmt.orelse:
                        no_else = copy.deepcopy(stmt)
                        no_else.orelse = []
                        replacements.append([no_else])
                elif isinstance(stmt, ast.Try):
                    replacements.append(stmt.body)
                    if stmt.finalbody:
                        replacements.append(stmt.body + stmt.finalbody)
                        no_handlers = copy.deepcopy(stmt)
                        no_handlers.handlers = []
                        no_handlers.orelse = []
                        replacements.append([no_handlers])
                    if stmt.orelse:
                        no_orelse = copy.deepcopy(stmt)
                        no_orelse.orelse = []
                        replacements.append([no_orelse])

                for repl in replacements:
                    trial = copy.deepcopy(cur_tree)
                    t_parent = _get_parent(trial, path)
                    t_list = list(getattr(t_parent, attr))
                    t_list[idx : idx + 1] = copy.deepcopy(repl)
                    if not t_list and not allow_empty:
                        t_list = [ast.Pass()]
                    setattr(t_parent, attr, t_list)
                    accepted = self._try_ast(trial)
                    if accepted is not None:
                        source = accepted
                        break
                    if self.budget_exhausted:
                        break

            # 3. ddmin deletion over statement indices.
            cur_tree = ast.parse(source)
            try:
                parent = _get_parent(cur_tree, path)
                stmts = getattr(parent, attr)
            except (AttributeError, IndexError, TypeError):
                continue
            if len(stmts) <= 1:
                continue

            indices = list(range(len(stmts)))
            n_chunks = 2
            while len(indices) > (0 if allow_empty else 1) and not self.budget_exhausted:
                m = len(indices)
                if n_chunks > m:
                    n_chunks = m
                chunk_size = (m + n_chunks - 1) // n_chunks
                progressed = False
                for start in range(0, m, chunk_size):
                    subset = indices[:start] + indices[start + chunk_size :]
                    if not subset and not allow_empty:
                        continue
                    trial = copy.deepcopy(cur_tree)
                    t_parent = _get_parent(trial, path)
                    t_stmts = getattr(t_parent, attr)
                    setattr(t_parent, attr, [t_stmts[i] for i in subset])
                    accepted = self._try_ast(trial)
                    if accepted is not None:
                        source = accepted
                        indices = subset
                        n_chunks = max(n_chunks - 1, 2)
                        progressed = True
                        break
                    if self.budget_exhausted:
                        break
                if not progressed:
                    if n_chunks >= m:
                        break
                    n_chunks = min(m, n_chunks * 2)

        return source

    def _shrink_ast_params_and_imports(self, source: str) -> str:
        """Prune unused function parameters, decorators, and import aliases."""
        tree = ast.parse(source)
        # Collect function paths for parameter pruning.
        func_nodes = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        # Prune decorators.
        for fnode in func_nodes:
            if self.budget_exhausted:
                break
            if fnode.decorator_list:
                trial = ast.parse(source)
                for tn in ast.walk(trial):
                    if (
                        isinstance(tn, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and tn.name == fnode.name
                        and tn.decorator_list
                    ):
                        tn.decorator_list = []
                        break
                accepted = self._try_ast(trial)
                if accepted is not None:
                    source = accepted

        # Prune parameters from each function.
        tree = ast.parse(source)
        for f_idx, fnode in enumerate(
            n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        ):
            if self.budget_exhausted:
                break
            n_args = len(fnode.args.args)
            for a_idx in range(n_args - 1, -1, -1):
                if self.budget_exhausted:
                    break
                trial = ast.parse(source)
                funcs = [
                    n
                    for n in ast.walk(trial)
                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                ]
                if f_idx >= len(funcs):
                    break
                tf = funcs[f_idx]
                if a_idx >= len(tf.args.args):
                    continue
                n_pos = len(tf.args.args)
                n_def = len(tf.args.defaults)
                del tf.args.args[a_idx]
                # Keep defaults aligned with the rightmost parameters.
                def_start = n_pos - n_def
                if a_idx >= def_start and n_def > 0:
                    del tf.args.defaults[a_idx - def_start]
                accepted = self._try_ast(trial)
                if accepted is not None:
                    source = accepted

        # Prune individual import aliases.
        tree = ast.parse(source)
        imp_nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
        for i_idx, inode in enumerate(imp_nodes):
            if self.budget_exhausted or len(inode.names) <= 1:
                continue
            for a_idx in range(len(inode.names) - 1, -1, -1):
                if self.budget_exhausted:
                    break
                trial = ast.parse(source)
                imps = [n for n in ast.walk(trial) if isinstance(n, (ast.Import, ast.ImportFrom))]
                if i_idx >= len(imps) or len(imps[i_idx].names) <= 1 or a_idx >= len(imps[i_idx].names):
                    break
                del imps[i_idx].names[a_idx]
                accepted = self._try_ast(trial)
                if accepted is not None:
                    source = accepted

        return source

    def _shrink_ast_expressions(self, source: str) -> str:
        """Simplify AST expressions, literals, collections, and call arguments."""
        tree = ast.parse(source)
        # Assign preorder indices to all ast.expr nodes in Load context.
        expr_count = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.expr):
                expr_count += 1

        minimal_literals: tuple[Callable[[], ast.expr], ...] = (
            lambda: ast.Constant(value=None),
            lambda: ast.Constant(value=0),
            lambda: ast.Constant(value=False),
            lambda: ast.Constant(value=""),
            lambda: ast.List(elts=[], ctx=ast.Load()),
            lambda: ast.Dict(keys=[], values=[]),
            lambda: ast.Constant(value=1),
            lambda: ast.Constant(value=True),
        )

        def _replace_expr(
            root: ast.AST, target_idx: int, factory: Callable[[ast.expr], ast.expr | None]
        ) -> bool:
            idx = 0
            found = False

            def _dfs(node: ast.AST) -> bool:
                nonlocal idx, found
                if found:
                    return True
                for fname, val in ast.iter_fields(node):
                    if isinstance(val, ast.AST):
                        if isinstance(val, ast.expr):
                            if idx == target_idx:
                                # Skip Store/Del contexts.
                                if getattr(val, "ctx", None) is not None and not isinstance(
                                    val.ctx, ast.Load
                                ):
                                    found = True
                                    return False
                                repl = factory(val)
                                if repl is None:
                                    found = True
                                    return False
                                setattr(node, fname, repl)
                                found = True
                                return True
                            idx += 1
                        if _dfs(val):
                            return True
                    elif isinstance(val, list):
                        for li, item in enumerate(val):
                            if isinstance(item, ast.AST):
                                if isinstance(item, ast.expr):
                                    if idx == target_idx:
                                        if getattr(
                                            item, "ctx", None
                                        ) is not None and not isinstance(item.ctx, ast.Load):
                                            found = True
                                            return False
                                        repl = factory(item)
                                        if repl is None:
                                            found = True
                                            return False
                                        val[li] = repl
                                        found = True
                                        return True
                                    idx += 1
                                if _dfs(item):
                                    return True
                return False

            return _dfs(root)

        for e_idx in range(expr_count):
            if self.budget_exhausted:
                break
            cur_tree = ast.parse(source)

            def _probe(node: ast.expr) -> list[Callable[[ast.expr], ast.expr | None]]:
                actions: list[Callable[[ast.expr], ast.expr | None]] = []
                if isinstance(node, ast.Constant):
                    for cval in self._shrink_ast_const(node.value):
                        actions.append(lambda _n, _v=cval: ast.Constant(value=_v))
                    return actions
                if isinstance(node, ast.BinOp):
                    actions.append(lambda n: copy.deepcopy(n.left))
                    actions.append(lambda n: copy.deepcopy(n.right))
                elif isinstance(node, ast.UnaryOp):
                    actions.append(lambda n: copy.deepcopy(n.operand))
                elif isinstance(node, ast.BoolOp) and node.values:
                    for vi in range(len(node.values)):
                        actions.append(lambda n, _vi=vi: copy.deepcopy(n.values[_vi]))
                elif isinstance(node, ast.Compare):
                    actions.append(lambda n: copy.deepcopy(n.left))
                    for ci in range(len(node.comparators)):
                        actions.append(lambda n, _ci=ci: copy.deepcopy(n.comparators[_ci]))
                elif isinstance(node, ast.IfExp):
                    actions.append(lambda n: copy.deepcopy(n.body))
                    actions.append(lambda n: copy.deepcopy(n.orelse))
                elif isinstance(node, ast.Subscript):
                    actions.append(lambda n: copy.deepcopy(n.value))
                elif isinstance(node, ast.Attribute):
                    actions.append(lambda n: copy.deepcopy(n.value))
                elif isinstance(node, ast.Call):
                    for ai in range(len(node.args)):
                        actions.append(lambda n, _ai=ai: copy.deepcopy(n.args[_ai]))
                    if node.args:
                        for ai in range(len(node.args) - 1, -1, -1):

                            def _drop_arg(n: ast.expr, _ai: int = ai) -> ast.expr:
                                cp = copy.deepcopy(n)
                                del cp.args[_ai]
                                return cp

                            actions.append(_drop_arg)
                    if node.keywords:
                        for ki in range(len(node.keywords) - 1, -1, -1):

                            def _drop_kw(n: ast.expr, _ki: int = ki) -> ast.expr:
                                cp = copy.deepcopy(n)
                                del cp.keywords[_ki]
                                return cp

                            actions.append(_drop_kw)
                elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                    if node.elts:
                        actions.append(
                            lambda n: (
                                ast.List(elts=[], ctx=ast.Load())
                                if isinstance(n, ast.List)
                                else (
                                    ast.Tuple(elts=[], ctx=ast.Load())
                                    if isinstance(n, ast.Tuple)
                                    else ast.Call(
                                        func=ast.Name(id="set", ctx=ast.Load()),
                                        args=[],
                                        keywords=[],
                                    )
                                )
                            )
                        )
                        for ei in range(len(node.elts) - 1, -1, -1):

                            def _drop_el(n: ast.expr, _ei: int = ei) -> ast.expr:
                                cp = copy.deepcopy(n)
                                del cp.elts[_ei]
                                return cp

                            actions.append(_drop_el)
                elif isinstance(node, ast.Dict):
                    if node.keys:
                        actions.append(lambda _n: ast.Dict(keys=[], values=[]))
                        for di in range(len(node.keys) - 1, -1, -1):

                            def _drop_kv(n: ast.expr, _di: int = di) -> ast.expr:
                                cp = copy.deepcopy(n)
                                del cp.keys[_di]
                                del cp.values[_di]
                                return cp

                            actions.append(_drop_kv)
                # Finally, try replacing with minimal literals.
                for lit_fn in minimal_literals:
                    actions.append(lambda _n, _f=lit_fn: _f())
                return actions

            # Locate target node to inspect its type.
            target_node: ast.expr | None = None

            def _find(node: ast.AST, counter: list[int]) -> None:
                nonlocal target_node
                if target_node is not None:
                    return
                for _, val in ast.iter_fields(node):
                    if isinstance(val, ast.AST):
                        if isinstance(val, ast.expr):
                            if counter[0] == e_idx:
                                target_node = val
                                return
                            counter[0] += 1
                        _find(val, counter)
                    elif isinstance(val, list):
                        for item in val:
                            if isinstance(item, ast.AST):
                                if isinstance(item, ast.expr):
                                    if counter[0] == e_idx:
                                        target_node = item
                                        return
                                    counter[0] += 1
                                _find(item, counter)

            _find(cur_tree, [0])
            if target_node is None:
                break
            if getattr(target_node, "ctx", None) is not None and not isinstance(
                target_node.ctx, ast.Load
            ):
                continue

            for action in _probe(target_node):
                if self.budget_exhausted:
                    break
                trial = ast.parse(source)
                if _replace_expr(trial, e_idx, action):
                    accepted = self._try_ast(trial)
                    if accepted is not None:
                        source = accepted
                        break

        return source

    def _shrink_ast_source(self, source: str) -> str:
        """Run multi-pass AST-aware shrinking on valid Python source code."""
        if self.try_candidate("", ast_validated=True):
            return ""
        if self.budget_exhausted:
            return source

        # Canonical unparse strips comments and extraneous whitespace.
        try:
            tree = ast.parse(source)
            unparsed = ast.unparse(tree)
            if unparsed != source and self.try_candidate(unparsed, ast_validated=True):
                source = unparsed
        except (SyntaxError, ValueError):
            return self._shrink_str(source, lambda s: s)

        while not self.budget_exhausted:
            before_metric = self.current_metric
            source = self._shrink_ast_stmt_lists(source)
            if self.budget_exhausted or not source:
                break
            source = self._shrink_ast_params_and_imports(source)
            if self.budget_exhausted or not source:
                break
            source = self._shrink_ast_expressions(source)
            if self.budget_exhausted or not source:
                break
            if not (self.current_metric < before_metric):
                break
        return source

    def run(self) -> PGSShrinkResult:
        if not self.eval_initial():
            return PGSShrinkResult(
                original_input=copy.deepcopy(self.original),
                minimal_counterexample=copy.deepcopy(self.original),
                original_metric=self.original_metric,
                minimal_metric=self.original_metric,
                shrink_steps=0,
                evaluations=self.evaluations,
                budget_exhausted=self.budget_exhausted,
                elapsed_ms=self.elapsed_ms(),
                shrunk=False,
            )

        if self.ast_mode and isinstance(self.current, str):
            try:
                ast.parse(self.current)
            except (SyntaxError, ValueError):
                while not self.budget_exhausted:
                    before = self.current_metric
                    self.current = self._shrink_str(self.current, lambda s: s)
                    if not (self.current_metric < before):
                        break
            else:
                self.current = self._shrink_ast_source(self.current)
        else:
            while not self.budget_exhausted:
                before = self.current_metric
                self.current = self._shrink_value(self.current, lambda x: x)
                if not (self.current_metric < before):
                    break

        minimal_metric = self.current_metric
        shrunk = minimal_metric < self.original_metric
        return PGSShrinkResult(
            original_input=copy.deepcopy(self.original),
            minimal_counterexample=copy.deepcopy(self.current),
            original_metric=self.original_metric,
            minimal_metric=minimal_metric,
            shrink_steps=self.shrink_steps,
            evaluations=self.evaluations,
            budget_exhausted=self.budget_exhausted,
            elapsed_ms=self.elapsed_ms(),
            shrunk=shrunk,
        )


def pgs_shrink(
    value: Any,
    predicate: Callable[[Any], bool],
    *,
    budget: ShrinkBudget | None = None,
    ast_mode: bool = False,
    record_telemetry: bool = True,
) -> PGSShrinkResult:
    """Shrink a counterexample using Property-Guided Structural (PGS) delta-debugging.

    ``predicate(candidate)`` must return ``True`` when the candidate still reproduces
    the bug/failure property. Any exception raised while probing candidates is treated
    as ``False`` so structural drops (such as removing a dict key) never abort shrinking.
    """
    active_budget = budget if budget is not None else ShrinkBudget()
    engine = _PGSEngine(value, predicate, active_budget, ast_mode=ast_mode)
    result = engine.run()
    if record_telemetry:
        _record_shrink_telemetry(
            ast_mode=ast_mode,
            budget_exhausted=result.budget_exhausted,
            shrunk=result.shrunk,
            original_metric=result.original_metric,
            minimal_metric=result.minimal_metric,
            shrink_steps=result.shrink_steps,
            evaluations=result.evaluations,
        )
    return result


def pgs_shrink_python_ast(
    source: str,
    predicate: Callable[[str], bool],
    *,
    budget: ShrinkBudget | None = None,
    record_telemetry: bool = True,
) -> PGSShrinkResult:
    """Shrink a Python source string while preserving valid Python syntax (ast.parse)."""
    return pgs_shrink(
        source,
        predicate,
        budget=budget,
        ast_mode=True,
        record_telemetry=record_telemetry,
    )
