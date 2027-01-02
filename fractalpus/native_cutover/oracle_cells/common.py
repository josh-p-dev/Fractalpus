"""Shared types, constants, retired Oracle stubs, and canonical hashing helpers."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_E_VALUE_THRESHOLD = 20.0
HOOKS_BUCKET_A_VECTOR_COUNT = 128
NATIVE_TARGETS: tuple[str, ...] = ("hooks", "bus_comms", "autopilot")

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

_TARGET_BUILD_SPECS: dict[str, dict[str, Any]] = {
    "hooks": {
        "pkg_rel": ("fractalpus-native", "hooks"),
        "entry": "fractalpus_hooks.main",
        "exe_stem": "fractalpus-hooks",
        "supports_release": True,
    },
    "bus_comms": {
        "pkg_rel": ("fractalpus-native", "bus_comms"),
        "entry": None,
        "exe_stem": "fractalpus-bus-comms",
        "supports_release": True,
    },
    "autopilot": {
        "pkg_rel": ("fractalpus-native", "autopilot"),
        "entry": None,
        "exe_stem": "fractalpus-autopilot",
        "supports_release": True,
    },
}

_STATUS_VOLATILE_KEYS = frozenset({"read_ms", "elapsed_ms", "generated_utc", "timestamp_utc"})
_AUTOPILOT_FIXED_NOW = 1_700_000_000
_VALID_HOOK_DECISIONS = frozenset({"allow", "deny", "block", "ask"})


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


class NativeSubsystemSpec:
    name: str = ""
    thresholds: GateThresholds = GateThresholds()


@dataclass
class EvalConfig:
    candidate_exe: Path | str = ""
    repo_root: Path | str = "."
    e_value_threshold: float = 20.0
    min_trials: int = 1
    iterations: int = 1
    warmup: int = 0
    timeout_s: float = 30.0
    signing_key: bytes | str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


@dataclass
class NativeParetoVerdict:
    approved: bool = False
    reason: str = "fractalpus.arena.native_pareto_oracle was retired in v5.5.0"
    e_value: float = 0.0
    pareto_dominated: bool = False
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"approved": self.approved, "reason": self.reason, "e_value": self.e_value, **self.payload}


class NativeParetoOracle:
    def evaluate(self, adapter: Any, config: Any) -> NativeParetoVerdict:
        raise RuntimeError(
            "fractalpus.arena.native_pareto_oracle was retired in v5.5.0 "
            "(see archive/frontier-2026-12-28)."
        )


def attest_native_pareto_verdict(verdict: Any, signing_key: Any) -> Any:
    raise RuntimeError("fractalpus.arena.native_pareto_oracle was retired in v5.5.0.")


def verify_native_pareto_verdict(verdict: Any, signing_key: Any) -> Any:
    raise RuntimeError("fractalpus.arena.native_pareto_oracle was retired in v5.5.0.")


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value!r}")


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()
