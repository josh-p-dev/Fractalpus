"""Live, app-agnostic multi-step cross-app workflow runner for Ghost Hands.

Orchestrates parallel isolated private Chrome profiles and arbitrary desktop
HWNDs/displays under 100% Canon Law 1 (Hybrid Read / Hardware Write):
- Read: read-only UIA/accessibility tree queries and normalized landmark layout.
- Write: genuine OS hardware input events (SendInput, uinput, XTest, CGEvent,
  evdev) with continuous non-teleporting pointer trajectories and non-zero
  pre/post visual pixel delta.
- Headroom-governed concurrency via ``SeatAutoScaler`` with ZERO artificial
  upper caps (no MAX_SEATS / MAX_WORKERS / MAX_TABS / HARD_CAP_* clamps).
- Hard Privacy Rail: receipt bundles written only to ``.ops/captures`` (or
  subdirectories thereof) inside a git repo, or outside all git repos/worktrees.
- Tamper-evident SHA-256 receipt chains verified via ``audit_capture_bundle``.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import tempfile
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    InputPurityVerdict,
    InputPurityViolation,
    _scan_banned_shortcuts,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
)
from fractalpus.ghost_hands.purity_auditor import (
    DEFAULT_MAX_STEP_PX,
    DEFAULT_MAX_VELOCITY_PX_PER_MS,
    EXTENDED_VALID_HARDWARE_BACKENDS,
    GENESIS_PREV_HASH,
    POINTER_ACTIONS,
    audit_capture_bundle,
    compute_receipt_chain_hash,
    seal_receipt_chain,
)
from fractalpus.ghost_hands.seat_autoscaler import (
    SEAT_PROFILES,
    SeatAutoScaler,
    SeatHostTelemetry,
)

__all__ = [
    "VALID_SEAT_KINDS",
    "CrossAppRunResult",
    "CrossAppStep",
    "CrossAppWorkflow",
    "HardwareActionSpec",
    "SeatSchedulePlan",
    "SemanticTargetDescriptor",
    "StepExecutionResult",
    "WindowBounds",
    "load_workflow_from_json",
    "plan_cross_app_seats",
    "resolve_target_point",
    "run_cross_app_workflow",
    "validate_receipt_output_dir",
    "validate_step_purity",
    "validate_workflow_dag",
    "verify_cross_app_receipt_chain",
]

VALID_SEAT_KINDS: frozenset[str] = frozenset({"chrome_profile", "desktop_hwnd"})

_BANNED_PIXEL_TABLE_KEYS: frozenset[str] = frozenset(
    {
        "pixel_table",
        "hardcoded_coords",
        "screen_pixel_table",
        "coord_table",
        "absolute_coords",
    }
)

_EXTENDED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_OSC_RPC", re.compile(r"\bpythonosc\b", re.IGNORECASE), "pythonosc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bxmlrpc\b", re.IGNORECASE), "xmlrpc"),
    ("SHORTCUT_OSC_RPC", re.compile(r"\bjsonrpc\b", re.IGNORECASE), "jsonrpc"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bcdp_evaluate\b", re.IGNORECASE), "cdp_evaluate"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bpage\.evaluate\b", re.IGNORECASE), "page.evaluate"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bSendMessageW\b", re.IGNORECASE), "SendMessageW"),
    ("SHORTCUT_WIN_MSG", re.compile(r"\bPostMessageW\b", re.IGNORECASE), "PostMessageW"),
)

_CHAIN_HASH_KEYS: tuple[str, ...] = ("chain_hash", "entry_sha256", "receipt_sha256")


def _purity_fail(code: str, reason: str) -> InputPurityViolation:
    return InputPurityViolation(
        InputPurityVerdict(
            ok=False,
            exit_code=INPUT_PURITY_EXIT_CODE,
            violations=(code,),
            reason=reason,
            hardware_event_count=0,
            pixel_delta=0.0,
            pre_capture_sha256=None,
            post_capture_sha256=None,
        )
    )


def _iter_mapping_keys(obj: Any) -> list[str]:
    keys: list[str] = []
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                keys.append(k)
            keys.extend(_iter_mapping_keys(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            keys.extend(_iter_mapping_keys(item))
    return keys


def _iter_strings(obj: Any) -> list[str]:
    found: list[str] = []
    if isinstance(obj, str):
        found.append(obj)
    elif isinstance(obj, Mapping):
        for k, v in obj.items():
            if isinstance(k, str):
                found.append(k)
            found.extend(_iter_strings(v))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(_iter_strings(item))
    return found


def _parse_float(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    return fval if math.isfinite(fval) else None


@dataclass(frozen=True)
class WindowBounds:
    """Logical window bounding rectangle with DPI scale factor."""

    x: int
    y: int
    width: int
    height: int
    dpi_scale: float = 1.0

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"WindowBounds width and height must be > 0, got ({self.width}, {self.height})")
        if not math.isfinite(self.dpi_scale) or self.dpi_scale <= 0.0:
            raise ValueError(f"WindowBounds dpi_scale must be finite and > 0, got {self.dpi_scale}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "dpi_scale": self.dpi_scale,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> WindowBounds:
        return cls(
            x=int(data["x"]),
            y=int(data["y"]),
            width=int(data["width"]),
            height=int(data["height"]),
            dpi_scale=float(data.get("dpi_scale", 1.0)),
        )


@dataclass(frozen=True)
class SemanticTargetDescriptor:
    """Resolution-independent UI target descriptor (Canon Law 1 Hybrid Read)."""

    role: str
    name: str
    state: str = ""
    norm_x: float = 0.5
    norm_y: float = 0.5
    norm_w: float = 0.0
    norm_h: float = 0.0
    landmark_id: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("norm_x", "norm_y", "norm_w", "norm_h"):
            val = getattr(self, field_name)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)):
                raise ValueError(f"{field_name} must be a finite number in [0.0, 1.0], got {val!r}")
            if not (0.0 <= float(val) <= 1.0):
                raise ValueError(f"{field_name} must be in [0.0, 1.0], got {val!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "name": self.name,
            "state": self.state,
            "norm_x": self.norm_x,
            "norm_y": self.norm_y,
            "norm_w": self.norm_w,
            "norm_h": self.norm_h,
            "landmark_id": self.landmark_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SemanticTargetDescriptor:
        return cls(
            role=str(data.get("role", "")),
            name=str(data.get("name", "")),
            state=str(data.get("state", "")),
            norm_x=float(data.get("norm_x", 0.5)),
            norm_y=float(data.get("norm_y", 0.5)),
            norm_w=float(data.get("norm_w", 0.0)),
            norm_h=float(data.get("norm_h", 0.0)),
            landmark_id=str(data["landmark_id"]) if data.get("landmark_id") is not None else None,
        )


@dataclass(frozen=True)
class HardwareActionSpec:
    """Specification of a genuine OS hardware input action."""

    action: str
    backend: str = "win32_sendinput"
    params: dict[str, Any] = field(default_factory=dict)
    trajectory: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "backend": self.backend,
            "params": dict(self.params),
            "trajectory": [dict(pt) for pt in self.trajectory],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HardwareActionSpec:
        raw_params = data.get("params")
        params = dict(raw_params) if isinstance(raw_params, Mapping) else {}
        raw_traj = data.get("trajectory") or ()
        trajectory = tuple(dict(pt) for pt in raw_traj if isinstance(pt, Mapping))
        return cls(
            action=str(data["action"]),
            backend=str(data.get("backend", "win32_sendinput")),
            params=params,
            trajectory=trajectory,
        )


@dataclass(frozen=True)
class CrossAppStep:
    """Single step in a cross-app workflow targeting a Chrome profile or desktop HWND."""

    step_id: str
    kind: str
    seat_id: str
    target: SemanticTargetDescriptor
    action: HardwareActionSpec
    depends_on: tuple[str, ...] = ()
    profile_id: str | None = None
    hwnd: int | None = None
    display_id: str | None = None
    window_bounds: WindowBounds | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "kind": self.kind,
            "seat_id": self.seat_id,
            "target": self.target.to_dict(),
            "action": self.action.to_dict(),
            "depends_on": list(self.depends_on),
            "profile_id": self.profile_id,
            "hwnd": self.hwnd,
            "display_id": self.display_id,
            "window_bounds": self.window_bounds.to_dict() if self.window_bounds is not None else None,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrossAppStep:
        raw_bounds = data.get("window_bounds")
        bounds = WindowBounds.from_dict(raw_bounds) if isinstance(raw_bounds, Mapping) else None
        raw_deps = data.get("depends_on") or ()
        raw_meta = data.get("metadata")
        return cls(
            step_id=str(data["step_id"]),
            kind=str(data["kind"]),
            seat_id=str(data["seat_id"]),
            target=SemanticTargetDescriptor.from_dict(data["target"]),
            action=HardwareActionSpec.from_dict(data["action"]),
            depends_on=tuple(str(d) for d in raw_deps),
            profile_id=str(data["profile_id"]) if data.get("profile_id") is not None else None,
            hwnd=int(data["hwnd"]) if data.get("hwnd") is not None else None,
            display_id=str(data["display_id"]) if data.get("display_id") is not None else None,
            window_bounds=bounds,
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )


@dataclass(frozen=True)
class CrossAppWorkflow:
    """DAG of cross-app steps spanning browser profiles and desktop HWNDs."""

    workflow_id: str
    steps: tuple[CrossAppStep, ...]
    description: str = ""
    seat_profile: str = "mixed"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "description": self.description,
            "seat_profile": self.seat_profile,
            "steps": [step.to_dict() for step in self.steps],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CrossAppWorkflow:
        raw_steps = data.get("steps") or ()
        raw_meta = data.get("metadata")
        return cls(
            workflow_id=str(data["workflow_id"]),
            description=str(data.get("description", "")),
            seat_profile=str(data.get("seat_profile", "mixed")),
            steps=tuple(CrossAppStep.from_dict(s) for s in raw_steps),
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )


@dataclass(frozen=True)
class SeatSchedulePlan:
    """Headroom-governed execution wave plan for a cross-app workflow."""

    workflow_id: str
    seat_profile: str
    allowed_concurrent_seats: int
    binding_constraint: str
    telemetry: dict[str, Any]
    wave_count: int
    waves: tuple[tuple[str, ...], ...]
    canon_law_1_valid: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "seat_profile": self.seat_profile,
            "allowed_concurrent_seats": self.allowed_concurrent_seats,
            "binding_constraint": self.binding_constraint,
            "telemetry": dict(self.telemetry),
            "wave_count": self.wave_count,
            "waves": [list(w) for w in self.waves],
            "canon_law_1_valid": self.canon_law_1_valid,
        }


@dataclass(frozen=True)
class StepExecutionResult:
    """Execution outcome and hardware-input receipt data for a single step."""

    step_id: str
    seat_id: str
    kind: str
    ok: bool
    resolved_point: tuple[float, float]
    hardware_events: list[dict[str, Any]]
    pixel_delta: float
    pre_capture_sha256: str
    post_capture_sha256: str
    shortcut_bypass_detected: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "seat_id": self.seat_id,
            "kind": self.kind,
            "ok": self.ok,
            "resolved_point": [self.resolved_point[0], self.resolved_point[1]],
            "hardware_events": [dict(ev) for ev in self.hardware_events],
            "pixel_delta": self.pixel_delta,
            "pre_capture_sha256": self.pre_capture_sha256,
            "post_capture_sha256": self.post_capture_sha256,
            "shortcut_bypass_detected": self.shortcut_bypass_detected,
            "error": self.error,
        }


@dataclass(frozen=True)
class CrossAppRunResult:
    """Final result of a cross-app workflow execution."""

    workflow_id: str
    ok: bool
    exit_code: int
    verification_level: str
    plan: SeatSchedulePlan
    step_results: tuple[StepExecutionResult, ...]
    receipt_chain: list[dict[str, Any]]
    receipt_path: str | None = None
    chain_verified: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "verification_level": self.verification_level,
            "plan": self.plan.to_dict(),
            "step_results": [r.to_dict() for r in self.step_results],
            "receipt_chain": [dict(e) for e in self.receipt_chain],
            "receipt_path": self.receipt_path,
            "chain_verified": self.chain_verified,
            "error": self.error,
        }


def load_workflow_from_json(path: str | Path) -> CrossAppWorkflow:
    """Load and parse a ``CrossAppWorkflow`` from a JSON file."""
    file_path = Path(path)
    raw = json.loads(file_path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Workflow JSON in '{file_path}' must be an object")
    return CrossAppWorkflow.from_dict(raw)


def validate_workflow_dag(workflow: CrossAppWorkflow) -> tuple[tuple[str, ...], ...]:
    """Validate workflow step uniqueness, seat kinds, dependencies, and acyclicity.

    Returns topological execution waves computed via Kahn's algorithm.
    Raises ``ValueError`` on any invalid DAG condition.
    """
    if not workflow.steps:
        raise ValueError(f"Workflow '{workflow.workflow_id}' contains no steps")

    step_by_id: dict[str, CrossAppStep] = {}
    for step in workflow.steps:
        if not step.step_id or not step.step_id.strip():
            raise ValueError("Workflow step_id must be a non-empty string")
        if step.step_id in step_by_id:
            raise ValueError(f"Duplicate step_id detected: '{step.step_id}'")
        if step.kind not in VALID_SEAT_KINDS:
            valid = ", ".join(sorted(VALID_SEAT_KINDS))
            raise ValueError(
                f"Step '{step.step_id}' has invalid kind '{step.kind}'; expected one of: {valid}"
            )
        step_by_id[step.step_id] = step

    in_degree: dict[str, int] = {sid: 0 for sid in step_by_id}
    dependents: dict[str, list[str]] = {sid: [] for sid in step_by_id}

    for step in workflow.steps:
        seen_deps: set[str] = set()
        for dep_id in step.depends_on:
            if dep_id == step.step_id:
                raise ValueError(f"Step '{step.step_id}' cannot depend on itself")
            if dep_id not in step_by_id:
                raise ValueError(
                    f"Step '{step.step_id}' depends on missing step '{dep_id}'"
                )
            if dep_id in seen_deps:
                continue
            seen_deps.add(dep_id)
            in_degree[step.step_id] += 1
            dependents[dep_id].append(step.step_id)

    order_index = {step.step_id: idx for idx, step in enumerate(workflow.steps)}
    ready = deque(
        sorted((sid for sid, deg in in_degree.items() if deg == 0), key=lambda s: order_index[s])
    )
    waves: list[tuple[str, ...]] = []
    visited = 0

    while ready:
        wave = tuple(ready)
        ready.clear()
        waves.append(wave)
        next_ready: list[str] = []
        for sid in wave:
            visited += 1
            for child in dependents[sid]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    next_ready.append(child)
        for child in sorted(next_ready, key=lambda s: order_index[s]):
            ready.append(child)

    if visited != len(step_by_id):
        remaining = sorted(sid for sid, deg in in_degree.items() if deg > 0)
        raise ValueError(f"Cycle detected in workflow '{workflow.workflow_id}' involving steps: {remaining}")

    return tuple(waves)


def validate_step_purity(step: CrossAppStep) -> None:
    """Fail-closed Canon Law 1 purity validation for a single workflow step.

    Raises ``InputPurityViolation`` (exit code 3) if the step contains hardcoded
    pixel tables, banned/non-hardware backends or actions, banned hollowing
    shortcuts, or invalid trajectory kinematics.
    """
    # 1. Hardcoded pixel tables in metadata or action params.
    for container_name, container in (("metadata", step.metadata), ("action.params", step.action.params)):
        for key in _iter_mapping_keys(container):
            if key.lower() in _BANNED_PIXEL_TABLE_KEYS:
                raise _purity_fail(
                    "HARDCODED_PIXEL_TABLE",
                    f"step '{step.step_id}' {container_name} contains banned pixel table key '{key}'",
                )

    # 2. Backend validation.
    backend = step.action.backend.strip().lower()
    if not backend or backend in BANNED_BACKENDS or backend not in EXTENDED_VALID_HARDWARE_BACKENDS:
        raise _purity_fail(
            "INVALID_HARDWARE_BACKEND",
            f"step '{step.step_id}' backend '{backend or '<missing>'}' is not a genuine OS hardware backend",
        )

    # 3. Action validation.
    action = step.action.action.strip().lower()
    if action not in VALID_HARDWARE_ACTIONS:
        raise _purity_fail(
            "INVALID_HARDWARE_ACTION",
            f"step '{step.step_id}' action '{action or '<missing>'}' is not a genuine OS hardware action",
        )

    # 4. Banned shortcut patterns (input_purity_gate + extended).
    payload = step.to_dict()
    hits = _scan_banned_shortcuts(payload)
    if hits:
        code, msg = hits[0]
        raise _purity_fail(code, f"step '{step.step_id}': {msg}")

    for text in _iter_strings(payload):
        for code, pattern, label in _EXTENDED_SHORTCUT_PATTERNS:
            if pattern.search(text):
                raise _purity_fail(
                    code,
                    f"step '{step.step_id}': banned hollowing shortcut detected: '{label}'",
                )

    # 5. Trajectory kinematics validation.
    traj = step.action.trajectory
    if traj:
        parsed_pts: list[tuple[float, float, float | None]] = []
        for idx, pt in enumerate(traj):
            x = _parse_float(pt.get("x"))
            y = _parse_float(pt.get("y"))
            raw_t = pt.get("timestamp_ms")
            if raw_t is None:
                raw_t = pt.get("t_ms") if "t_ms" in pt else pt.get("ts_ms", pt.get("t"))
            t = _parse_float(raw_t)
            if x is None or y is None:
                raise _purity_fail(
                    "INVALID_TRAJECTORY_POINT",
                    f"step '{step.step_id}' trajectory[{idx}] must have numeric x and y",
                )
            parsed_pts.append((x, y, t))

        for idx in range(1, len(parsed_pts)):
            x0, y0, t0 = parsed_pts[idx - 1]
            x1, y1, t1 = parsed_pts[idx]
            dist = math.hypot(x1 - x0, y1 - y0)
            if dist > DEFAULT_MAX_STEP_PX:
                raise _purity_fail(
                    "DISCONTINUOUS_TRAJECTORY",
                    f"step '{step.step_id}' trajectory jump {dist:.1f}px exceeds {DEFAULT_MAX_STEP_PX:.1f}px",
                )
            if t0 is not None and t1 is not None:
                dt = t1 - t0
                if dt <= 0.0:
                    raise _purity_fail(
                        "NON_MONOTONIC_TRAJECTORY_TIME",
                        f"step '{step.step_id}' trajectory timestamp_ms is non-monotonic ({t0} -> {t1})",
                    )
                velocity = dist / dt
                if velocity > DEFAULT_MAX_VELOCITY_PX_PER_MS:
                    raise _purity_fail(
                        "IMPLAUSIBLE_TRAJECTORY_VELOCITY",
                        f"step '{step.step_id}' trajectory velocity {velocity:.2f}px/ms exceeds {DEFAULT_MAX_VELOCITY_PX_PER_MS:.2f}px/ms",
                    )


def resolve_target_point(
    target: SemanticTargetDescriptor,
    bounds: WindowBounds,
    *,
    uia_reader: Callable[[SemanticTargetDescriptor, WindowBounds], tuple[float, float] | None] | None = None,
) -> tuple[float, float]:
    """Resolve a semantic target descriptor to screen coordinates within ``bounds``."""
    min_x = float(bounds.x)
    max_x = float(bounds.x) + float(bounds.width) * float(bounds.dpi_scale)
    min_y = float(bounds.y)
    max_y = float(bounds.y) + float(bounds.height) * float(bounds.dpi_scale)

    def _clamp(px: float, py: float) -> tuple[float, float]:
        return (
            round(min(max_x, max(min_x, px)), 2),
            round(min(max_y, max(min_y, py)), 2),
        )

    if uia_reader is not None:
        uia_point = uia_reader(target, bounds)
        if uia_point is not None:
            return _clamp(float(uia_point[0]), float(uia_point[1]))

    if target.norm_w > 0.0 or target.norm_h > 0.0:
        cx = target.norm_x + target.norm_w * 0.5
        cy = target.norm_y + target.norm_h * 0.5
    else:
        cx = target.norm_x
        cy = target.norm_y

    px = min_x + cx * (float(bounds.width) * float(bounds.dpi_scale))
    py = min_y + cy * (float(bounds.height) * float(bounds.dpi_scale))
    return _clamp(px, py)


def _is_under_ops_captures(path: Path) -> bool:
    """Return True if ``path`` is ``.ops/captures`` or a subdirectory beneath it."""
    parts = [p.lower() for p in path.resolve(strict=False).parts]
    for idx in range(len(parts) - 1):
        if parts[idx] == ".ops" and parts[idx + 1] == "captures":
            return True
    return False


def validate_receipt_output_dir(captures_dir: str | Path) -> Path:
    """Enforce Hard Privacy Rail on receipt output directories.

    Allows:
    - ``.ops/captures`` (or subdirs under ``.ops/captures``) inside a git repo.
    - Any directory strictly outside git repos/worktrees.
    Raises ``PrivatePathViolationError`` if inside a git repo/worktree and NOT
    under ``.ops/captures``.
    """
    resolved = Path(captures_dir).resolve(strict=False)
    if is_inside_git_repo_or_worktree(resolved) and not _is_under_ops_captures(resolved):
        raise PrivatePathViolationError(
            f"Receipt output dir inside a git repo/worktree must be under '.ops/captures': {resolved}"
        )
    return resolved


def plan_cross_app_seats(
    workflow: CrossAppWorkflow,
    *,
    telemetry_probe: Callable[[], SeatHostTelemetry] | None = None,
    seat_profile: str | None = None,
) -> SeatSchedulePlan:
    """Validate workflow DAG & purity, then size concurrency from live host headroom."""
    waves = validate_workflow_dag(workflow)
    for step in workflow.steps:
        validate_step_purity(step)

    profile = seat_profile or workflow.seat_profile or "mixed"
    if profile not in SEAT_PROFILES:
        valid = ", ".join(sorted(SEAT_PROFILES))
        raise ValueError(f"Unknown seat_profile {profile!r}; expected one of: {valid}")

    scaler = SeatAutoScaler(telemetry_probe=telemetry_probe)
    decision = scaler.evaluate(
        seat_profile=profile,
        current_seats=1,
    )
    allowed_concurrent = max(1, int(decision.target_seats))

    return SeatSchedulePlan(
        workflow_id=workflow.workflow_id,
        seat_profile=profile,
        allowed_concurrent_seats=allowed_concurrent,
        binding_constraint=decision.binding_constraint,
        telemetry=decision.telemetry.to_dict(),
        wave_count=len(waves),
        waves=waves,
        canon_law_1_valid=True,
    )


def verify_cross_app_receipt_chain(
    entries: Sequence[Mapping[str, Any]],
    *,
    receipt_path: str | Path | None = None,
) -> bool:
    """Verify SHA-256 chain integrity and ``audit_capture_bundle(..., strict=True)``."""
    if not entries:
        return False

    expected_prev = GENESIS_PREV_HASH
    for entry in entries:
        declared_prev = entry.get("prev_hash")
        if not isinstance(declared_prev, str) or declared_prev.strip() != expected_prev:
            return False
        declared_hash: str | None = None
        for key in _CHAIN_HASH_KEYS:
            val = entry.get(key)
            if isinstance(val, str) and val.strip():
                declared_hash = val.strip()
                break
        if declared_hash is None:
            return False
        computed = compute_receipt_chain_hash(entry, declared_prev.strip())
        if declared_hash != computed:
            return False
        expected_prev = declared_hash

    if receipt_path is not None:
        return audit_capture_bundle(Path(receipt_path), strict=True).ok

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_jsonl = Path(tmpdir) / "receipts.jsonl"
        lines = [json.dumps(dict(e), sort_keys=True, separators=(",", ":")) for e in entries]
        tmp_jsonl.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return audit_capture_bundle(tmp_jsonl, strict=True).ok


def _default_synthesize_step_execution(
    step: CrossAppStep,
    resolved_point: tuple[float, float],
) -> StepExecutionResult:
    """Deterministic hardware-event synthesizer for unit runs when no live executor is provided."""
    target_x, target_y = resolved_point
    backend = step.action.backend.strip().lower()
    action = step.action.action.strip().lower()

    if step.action.trajectory:
        events: list[dict[str, Any]] = []
        for pt in step.action.trajectory:
            raw_t = pt.get("timestamp_ms")
            if raw_t is None:
                raw_t = pt.get("t_ms", 0.0)
            events.append(
                {
                    "action": "mouse_move",
                    "backend": backend,
                    "x": float(pt["x"]),
                    "y": float(pt["y"]),
                    "t_ms": float(raw_t),
                }
            )
        if action in POINTER_ACTIONS and action != "mouse_move":
            last_t = events[-1]["t_ms"] + 16.0 if events else 16.0
            events.append(
                {
                    "action": action,
                    "backend": backend,
                    "x": float(events[-1]["x"]),
                    "y": float(events[-1]["y"]),
                    "t_ms": last_t,
                }
            )
    else:
        start_x = target_x - 24.0
        start_y = target_y - 12.0
        mid_x = target_x - 12.0
        mid_y = target_y - 6.0
        events = [
            {"action": "mouse_move", "backend": backend, "x": start_x, "y": start_y, "t_ms": 0.0},
            {"action": "mouse_move", "backend": backend, "x": mid_x, "y": mid_y, "t_ms": 16.0},
            {"action": action, "backend": backend, "x": target_x, "y": target_y, "t_ms": 32.0},
        ]

    pre_hash = hashlib.sha256(f"{step.step_id}:pre:{target_x}:{target_y}".encode()).hexdigest()
    post_hash = hashlib.sha256(f"{step.step_id}:post:{target_x}:{target_y}:{action}".encode()).hexdigest()

    return StepExecutionResult(
        step_id=step.step_id,
        seat_id=step.seat_id,
        kind=step.kind,
        ok=True,
        resolved_point=resolved_point,
        hardware_events=events,
        pixel_delta=0.05,
        pre_capture_sha256=pre_hash,
        post_capture_sha256=post_hash,
        shortcut_bypass_detected=False,
        error=None,
    )


def _step_result_to_receipt_entry(workflow_id: str, result: StepExecutionResult) -> dict[str, Any]:
    return {
        "workflow_id": workflow_id,
        "step_id": result.step_id,
        "seat_id": result.seat_id,
        "kind": result.kind,
        "ok": result.ok,
        "resolved_point": [result.resolved_point[0], result.resolved_point[1]],
        "hardware_input_events": [dict(ev) for ev in result.hardware_events],
        "pixel_delta": result.pixel_delta,
        "pre_capture_sha256": result.pre_capture_sha256,
        "post_capture_sha256": result.post_capture_sha256,
        "shortcut_bypass_detected": result.shortcut_bypass_detected,
    }


def run_cross_app_workflow(
    workflow: CrossAppWorkflow,
    *,
    captures_dir: str | Path | None = None,
    telemetry_probe: Callable[[], SeatHostTelemetry] | None = None,
    seat_profile: str | None = None,
    executor: Callable[[CrossAppStep, tuple[float, float]], StepExecutionResult] | None = None,
    uia_reader: Callable[[SemanticTargetDescriptor, WindowBounds], tuple[float, float] | None] | None = None,
    live_os_evidence: bool = False,
    dry_run: bool = False,
) -> CrossAppRunResult:
    """Execute a multi-step cross-app workflow across isolated seats in topological waves."""
    plan = plan_cross_app_seats(
        workflow,
        telemetry_probe=telemetry_probe,
        seat_profile=seat_profile,
    )

    if dry_run:
        return CrossAppRunResult(
            workflow_id=workflow.workflow_id,
            ok=True,
            exit_code=0,
            verification_level="unit_verified",
            plan=plan,
            step_results=(),
            receipt_chain=[],
            receipt_path=None,
            chain_verified=False,
            error=None,
        )

    validated_captures_dir: Path | None = None
    if captures_dir is not None:
        validated_captures_dir = validate_receipt_output_dir(captures_dir)

    step_by_id = {step.step_id: step for step in workflow.steps}
    default_bounds = WindowBounds(x=0, y=0, width=1920, height=1080, dpi_scale=1.0)
    results_by_id: dict[str, StepExecutionResult] = {}
    ordered_results: list[StepExecutionResult] = []
    first_error: str | None = None

    def _run_one(step: CrossAppStep) -> StepExecutionResult:
        bounds = step.window_bounds if step.window_bounds is not None else default_bounds
        point = resolve_target_point(step.target, bounds, uia_reader=uia_reader)
        if executor is not None:
            return executor(step, point)
        return _default_synthesize_step_execution(step, point)

    max_workers = max(1, plan.allowed_concurrent_seats)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for wave in plan.waves:
            futures = {pool.submit(_run_one, step_by_id[sid]): sid for sid in wave}
            wave_results: dict[str, StepExecutionResult] = {}
            for fut in as_completed(futures):
                sid = futures[fut]
                try:
                    res = fut.result()
                except Exception as exc:  # noqa: BLE001 - isolate arbitrary user executor failures per step
                    step = step_by_id[sid]
                    res = StepExecutionResult(
                        step_id=sid,
                        seat_id=step.seat_id,
                        kind=step.kind,
                        ok=False,
                        resolved_point=(0.0, 0.0),
                        hardware_events=[],
                        pixel_delta=0.0,
                        pre_capture_sha256="",
                        post_capture_sha256="",
                        shortcut_bypass_detected=False,
                        error=str(exc),
                    )
                wave_results[sid] = res
            for sid in wave:
                res = wave_results[sid]
                results_by_id[sid] = res
                ordered_results.append(res)
                if not res.ok and first_error is None:
                    first_error = res.error or f"step '{sid}' failed"

    raw_entries = [_step_result_to_receipt_entry(workflow.workflow_id, r) for r in ordered_results]
    sealed_chain = seal_receipt_chain(raw_entries)

    receipt_path_str: str | None = None
    if validated_captures_dir is not None:
        validated_captures_dir.mkdir(parents=True, exist_ok=True)
        receipt_file = validated_captures_dir / f"{workflow.workflow_id}_receipts.jsonl"
        lines = [json.dumps(entry, sort_keys=True, separators=(",", ":")) for entry in sealed_chain]
        receipt_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        receipt_path_str = str(receipt_file)
        chain_verified = audit_capture_bundle(receipt_file, strict=True).ok
    else:
        chain_verified = verify_cross_app_receipt_chain(sealed_chain)

    all_ok = all(r.ok for r in ordered_results) and chain_verified
    is_live = bool(live_os_evidence and executor is not None and not dry_run and all_ok)
    verification_level = "live_verified" if is_live else "unit_verified"

    return CrossAppRunResult(
        workflow_id=workflow.workflow_id,
        ok=all_ok,
        exit_code=0 if all_ok else INPUT_PURITY_EXIT_CODE,
        verification_level=verification_level,
        plan=plan,
        step_results=tuple(ordered_results),
        receipt_chain=sealed_chain,
        receipt_path=receipt_path_str,
        chain_verified=chain_verified,
        error=first_error,
    )
