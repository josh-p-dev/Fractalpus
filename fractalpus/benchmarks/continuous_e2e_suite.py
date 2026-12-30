"""Continuous End-to-End Benchmark Suite & Regression Gate.

Evaluates continuous E2E benchmark receipts across five axes:
1. ``visual_frame_coherence`` (in [0.0, 1.0])
2. ``spectral_audio_health`` (in [0.0, 1.0])
3. ``hardware_input_purity`` (in [0.0, 1.0], Canon Law 1: zero hollowing shortcuts)
4. ``wall_clock_ms`` (>= 0.0)
5. ``cost_total_usd`` (S0 + S1 + S2 USD receipts)

Enforces:
- Honesty Ladder: ``unit_verified`` vs ``live_verified`` (never inflates).
- Capture Airlock: any capture path inside ``repo_root`` MUST live under
  ``<repo_root>/.ops``; paths outside ``repo_root`` (e.g. temp dirs) are allowed.
- Fail-closed verdicts with actionable remediation.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"

VALID_VERIFICATION_TIERS: frozenset[str] = frozenset(
    {
        "unit_verified",
        "live_verified",
    }
)

BANNED_HOLLOWING_SHORTCUTS: frozenset[str] = frozenset(
    {
        "blender_background_python",
        "bpy_bypass",
        "fluidsynth_cli",
        "reaper_renderproject",
        "curl_download_bypass",
        "urllib_download_bypass",
        "cdp_runtime_evaluate",
        "wm_settext",
        "private_osc_rpc_bypass",
    }
)


def _validate_finite_float(value: Any, name: str, *, min_val: float | None = None, max_val: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if min_val is not None and fval < min_val:
        raise ValueError(f"{name} must be >= {min_val}, got {fval}")
    if max_val is not None and fval > max_val:
        raise ValueError(f"{name} must be <= {max_val}, got {fval}")
    return fval


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


@dataclass(frozen=True)
class CostReceipts:
    """Per-tier USD cost receipts for a benchmark run."""

    s0_usd: float = 0.0
    s1_usd: float = 0.0
    s2_usd: float = 0.0

    def __post_init__(self) -> None:
        s0 = _validate_finite_float(self.s0_usd, "s0_usd", min_val=0.0)
        s1 = _validate_finite_float(self.s1_usd, "s1_usd", min_val=0.0)
        s2 = _validate_finite_float(self.s2_usd, "s2_usd", min_val=0.0)
        object.__setattr__(self, "s0_usd", s0)
        object.__setattr__(self, "s1_usd", s1)
        object.__setattr__(self, "s2_usd", s2)

    @property
    def total_usd(self) -> float:
        """Total USD cost across S0, S1, and S2."""
        return float(self.s0_usd + self.s1_usd + self.s2_usd)

    def to_dict(self) -> dict[str, float]:
        """Serialize cost receipts to a JSON-friendly dictionary."""
        return {
            "s0_usd": self.s0_usd,
            "s1_usd": self.s1_usd,
            "s2_usd": self.s2_usd,
            "total_usd": self.total_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CostReceipts:
        """Deserialize and validate cost receipts from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"cost_receipts must be a mapping, got {type(data).__name__}")
        return cls(
            s0_usd=_validate_finite_float(data.get("s0_usd", 0.0), "s0_usd", min_val=0.0),
            s1_usd=_validate_finite_float(data.get("s1_usd", 0.0), "s1_usd", min_val=0.0),
            s2_usd=_validate_finite_float(data.get("s2_usd", 0.0), "s2_usd", min_val=0.0),
        )


@dataclass(frozen=True)
class BenchmarkReceipt:
    """Structured receipt for a single continuous E2E benchmark run."""

    suite_id: str
    verification_tier: str
    visual_frame_coherence: float
    spectral_audio_health: float
    hardware_input_purity: float
    wall_clock_ms: float
    cost_receipts: CostReceipts
    hollowing_shortcuts_detected: tuple[str, ...] = ()
    capture_paths: tuple[str, ...] = ()
    recorded_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.suite_id, str) or not self.suite_id.strip():
            raise ValueError("suite_id must be a non-empty string")
        if not isinstance(self.verification_tier, str):
            raise TypeError("verification_tier must be a string")
        vfc = _validate_finite_float(
            self.visual_frame_coherence, "visual_frame_coherence", min_val=0.0, max_val=1.0
        )
        sah = _validate_finite_float(
            self.spectral_audio_health, "spectral_audio_health", min_val=0.0, max_val=1.0
        )
        hip = _validate_finite_float(
            self.hardware_input_purity, "hardware_input_purity", min_val=0.0, max_val=1.0
        )
        wcm = _validate_finite_float(self.wall_clock_ms, "wall_clock_ms", min_val=0.0)
        if not isinstance(self.cost_receipts, CostReceipts):
            raise TypeError(
                f"cost_receipts must be a CostReceipts instance, got {type(self.cost_receipts).__name__}"
            )
        shortcuts = tuple(str(s) for s in self.hollowing_shortcuts_detected)
        captures = tuple(str(p) for p in self.capture_paths)
        meta = dict(self.metadata) if self.metadata is not None else {}
        object.__setattr__(self, "visual_frame_coherence", vfc)
        object.__setattr__(self, "spectral_audio_health", sah)
        object.__setattr__(self, "hardware_input_purity", hip)
        object.__setattr__(self, "wall_clock_ms", wcm)
        object.__setattr__(self, "hollowing_shortcuts_detected", shortcuts)
        object.__setattr__(self, "capture_paths", captures)
        object.__setattr__(self, "recorded_utc", str(self.recorded_utc))
        object.__setattr__(self, "metadata", meta)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this receipt to a JSON-friendly dictionary."""
        return {
            "schema_version": SCHEMA_VERSION,
            "suite_id": self.suite_id,
            "verification_tier": self.verification_tier,
            "visual_frame_coherence": self.visual_frame_coherence,
            "spectral_audio_health": self.spectral_audio_health,
            "hardware_input_purity": self.hardware_input_purity,
            "wall_clock_ms": self.wall_clock_ms,
            "cost_receipts": self.cost_receipts.to_dict(),
            "hollowing_shortcuts_detected": list(self.hollowing_shortcuts_detected),
            "capture_paths": list(self.capture_paths),
            "recorded_utc": self.recorded_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BenchmarkReceipt:
        """Deserialize and validate a benchmark receipt from a mapping."""
        if not isinstance(data, Mapping):
            raise TypeError(f"BenchmarkReceipt data must be a mapping, got {type(data).__name__}")
        raw_cost = data.get("cost_receipts")
        if isinstance(raw_cost, CostReceipts):
            cost = raw_cost
        elif isinstance(raw_cost, Mapping):
            cost = CostReceipts.from_dict(raw_cost)
        elif raw_cost is None:
            cost = CostReceipts()
        else:
            raise ValueError(f"cost_receipts must be a mapping or CostReceipts, got {type(raw_cost).__name__}")

        raw_shortcuts = data.get("hollowing_shortcuts_detected", ())
        if isinstance(raw_shortcuts, (str, bytes)) or not isinstance(raw_shortcuts, Sequence):
            raise TypeError("hollowing_shortcuts_detected must be a sequence of strings")

        raw_captures = data.get("capture_paths", ())
        if isinstance(raw_captures, (str, bytes)) or not isinstance(raw_captures, Sequence):
            raise TypeError("capture_paths must be a sequence of strings")

        raw_meta = data.get("metadata", {})
        if not isinstance(raw_meta, Mapping):
            raise TypeError("metadata must be a mapping")

        return cls(
            suite_id=data["suite_id"],
            verification_tier=data["verification_tier"],
            visual_frame_coherence=data["visual_frame_coherence"],
            spectral_audio_health=data["spectral_audio_health"],
            hardware_input_purity=data["hardware_input_purity"],
            wall_clock_ms=data["wall_clock_ms"],
            cost_receipts=cost,
            hollowing_shortcuts_detected=tuple(str(s) for s in raw_shortcuts),
            capture_paths=tuple(str(p) for p in raw_captures),
            recorded_utc=str(data.get("recorded_utc", "")),
            metadata=dict(raw_meta),
        )


@dataclass(frozen=True)
class RegressionTolerances:
    """Allowed regression tolerances for continuous E2E benchmark gating."""

    visual_frame_coherence_max_drop: float = 0.02
    spectral_audio_health_max_drop: float = 0.02
    hardware_input_purity_max_drop: float = 0.0
    min_hardware_input_purity: float = 1.0
    wall_clock_ms_max_increase_ratio: float = 0.10
    cost_usd_max_increase_ratio: float = 0.10

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "visual_frame_coherence_max_drop",
            _validate_finite_float(self.visual_frame_coherence_max_drop, "visual_frame_coherence_max_drop", min_val=0.0),
        )
        object.__setattr__(
            self,
            "spectral_audio_health_max_drop",
            _validate_finite_float(self.spectral_audio_health_max_drop, "spectral_audio_health_max_drop", min_val=0.0),
        )
        object.__setattr__(
            self,
            "hardware_input_purity_max_drop",
            _validate_finite_float(self.hardware_input_purity_max_drop, "hardware_input_purity_max_drop", min_val=0.0),
        )
        object.__setattr__(
            self,
            "min_hardware_input_purity",
            _validate_finite_float(self.min_hardware_input_purity, "min_hardware_input_purity", min_val=0.0, max_val=1.0),
        )
        object.__setattr__(
            self,
            "wall_clock_ms_max_increase_ratio",
            _validate_finite_float(self.wall_clock_ms_max_increase_ratio, "wall_clock_ms_max_increase_ratio", min_val=0.0),
        )
        object.__setattr__(
            self,
            "cost_usd_max_increase_ratio",
            _validate_finite_float(self.cost_usd_max_increase_ratio, "cost_usd_max_increase_ratio", min_val=0.0),
        )

    def to_dict(self) -> dict[str, float]:
        """Serialize tolerances to a JSON-friendly dictionary."""
        return {
            "visual_frame_coherence_max_drop": self.visual_frame_coherence_max_drop,
            "spectral_audio_health_max_drop": self.spectral_audio_health_max_drop,
            "hardware_input_purity_max_drop": self.hardware_input_purity_max_drop,
            "min_hardware_input_purity": self.min_hardware_input_purity,
            "wall_clock_ms_max_increase_ratio": self.wall_clock_ms_max_increase_ratio,
            "cost_usd_max_increase_ratio": self.cost_usd_max_increase_ratio,
        }


@dataclass(frozen=True)
class CaptureAirlockResult:
    """Result of validating capture paths against the repository airlock."""

    passed: bool
    repo_root: str
    checked_paths: tuple[str, ...]
    violations: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        """Serialize this airlock result to a JSON-friendly dictionary."""
        return {
            "passed": self.passed,
            "repo_root": self.repo_root,
            "checked_paths": list(self.checked_paths),
            "violations": [dict(v) for v in self.violations],
        }


@dataclass(frozen=True)
class BenchmarkGateReport:
    """Aggregated fail-closed report for the continuous E2E benchmark gate."""

    schema_version: str
    verdict: str
    passed: bool
    verification_tier: str
    require_live: bool
    axis_deltas: dict[str, float]
    failed_axes: list[str]
    airlock: CaptureAirlockResult
    remediation: list[str]
    summary: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this report to a JSON-friendly dictionary."""
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "passed": self.passed,
            "verification_tier": self.verification_tier,
            "require_live": self.require_live,
            "axis_deltas": dict(self.axis_deltas),
            "failed_axes": list(self.failed_axes),
            "airlock": self.airlock.to_dict(),
            "remediation": list(self.remediation),
            "summary": self.summary,
            "details": dict(self.details),
        }


def validate_verification_tier(tier: str, *, require_live: bool = False) -> tuple[bool, str]:
    """Validate a benchmark verification tier under the Honesty Ladder."""
    if not isinstance(tier, str) or tier not in VALID_VERIFICATION_TIERS:
        return (
            False,
            f"unrecognized verification_tier {tier!r}; expected one of {sorted(VALID_VERIFICATION_TIERS)}",
        )
    if require_live and tier != "live_verified":
        return (
            False,
            f"verification_tier {tier!r} cannot satisfy require_live=True; must be 'live_verified'",
        )
    return True, f"verification_tier {tier!r} accepted"


def validate_capture_airlock(
    capture_paths: Sequence[str | Path],
    repo_root: str | Path,
) -> CaptureAirlockResult:
    """Ensure no capture path leaks into tracked repository space outside ``.ops/``."""
    resolved_root = Path(repo_root).resolve()
    ops_root = (resolved_root / ".ops").resolve()
    checked: list[str] = []
    violations: list[dict[str, str]] = []

    for raw in capture_paths:
        raw_path = Path(raw)
        resolved_path = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (resolved_root / raw_path).resolve()
        )
        checked.append(str(resolved_path))
        if _is_relative_to(resolved_path, resolved_root) and not _is_relative_to(resolved_path, ops_root):
            violations.append(
                {
                    "path": str(resolved_path),
                    "reason": (
                        f"capture path is inside repo_root ({resolved_root}) "
                        f"outside airlocked .ops/ ({ops_root})"
                    ),
                }
            )

    return CaptureAirlockResult(
        passed=len(violations) == 0,
        repo_root=str(resolved_root),
        checked_paths=tuple(checked),
        violations=tuple(violations),
    )


def load_benchmark_receipt(path: str | Path) -> BenchmarkReceipt:
    """Load and validate a ``BenchmarkReceipt`` from a JSON file."""
    file_path = Path(path)
    raw = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Expected JSON object in {file_path}, got {type(raw).__name__}")
    return BenchmarkReceipt.from_dict(raw)


def save_benchmark_receipt(receipt: BenchmarkReceipt, path: str | Path) -> Path:
    """Save a ``BenchmarkReceipt`` as formatted JSON, creating parent directories."""
    file_path = Path(path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    file_path.write_text(json.dumps(receipt.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return file_path


def evaluate_benchmark_regression(
    current: BenchmarkReceipt,
    baseline: BenchmarkReceipt | None = None,
    *,
    tolerances: RegressionTolerances | None = None,
    repo_root: str | Path = ".",
    require_live: bool = False,
) -> BenchmarkGateReport:
    """Evaluate a benchmark receipt (and optional baseline) fail-closed."""
    tol = tolerances if tolerances is not None else RegressionTolerances()
    failed_axes: list[str] = []
    remediation: list[str] = []
    axis_deltas: dict[str, float] = {}

    # 1. Verification tier (Honesty Ladder)
    tier_ok, tier_reason = validate_verification_tier(
        current.verification_tier, require_live=require_live
    )
    if not tier_ok:
        failed_axes.append("verification_tier")
        remediation.append(
            f"Re-run the continuous E2E benchmark with a valid verification tier ({tier_reason})."
        )

    # 2. Capture Airlock
    airlock = validate_capture_airlock(current.capture_paths, repo_root)
    if not airlock.passed:
        failed_axes.append("capture_airlock")
        remediation.append(
            "Move all in-repo benchmark captures under `<repo_root>/.ops/` or outside the repository."
        )

    # 3. Canon Law 1: Hardware Input Purity & Zero Hollowing Shortcuts
    purity_failed = False
    if current.hollowing_shortcuts_detected:
        purity_failed = True
        remediation.append(
            "Remove banned hollowing shortcuts from the benchmark run: "
            + ", ".join(current.hollowing_shortcuts_detected)
        )
    if current.hardware_input_purity < tol.min_hardware_input_purity:
        purity_failed = True
        remediation.append(
            f"Restore hardware_input_purity >= {tol.min_hardware_input_purity:.3f} "
            f"(got {current.hardware_input_purity:.3f})."
        )
    if baseline is not None:
        hip_drop = baseline.hardware_input_purity - current.hardware_input_purity
        if hip_drop > tol.hardware_input_purity_max_drop:
            purity_failed = True
            remediation.append(
                f"Investigate hardware_input_purity drop of {hip_drop:.4f} "
                f"(max allowed {tol.hardware_input_purity_max_drop:.4f})."
            )
    if purity_failed:
        failed_axes.append("hardware_input_purity")

    # 4. Baseline regression axes
    if baseline is not None:
        axis_deltas = {
            "visual_frame_coherence": current.visual_frame_coherence - baseline.visual_frame_coherence,
            "spectral_audio_health": current.spectral_audio_health - baseline.spectral_audio_health,
            "hardware_input_purity": current.hardware_input_purity - baseline.hardware_input_purity,
            "wall_clock_ms": current.wall_clock_ms - baseline.wall_clock_ms,
            "cost_total_usd": current.cost_receipts.total_usd - baseline.cost_receipts.total_usd,
        }

        vfc_drop = baseline.visual_frame_coherence - current.visual_frame_coherence
        if vfc_drop > tol.visual_frame_coherence_max_drop:
            failed_axes.append("visual_frame_coherence")
            remediation.append(
                f"Investigate visual_frame_coherence regression: dropped {vfc_drop:.4f} "
                f"(max allowed {tol.visual_frame_coherence_max_drop:.4f})."
            )

        sah_drop = baseline.spectral_audio_health - current.spectral_audio_health
        if sah_drop > tol.spectral_audio_health_max_drop:
            failed_axes.append("spectral_audio_health")
            remediation.append(
                f"Investigate spectral_audio_health regression: dropped {sah_drop:.4f} "
                f"(max allowed {tol.spectral_audio_health_max_drop:.4f})."
            )

        if baseline.wall_clock_ms == 0.0:
            wall_regressed = current.wall_clock_ms > 0.0
        else:
            wall_regressed = current.wall_clock_ms > baseline.wall_clock_ms * (
                1.0 + tol.wall_clock_ms_max_increase_ratio
            )
        if wall_regressed:
            failed_axes.append("wall_clock_ms")
            remediation.append(
                f"Investigate wall_clock_ms regression: {current.wall_clock_ms:.2f}ms vs "
                f"baseline {baseline.wall_clock_ms:.2f}ms "
                f"(max increase ratio {tol.wall_clock_ms_max_increase_ratio:.2%})."
            )

        base_cost = baseline.cost_receipts.total_usd
        curr_cost = current.cost_receipts.total_usd
        if base_cost == 0.0:
            cost_regressed = curr_cost > 0.0
        else:
            cost_regressed = curr_cost > base_cost * (1.0 + tol.cost_usd_max_increase_ratio)
        if cost_regressed:
            failed_axes.append("cost_total_usd")
            remediation.append(
                f"Investigate cost_total_usd regression: ${curr_cost:.6f} vs "
                f"baseline ${base_cost:.6f} "
                f"(max increase ratio {tol.cost_usd_max_increase_ratio:.2%})."
            )

    passed = len(failed_axes) == 0
    verdict = "pass" if passed else "block"
    deduped_remediation = _dedupe_preserve_order(remediation)
    if passed:
        summary = (
            f"continuous E2E benchmark gate passed "
            f"(suite_id={current.suite_id}, tier={current.verification_tier})"
        )
    else:
        summary = (
            f"continuous E2E benchmark gate blocked "
            f"(suite_id={current.suite_id}, failed_axes={', '.join(failed_axes)})"
        )

    return BenchmarkGateReport(
        schema_version=SCHEMA_VERSION,
        verdict=verdict,
        passed=passed,
        verification_tier=current.verification_tier,
        require_live=require_live,
        axis_deltas=axis_deltas,
        failed_axes=failed_axes,
        airlock=airlock,
        remediation=deduped_remediation,
        summary=summary,
        details={
            "suite_id": current.suite_id,
            "current": current.to_dict(),
            "baseline": baseline.to_dict() if baseline is not None else None,
            "tolerances": tol.to_dict(),
            "tier_reason": tier_reason,
        },
    )


def _coerce_receipt(
    value: BenchmarkReceipt | Mapping[str, Any] | str | Path,
) -> BenchmarkReceipt:
    if isinstance(value, BenchmarkReceipt):
        return value
    if isinstance(value, Mapping):
        return BenchmarkReceipt.from_dict(value)
    if isinstance(value, (str, Path)):
        return load_benchmark_receipt(value)
    raise ValueError(f"Unsupported benchmark receipt input type: {type(value).__name__}")


def run_continuous_e2e_benchmark_gate(
    current: BenchmarkReceipt | Mapping[str, Any] | str | Path | None,
    baseline: BenchmarkReceipt | Mapping[str, Any] | str | Path | None = None,
    *,
    tolerances: RegressionTolerances | None = None,
    repo_root: str | Path = ".",
    require_live: bool = False,
) -> BenchmarkGateReport:
    """Coerce inputs and run the continuous E2E benchmark gate fail-closed."""
    resolved_root = str(Path(repo_root).resolve())
    empty_airlock = CaptureAirlockResult(
        passed=True,
        repo_root=resolved_root,
        checked_paths=(),
        violations=(),
    )

    if current is None:
        return BenchmarkGateReport(
            schema_version=SCHEMA_VERSION,
            verdict="block",
            passed=False,
            verification_tier="",
            require_live=require_live,
            axis_deltas={},
            failed_axes=["receipt_missing"],
            airlock=empty_airlock,
            remediation=[
                "Provide a valid current BenchmarkReceipt (object, mapping, or JSON path) to run the benchmark gate.",
            ],
            summary="continuous E2E benchmark gate blocked: current receipt is missing",
            details={"error": "current receipt is None"},
        )

    try:
        current_receipt = _coerce_receipt(current)
        baseline_receipt = _coerce_receipt(baseline) if baseline is not None else None
        return evaluate_benchmark_regression(
            current_receipt,
            baseline_receipt,
            tolerances=tolerances,
            repo_root=repo_root,
            require_live=require_live,
        )
    except Exception as exc:  # noqa: BLE001
        return BenchmarkGateReport(
            schema_version=SCHEMA_VERSION,
            verdict="block",
            passed=False,
            verification_tier="",
            require_live=require_live,
            axis_deltas={},
            failed_axes=["receipt_error"],
            airlock=empty_airlock,
            remediation=[
                f"Fix the benchmark receipt input error ({type(exc).__name__}: {exc}) and re-run the gate.",
            ],
            summary=f"continuous E2E benchmark gate failed closed: {type(exc).__name__}: {exc}",
            details={"error_type": type(exc).__name__, "error": str(exc)},
        )


__all__ = [
    "BANNED_HOLLOWING_SHORTCUTS",
    "SCHEMA_VERSION",
    "VALID_VERIFICATION_TIERS",
    "BenchmarkGateReport",
    "BenchmarkReceipt",
    "CaptureAirlockResult",
    "CostReceipts",
    "RegressionTolerances",
    "evaluate_benchmark_regression",
    "load_benchmark_receipt",
    "run_continuous_e2e_benchmark_gate",
    "save_benchmark_receipt",
    "validate_capture_airlock",
    "validate_verification_tier",
]
