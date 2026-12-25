"""Strict leave-one-out baseline scorer for historical numeric samples."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
import json
import math
from pathlib import Path
import sys
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        import importlib.util as _importlib_util

        loader_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
        spec = _importlib_util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = _importlib_util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter",
            base_dir=Path(__file__).resolve().parent.parent / "scripts",
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")

__all__ = [
    "BaselineScore",
    "score_against_prior_baseline",
]


@dataclass(frozen=True)
class BaselineScore:
    """Result of scoring a sample against its prior rolling baseline."""

    score: float
    sufficient_baseline: bool
    baseline_n: int
    baseline_mean: float | None
    baseline_std: float | None
    sample_value: float
    excluded_self: bool


def _validate_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _to_finite_float(raw: Any, *, label: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise TypeError(f"{label} must be an int or float (not bool), got {type(raw).__name__}")
    val = float(raw)
    if not math.isfinite(val):
        raise ValueError(f"{label} must be finite, got {raw!r}")
    return val


def _extract_value(obj: Any, *, value_key: str) -> float:
    if isinstance(obj, Mapping):
        if value_key not in obj:
            raise ValueError(f"Mapping item is missing required key {value_key!r}")
        raw = obj[value_key]
        return _to_finite_float(raw, label=f"value for key {value_key!r}")
    return _to_finite_float(obj, label="sample value")


def _exclude_self(items: list[Any], sample: Any, *, id_key: str) -> list[Any]:
    if isinstance(sample, Mapping):
        if id_key in sample and sample[id_key] is not None:
            sample_id = sample[id_key]
            return [
                item
                for item in items
                if not (
                    item is sample
                    or (isinstance(item, Mapping) and id_key in item and item[id_key] == sample_id)
                )
            ]

        if any(item is sample for item in items):
            return [item for item in items if item is not sample]

        for idx in range(len(items) - 1, -1, -1):
            item = items[idx]
            if isinstance(item, Mapping) and item == sample:
                return items[:idx] + items[idx + 1 :]
        return items

    for idx in range(len(items) - 1, -1, -1):
        item = items[idx]
        if not isinstance(item, bool) and isinstance(item, (int, float)) and item == sample:
            return items[:idx] + items[idx + 1 :]
    return items


def score_against_prior_baseline(
    history: Iterable[Any],
    sample: Any,
    *,
    min_baseline_n: int = 5,
    window: int = 20,
    value_key: str = "value",
    id_key: str = "id",
    sample_index: int | None = None,
) -> BaselineScore:
    """Score ``sample`` against a prior baseline with strict leave-one-out exclusion.

    Self-exclusion is applied to ``history`` *before* slicing the trailing ``window``
    so that appending an outlier to ``history`` does not shift the baseline window or
    alter the resulting score. When ``sample_index`` is provided, that exact entry is
    excluded from ``history`` before slicing ``window``.
    """
    _validate_positive_int("min_baseline_n", min_baseline_n)
    _validate_positive_int("window", window)

    sample_value = _extract_value(sample, value_key=value_key)
    items = list(history)

    if sample_index is not None:
        if isinstance(sample_index, bool) or not isinstance(sample_index, int):
            raise ValueError(
                f"sample_index must be an int (not bool), got {sample_index!r}"
            )
        if sample_index < 0 or sample_index >= len(items):
            raise IndexError(
                f"sample_index {sample_index} out of range for history of length {len(items)}"
            )
        prior = items[:sample_index] + items[sample_index + 1 :]
        excluded_self = True
    else:
        prior = _exclude_self(items, sample, id_key=id_key)
        excluded_self = len(prior) < len(items)

    prior_window = prior[-window:]
    baseline_n = len(prior_window)

    if baseline_n == 0:
        return BaselineScore(
            score=0.0,
            sufficient_baseline=False,
            baseline_n=0,
            baseline_mean=None,
            baseline_std=None,
            sample_value=sample_value,
            excluded_self=excluded_self,
        )

    vals = [_extract_value(item, value_key=value_key) for item in prior_window]
    mean = sum(vals) / baseline_n
    variance = sum((x - mean) ** 2 for x in vals) / baseline_n
    pstdev = math.sqrt(variance)

    if baseline_n < min_baseline_n:
        return BaselineScore(
            score=0.0,
            sufficient_baseline=False,
            baseline_n=baseline_n,
            baseline_mean=mean,
            baseline_std=pstdev,
            sample_value=sample_value,
            excluded_self=excluded_self,
        )

    if pstdev == 0.0:
        score = 0.0 if sample_value == mean else float(sample_value - mean)
    else:
        score = (sample_value - mean) / pstdev

    return BaselineScore(
        score=score,
        sufficient_baseline=True,
        baseline_n=baseline_n,
        baseline_mean=mean,
        baseline_std=pstdev,
        sample_value=sample_value,
        excluded_self=excluded_self,
    )


def _format_compact_summary(result: BaselineScore) -> dict[str, Any]:
    return {
        "score": round(result.score, 6),
        "sufficient_baseline": result.sufficient_baseline,
        "baseline_n": result.baseline_n,
        "baseline_mean": None if result.baseline_mean is None else round(result.baseline_mean, 6),
        "baseline_std": None if result.baseline_std is None else round(result.baseline_std, 6),
        "sample_value": round(result.sample_value, 6),
        "excluded_self": result.excluded_self,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score a sample against its prior rolling baseline."
    )
    parser.add_argument(
        "--history",
        default="[]",
        help="JSON list string or path to a JSON file containing historical samples.",
    )
    parser.add_argument(
        "--sample",
        required=True,
        help="JSON value for the sample to score.",
    )
    parser.add_argument("--min-baseline-n", type=int, default=5)
    parser.add_argument("--window", type=int, default=20)
    parser.add_argument("--value-key", default="value")
    parser.add_argument("--id-key", default="id")
    parser.add_argument("--sample-index", type=int, default=None)
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full pretty-printed JSON output (takes precedence over --summary).",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line JSON summary output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    history_path = Path(args.history)
    if history_path.is_file():
        history = json.loads(history_path.read_text(encoding="utf-8"))
    else:
        history = json.loads(args.history)

    sample = json.loads(args.sample)

    result = score_against_prior_baseline(
        history,
        sample,
        min_baseline_n=args.min_baseline_n,
        window=args.window,
        value_key=args.value_key,
        id_key=args.id_key,
        sample_index=args.sample_index,
    )

    if args.json:
        print(json.dumps(asdict(result), indent=2), flush=True)
    elif args.summary:
        emit_summary(_format_compact_summary(result))
    else:
        print(json.dumps(asdict(result), indent=2), flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
