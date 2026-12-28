"""Lazy compatibility shim delegating to ``benchmarks.smartscripts.scar_mutant_parity_bench``."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from types import ModuleType
from typing import Any

_TARGET_MODULE = "benchmarks.smartscripts.scar_mutant_parity_bench"
_cached_target: ModuleType | None = None

_FALLBACK_CONSTANTS: dict[str, Any] = {
    "DEFAULT_BENCH_ITERATIONS": 25,
    "DEFAULT_MUTATION_THRESHOLD": 0.85,
}

_CLI_CALLABLES: frozenset[str] = frozenset(
    {
        "build_combined_report",
        "format_combined_summary",
        "format_mutation_summary",
        "format_parity_summary",
        "run_native_vs_python_parity_bench",
        "run_scar_mutation_check",
    }
)


def _is_missing_benchmarks_error(exc: ModuleNotFoundError) -> bool:
    return exc.name == "benchmarks" or (
        exc.name is not None and exc.name.startswith("benchmarks.")
    )


def _load_target() -> ModuleType | None:
    global _cached_target
    if _cached_target is None:
        try:
            _cached_target = importlib.import_module(_TARGET_MODULE)
        except ModuleNotFoundError as exc:
            if _is_missing_benchmarks_error(exc):
                return None
            raise
    return _cached_target


def _make_unavailable_callable(name: str) -> Callable[..., Any]:
    def _unavailable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError(
            f"'{_TARGET_MODULE}.{name}' requires a source checkout "
            "(the 'benchmarks' package is not included in installed wheels)."
        )

    _unavailable.__name__ = name
    return _unavailable


def __getattr__(name: str) -> Any:
    target = _load_target()
    if target is not None:
        return getattr(target, name)
    if name in _FALLBACK_CONSTANTS:
        return _FALLBACK_CONSTANTS[name]
    if name in _CLI_CALLABLES:
        return _make_unavailable_callable(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    target = _load_target()
    if target is None:
        return sorted(set(globals()) | set(_FALLBACK_CONSTANTS) | set(_CLI_CALLABLES))
    return sorted(set(globals()) | set(dir(target)))
