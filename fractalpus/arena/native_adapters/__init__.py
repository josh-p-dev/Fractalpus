"""Discoverable native subsystem adapter registry and frozen protocol contract.

Pure Python 3.10+ stdlib only. Built-in adapters (`autopilot`, `hooks`,
`status_comms`) are statically imported and registered, and additional adapters
are discovered dynamically via `pkgutil.iter_modules`.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import importlib
import importlib.util
import json
from pathlib import Path
import pkgutil
from typing import Any, Protocol, runtime_checkable

__all__ = (
    "ParityVector",
    "NormalizedOutcome",
    "GateThresholds",
    "NativeSubsystemSpec",
    "GenericNativeAdapter",
    "AutopilotAdapter",
    "HooksNativeAdapter",
    "StatusCommsAdapter",
    "register_native_adapter",
    "ensure_builtin_adapters_registered",
    "list_builtin_native_adapters",
    "discover_native_adapters",
    "get_native_adapter",
    "benchmark_builtin_adapter_pareto",
)

_BUILTIN_REGISTRY: dict[str, NativeSubsystemSpec] = {}
_CAPTURE_STACK: list[dict[str, NativeSubsystemSpec]] = []


@dataclass(frozen=True)
class ParityVector:
    """Single deterministic parity or contract test vector for a native subsystem."""

    vector_id: str
    category: str = "parity"
    stdin_bytes: bytes = b""
    args: tuple[str, ...] = ()
    env_overrides: dict[str, str] = field(default_factory=dict)
    fixture_spec: dict[str, Any] = field(default_factory=dict)
    expected_exit_code: int | None = None
    expected_decision: str | None = None
    harness: str = "antigravity"
    timeout_s: float = 15.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NormalizedOutcome:
    """Normalized execution result used to compare baseline vs candidate parity."""

    exit_code: int
    verdict: Any
    ok: bool = True
    error: str | None = None
    raw_stdout_excerpt: str = ""
    raw_stderr_excerpt: str = ""

    def matches(self, other: NormalizedOutcome) -> bool:
        """Return True iff both outcomes succeeded cleanly with identical exit code and verdict."""
        return (
            self.ok
            and other.ok
            and self.error is None
            and other.error is None
            and self.exit_code == other.exit_code
            and self.verdict == other.verdict
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this outcome into a JSON-compatible dictionary."""
        return {
            "exit_code": self.exit_code,
            "verdict": self.verdict,
            "ok": self.ok,
            "error": self.error,
            "raw_stdout_excerpt": self.raw_stdout_excerpt,
            "raw_stderr_excerpt": self.raw_stderr_excerpt,
        }


@dataclass(frozen=True)
class GateThresholds:
    """Performance, parity, and sequential-testing gate thresholds for a subsystem."""

    max_median_ms: float | None = None
    min_speedup_vs_baseline: float | None = None
    max_peak_ram_mb: float | None = None
    min_parity_rate: float = 1.0
    warmup_runs: int = 1
    measured_runs: int = 1
    alpha: float = 0.05
    e_value_threshold: float = 20.0


@runtime_checkable
class NativeSubsystemSpec(Protocol):
    """Protocol implemented by every pluggable native subsystem adapter."""

    name: str
    thresholds: GateThresholds

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]: ...

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None: ...

    def build_baseline_cmd(self, repo_root: Path, workdir: Path, vector: ParityVector) -> list[str]: ...

    def build_candidate_cmd(self, candidate_exe: Path | str, workdir: Path, vector: ParityVector) -> list[str]: ...

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome: ...


def _default_normalizer(
    exit_code: int,
    stdout: bytes,
    stderr: bytes,
    vector: ParityVector,
    workdir: Path,
) -> NormalizedOutcome:
    """Parse stdout as JSON when valid, otherwise return stripped UTF-8 text."""
    del vector, workdir
    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    parsed: Any = out_text
    if out_text:
        try:
            parsed = json.loads(out_text)
        except (ValueError, TypeError):
            parsed = out_text
    return NormalizedOutcome(
        exit_code=exit_code,
        verdict=parsed,
        ok=True,
        raw_stdout_excerpt=out_text[:240],
        raw_stderr_excerpt=err_text[:240],
    )


@dataclass
class GenericNativeAdapter:
    """Reusable dataclass implementation of `NativeSubsystemSpec`."""

    name: str
    vectors: Sequence[ParityVector] | Callable[[Path], Sequence[ParityVector]] = ()
    baseline_cmd_builder: Callable[[Path, Path, ParityVector], list[str]] | None = None
    candidate_cmd_builder: Callable[[Path | str, Path, ParityVector], list[str]] | None = None
    normalizer: Callable[[int, bytes, bytes, ParityVector, Path], NormalizedOutcome] | None = None
    workdir_preparer: Callable[[Path, ParityVector, Path], None] | None = None
    thresholds: GateThresholds = field(default_factory=GateThresholds)

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        if callable(self.vectors):
            return list(self.vectors(Path(repo_root)))
        return list(self.vectors)

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        if self.workdir_preparer is not None:
            self.workdir_preparer(Path(workdir), vector, Path(repo_root))

    def build_baseline_cmd(self, repo_root: Path, workdir: Path, vector: ParityVector) -> list[str]:
        if self.baseline_cmd_builder is None:
            raise NotImplementedError(f"Adapter {self.name!r} has no baseline_cmd_builder.")
        return list(self.baseline_cmd_builder(Path(repo_root), Path(workdir), vector))

    def build_candidate_cmd(self, candidate_exe: Path | str, workdir: Path, vector: ParityVector) -> list[str]:
        if self.candidate_cmd_builder is not None:
            return list(self.candidate_cmd_builder(candidate_exe, Path(workdir), vector))
        return [str(candidate_exe), *vector.args]

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        fn = self.normalizer if self.normalizer is not None else _default_normalizer
        return fn(exit_code, stdout, stderr, vector, Path(workdir))


def _active_registry() -> dict[str, NativeSubsystemSpec]:
    if _CAPTURE_STACK:
        return _CAPTURE_STACK[-1]
    return _BUILTIN_REGISTRY


def _store_adapter(adapter: NativeSubsystemSpec, explicit_name: str | None = None) -> NativeSubsystemSpec:
    name = explicit_name or getattr(adapter, "name", "")
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Registered native adapter must define a non-empty string `name`.")
    if explicit_name and hasattr(adapter, "name") and getattr(adapter, "name") != explicit_name:
        try:
            setattr(adapter, "name", explicit_name)
        except (AttributeError, TypeError):
            pass
    _active_registry()[name.strip()] = adapter
    return adapter


def _instantiate_and_register(obj: Any, explicit_name: str | None = None) -> Any:
    if isinstance(obj, type):
        instance = obj()
        if not isinstance(instance, NativeSubsystemSpec):
            raise TypeError(f"{obj.__name__}() does not satisfy NativeSubsystemSpec.")
        _store_adapter(instance, explicit_name)
        return obj
    if isinstance(obj, NativeSubsystemSpec):
        _store_adapter(obj, explicit_name)
        return obj
    if callable(obj):
        instance = obj()
        if not isinstance(instance, NativeSubsystemSpec):
            raise TypeError(f"{getattr(obj, '__name__', repr(obj))}() does not satisfy NativeSubsystemSpec.")
        _store_adapter(instance, explicit_name)
        return obj
    raise TypeError(f"Unsupported object for register_native_adapter: {type(obj).__name__}")


def register_native_adapter(target_or_name: Any = None) -> Any:
    """Register a native subsystem adapter class, zero-arg factory, or instance.

    Supports `@register_native_adapter`, `@register_native_adapter("name")`,
    and direct `register_native_adapter(adapter_instance)`.
    """
    if target_or_name is None:
        return lambda obj: _instantiate_and_register(obj, explicit_name=None)
    if isinstance(target_or_name, str):
        explicit_name = target_or_name.strip()
        return lambda obj: _instantiate_and_register(obj, explicit_name=explicit_name)
    return _instantiate_and_register(target_or_name, explicit_name=None)


def _import_external_module(mod_name: str, mod_path: Path, captured: dict[str, NativeSubsystemSpec]) -> None:
    synthetic_name = f"_fractalpus_ext_native_adapter_{mod_name}"
    spec = importlib.util.spec_from_file_location(synthetic_name, mod_path)
    if spec is None or spec.loader is None:
        return
    module = importlib.util.module_from_spec(spec)
    _CAPTURE_STACK.append(captured)
    try:
        spec.loader.exec_module(module)
    finally:
        _CAPTURE_STACK.pop()

    direct = getattr(module, "NATIVE_ADAPTER", None)
    if isinstance(direct, NativeSubsystemSpec):
        captured.setdefault(direct.name, direct)
    factory = getattr(module, "create_adapter", None)
    if callable(factory):
        instance = factory()
        if isinstance(instance, NativeSubsystemSpec):
            captured.setdefault(instance.name, instance)


def _discover_external_dir(pkg_dir: Path) -> dict[str, NativeSubsystemSpec]:
    captured: dict[str, NativeSubsystemSpec] = {}
    if not pkg_dir.is_dir():
        return captured
    for info in pkgutil.iter_modules([str(pkg_dir)]):
        if info.name.startswith("_"):
            continue
        mod_file = pkg_dir / f"{info.name}.py"
        if not mod_file.is_file():
            mod_file = pkg_dir / info.name / "__init__.py"
        if mod_file.is_file():
            _import_external_module(info.name, mod_file, captured)
    return captured


def discover_native_adapters(package_dir: Path | str | None = None) -> dict[str, NativeSubsystemSpec]:
    """Dynamically discover all native subsystem adapters using `pkgutil.iter_modules`."""
    if package_dir is not None:
        return _discover_external_dir(Path(package_dir))
    ensure_builtin_adapters_registered()
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_"):
            continue
        importlib.import_module(f"{__name__}.{info.name}")
    return dict(_BUILTIN_REGISTRY)


def get_native_adapter(name: str, package_dir: Path | str | None = None) -> NativeSubsystemSpec:
    """Return a discovered native subsystem adapter by name or raise `KeyError`."""
    if package_dir is None:
        ensure_builtin_adapters_registered()
    adapters = discover_native_adapters(package_dir=package_dir)
    if name not in adapters:
        available = ", ".join(sorted(adapters))
        raise KeyError(f"Unknown native adapter {name!r} (available: {available})")
    return adapters[name]


# Static runtime imports placed after core registry definitions to avoid circular imports.
from .autopilot import AutopilotAdapter
from .hooks import HooksNativeAdapter
from .status_comms import StatusCommsAdapter

_BUILTIN_ADAPTER_FACTORIES: dict[str, Callable[[], NativeSubsystemSpec]] = {
    "autopilot": AutopilotAdapter,
    "hooks": HooksNativeAdapter,
    "status_comms": StatusCommsAdapter,
}


def ensure_builtin_adapters_registered() -> dict[str, NativeSubsystemSpec]:
    """Ensure built-in adapters are registered without overwriting existing overrides."""
    for name, factory in _BUILTIN_ADAPTER_FACTORIES.items():
        if name not in _BUILTIN_REGISTRY:
            _BUILTIN_REGISTRY[name] = factory()
    return {name: _BUILTIN_REGISTRY[name] for name in _BUILTIN_ADAPTER_FACTORIES}


def list_builtin_native_adapters() -> dict[str, NativeSubsystemSpec]:
    """Return the mapping of built-in native subsystem adapters."""
    return ensure_builtin_adapters_registered()


def benchmark_builtin_adapter_pareto(
    adapter_name: str,
    candidate_exe: Path | str,
    repo_root: Path | str,
    *,
    release_tag: str = "unreleased",
    commit_sha: str = "unknown",
    warmup_runs: int | None = None,
    measured_runs: int | None = None,
    limit: int | None = None,
    oracle: Any | None = None,
) -> Any:
    """Evaluate a built-in adapter against a candidate executable using `NativeParetoOracle`."""
    from fractalpus.arena.native_pareto_oracle import EvalConfig, NativeParetoOracle

    builtins = ensure_builtin_adapters_registered()
    if adapter_name not in builtins:
        available = ", ".join(sorted(builtins))
        raise KeyError(f"Unknown built-in native adapter {adapter_name!r} (available: {available})")
    adapter = builtins[adapter_name]
    active_oracle = oracle if oracle is not None else NativeParetoOracle()
    config = EvalConfig(
        repo_root=Path(repo_root).resolve(),
        candidate_exe=Path(candidate_exe).resolve(),
        release_tag=release_tag,
        commit_sha=commit_sha,
        warmup_runs=warmup_runs,
        measured_runs=measured_runs,
        limit=limit,
    )
    return active_oracle.evaluate(adapter, config)
