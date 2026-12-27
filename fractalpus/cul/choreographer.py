"""Multi-App Choreographer for isolated desktop and browser swarm workflows.

Composes:
- :mod:`fractalpus.cul.swarm_choreographer` (DAG validation via ``ChoreographyGraph``)
- :mod:`fractalpus.cul.pool_scheduler` (live headroom probing & pool scheduling)
- :mod:`fractalpus.cul.tier_policy` (Tier-A/Tier-B policy & fail-closed kill switch)
- :mod:`fractalpus.cul.real_browser_bridge` (default swarm browser profile dir)
- :mod:`fractalpus.smartscripts.trajectory_cerebellum` (``ActionTrajectory`` / compiler)

No static concurrency caps, no WinSta0 clipboard touch, no hardcoded pricing,
and strict hard privacy rails for capture/artifact paths.
"""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence
import uuid

if TYPE_CHECKING:
    from fractalpus.cul.grounding_cascade import TieredGroundingCascade

from fractalpus.cul.errors import (
    AuthGateError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.cul.hdesk_barrier import (
    BarrierCoordinator,
    BarrierPhase,
    BarrierPoisonedError,
    BarrierTimeoutError,
    DeterministicTeardownRegistry,
    FocusViolationError,
    ForegroundFocusGuard,
)
from fractalpus.cul.jev_vision_pyramid import (
    compute_dhash_64,
    dhash_hamming_distance,
)
from fractalpus.cul.pool_scheduler import (
    PoolScheduler,
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    SURFACE_DESKTOP_WATCHABLE_VD,
    VALID_SURFACE_KINDS,
    probe_live_host_headroom,
)
from fractalpus.cul.real_browser_bridge import default_swarm_profile_dir
from fractalpus.cul.swarm_choreographer import (
    ChoreographyGraph,
    ChoreographyNode,
    ReversibilityClass,
    RollbackReceipt,
    SurfaceSpec,
    SwarmChoreographer,
    VisualAssertionError,
    VisualAssertionReceipt,
    VisualAssertionSpec,
)
from fractalpus.cul.tier_policy import (
    ActionTier,
    PolicyDecision,
    TierPolicy,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    BrowserAnchor,
    CliAnchor,
    DesktopAnchor,
    ProceduralCerebellumCompiler,
    TrajectoryStep,
    VALID_BROWSER_ACTIONS,
    VALID_CLI_ACTIONS,
    VALID_DESKTOP_ACTIONS,
)

__all__ = [
    "HUMAN_HANDOFF_REQUIRED",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "ALLOWED_CAPTURE_JPEG_QUALITIES",
    "DEFAULT_CAPTURE_JPEG_QUALITY",
    "is_symlink_or_junction",
    "validate_native_executable_path",
    "validate_private_dir",
    "validate_capture_spec",
    "compute_dynamic_concurrency",
    "write_private_artifact",
    "read_private_artifact",
    "write_ghost_trace_v2",
    "ChoreographyLaneSpec",
    "ChoreographyPlan",
    "LaneExecutionResult",
    "GhostTraceStep",
    "GhostTraceV2",
    "ChoreographyPlanReport",
    "MultiAppChoreographer",
    "evaluate_visual_assertion_spec",
    "SwarmChoreographer",
]

HUMAN_HANDOFF_REQUIRED = "HUMAN_HANDOFF_REQUIRED"
PROVENANCE_LIVE = "live_execution"
PROVENANCE_SYNTHETIC = "synthetic_test"
ALLOWED_CAPTURE_JPEG_QUALITIES: tuple[int, ...] = (75, 80)
DEFAULT_CAPTURE_JPEG_QUALITY: int = 80

_TRACKED_PUBLIC_DIRS: frozenset[str] = frozenset(
    {"assets", "docs", ".github", "src", "tests", "fractalpus"}
)
_MSIX_MARKERS: tuple[str, ...] = ("windowsapps", "microsoft.windowsstore", "appx")
_ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DEFAULT_RAM_PER_LANE_BYTES: int = 256 * 1024 * 1024


def is_symlink_or_junction(path: Path) -> bool:
    """Return True if *path* is a symlink or Windows junction/reparse point."""
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(file_attrs & reparse_flag)


def _check_reparse_chain(path: Path) -> None:
    """Raise ``PermissionDeniedError`` if *path* or any existing parent is a reparse point."""
    candidate = path
    seen: set[str] = set()
    while True:
        key = str(candidate)
        if key in seen:
            break
        seen.add(key)
        if candidate.exists() or candidate.is_symlink():
            if is_symlink_or_junction(candidate):
                raise PermissionDeniedError(
                    f"Refusing symlink/junction/reparse path: {candidate}"
                )
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent


def validate_native_executable_path(path: str | Path) -> Path:
    """Validate a native executable path fail-closed.

    Rejects empty paths, MSIX/WindowsApps paths, and symlinks/junctions/reparse
    points on the target or any existing parent directory.
    """
    raw = str(path).strip() if path is not None else ""
    if not raw:
        raise ValueError("Native executable path must be non-empty")

    lowered = raw.replace("/", "\\").lower()
    if any(marker in lowered for marker in _MSIX_MARKERS):
        raise PermissionDeniedError(
            f"Refusing MSIX/WindowsApps executable path: {raw!r}"
        )

    candidate = Path(raw)
    _check_reparse_chain(candidate)
    resolved = candidate.resolve(strict=False)
    resolved_lower = str(resolved).replace("/", "\\").lower()
    if any(marker in resolved_lower for marker in _MSIX_MARKERS):
        raise PermissionDeniedError(
            f"Refusing resolved MSIX/WindowsApps executable path: {resolved}"
        )
    return resolved


def validate_private_dir(
    path: str | Path,
    *,
    repo_root: str | Path | None = None,
    label: str = "artifact_dir",
) -> Path:
    """Enforce the hard privacy rail for any private capture/artifact directory.

    Refuses empty paths, symlinks/junctions/reparse points, and tracked public
    directories inside *repo_root* (`.ops/` and paths outside *repo_root* are allowed).
    """
    raw = str(path).strip() if path is not None else ""
    if not raw:
        raise ValueError(f"{label} must be non-empty")

    candidate = Path(raw)
    _check_reparse_chain(candidate)
    resolved = candidate.resolve(strict=False)

    if repo_root is not None:
        root_resolved = Path(repo_root).resolve(strict=False)
        try:
            rel = resolved.relative_to(root_resolved)
        except ValueError:
            rel = None
        if rel is not None and rel.parts:
            first = rel.parts[0].lower()
            if first != ".ops" and first in _TRACKED_PUBLIC_DIRS:
                raise PermissionDeniedError(
                    f"Hard privacy rail: refusing {label} inside tracked "
                    f"public directory '{rel.parts[0]}' ({resolved})"
                )
    return resolved


def validate_capture_spec(
    capture_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
    fmt: str = "jpeg",
    quality: int = DEFAULT_CAPTURE_JPEG_QUALITY,
) -> Path:
    """Enforce the hard privacy rail and JPEG format policy for captures."""
    if not isinstance(fmt, str) or fmt.strip().lower() not in ("jpeg", "jpg"):
        raise ValueError(f"Capture format must be JPEG, got {fmt!r}")
    if isinstance(quality, bool) or quality not in ALLOWED_CAPTURE_JPEG_QUALITIES:
        raise ValueError(
            f"Capture JPEG quality must be one of {ALLOWED_CAPTURE_JPEG_QUALITIES}, "
            f"got {quality!r}"
        )

    return validate_private_dir(
        capture_dir,
        repo_root=repo_root,
        label="capture_dir",
    )


def _emit_cul_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cul.choreographer"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"cul:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def compute_dynamic_concurrency(
    headroom: Mapping[str, Any] | None = None,
    *,
    surface_kind: str | None = None,
    requested: int | None = None,
    ram_per_lane_bytes: int | None = None,
) -> dict[str, Any]:
    """Derive lane concurrency purely from live host CPU and RAM headroom.

    Imposes zero static desktop, tab, or concurrency hard limits.
    """
    live = dict(probe_live_host_headroom() if headroom is None else headroom)
    cpu_raw = live.get("cpu_count")
    cpu_count = int(cpu_raw) if isinstance(cpu_raw, (int, float)) and cpu_raw > 0 else 1

    ram_avail_raw = live.get("ram_available_bytes")
    ram_avail = (
        int(ram_avail_raw)
        if isinstance(ram_avail_raw, (int, float)) and ram_avail_raw > 0
        else None
    )

    per_lane = (
        int(ram_per_lane_bytes)
        if isinstance(ram_per_lane_bytes, int) and ram_per_lane_bytes > 0
        else _DEFAULT_RAM_PER_LANE_BYTES
    )

    if ram_avail is not None:
        ram_lanes = max(1, ram_avail // per_lane)
        recommended = max(1, min(cpu_count, ram_lanes))
        mode = "headroom_cpu_ram"
        rationale = (
            f"Derived from cpu_count={cpu_count} and "
            f"ram_available_bytes={ram_avail} at {per_lane} bytes/lane"
        )
    else:
        recommended = max(1, cpu_count)
        mode = "headroom_cpu_only"
        rationale = (
            f"Derived from cpu_count={cpu_count} "
            "(ram_available_bytes unavailable on host)"
        )

    if requested is not None and requested > 0:
        recommended = max(1, min(recommended, int(requested)))
        rationale = f"{rationale}; bounded by requested={int(requested)}"

    if surface_kind:
        rationale = f"{rationale} [surface={surface_kind}]"

    return {
        "recommended_lanes": recommended,
        "mode": mode,
        "headroom": live,
        "rationale": rationale,
    }


def _validate_artifact_name(artifact_name: str) -> str:
    if not isinstance(artifact_name, str) or not artifact_name.strip():
        raise ValueError("artifact_name must be a non-empty string")
    name = artifact_name.strip()
    if "/" in name or "\\" in name or ".." in name or not _ARTIFACT_NAME_RE.match(name):
        raise ValueError(f"Invalid artifact_name: {artifact_name!r}")
    return name


def write_private_artifact(
    artifact_dir: str | Path,
    artifact_name: str,
    payload: Any,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically write a JSON artifact inside *artifact_dir* safely."""
    name = _validate_artifact_name(artifact_name)
    base = validate_private_dir(artifact_dir, repo_root=repo_root, label="artifact_dir")
    base.mkdir(parents=True, exist_ok=True)
    _check_reparse_chain(base)
    base_resolved = base.resolve(strict=True)

    target = base_resolved / name
    if target.exists() or target.is_symlink():
        if is_symlink_or_junction(target):
            raise PermissionDeniedError(
                f"Refusing to overwrite symlink/junction artifact: {target}"
            )

    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode(
        "utf-8"
    )
    digest = hashlib.sha256(encoded).hexdigest()

    fd, tmp_name = tempfile.mkstemp(prefix=f".{name}.", suffix=".tmp", dir=base_resolved)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return {
        "name": name,
        "path": str(target),
        "sha256": digest,
        "size_bytes": len(encoded),
    }


def read_private_artifact(
    artifact_dir: str | Path,
    artifact_name: str,
    *,
    expected_sha256: str | None = None,
) -> Any:
    """Read and optionally SHA-256 verify a JSON artifact inside *artifact_dir*."""
    name = _validate_artifact_name(artifact_name)
    base = Path(artifact_dir)
    _check_reparse_chain(base)
    base_resolved = base.resolve(strict=True)

    target = base_resolved / name
    if is_symlink_or_junction(target):
        raise PermissionDeniedError(
            f"Refusing to read symlink/junction artifact: {target}"
        )
    target_resolved = target.resolve(strict=True)
    try:
        target_resolved.relative_to(base_resolved)
    except ValueError as exc:
        raise PermissionDeniedError(
            f"Artifact path escapes artifact_dir: {target_resolved}"
        ) from exc

    raw = target_resolved.read_bytes()
    actual_sha = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and actual_sha != expected_sha256:
        raise ValueError(
            f"Artifact SHA-256 mismatch for {name!r}: "
            f"expected {expected_sha256}, got {actual_sha}"
        )
    return json.loads(raw.decode("utf-8"))


def write_ghost_trace_v2(
    trace: GhostTraceV2,
    output_path: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Atomically write a :class:`GhostTraceV2` JSON file to a validated private path."""
    target = Path(output_path)
    meta = write_private_artifact(
        target.parent,
        target.name,
        trace.to_dict(),
        repo_root=repo_root,
    )
    meta["provenance"] = trace.provenance
    meta["step_count"] = len(trace.steps)
    return meta


def _surface_label_for_policy(surface_kind: str) -> str:
    if surface_kind == SURFACE_BROWSER_TAB_GROUP:
        return "browser"
    return surface_kind


def _modality_for_surface(surface_kind: str) -> str:
    if surface_kind == SURFACE_BROWSER_TAB_GROUP:
        return "browser"
    return "desktop"


def _modality_for_lane(lane: ChoreographyLaneSpec) -> str:
    explicit = lane.metadata.get("modality")
    if isinstance(explicit, str) and explicit in ("desktop", "browser", "cli"):
        return explicit
    if lane.app_origin.lower().startswith("cli://"):
        return "cli"
    return _modality_for_surface(lane.surface_kind)


def _normalize_trajectory_action(modality: str, action: str) -> str:
    act = (action or "").strip().lower()
    if modality == "desktop":
        return act if act in VALID_DESKTOP_ACTIONS else "invoke"
    if modality == "browser":
        return act if act in VALID_BROWSER_ACTIONS else "assert_dom"
    if modality == "cli":
        return act if act in VALID_CLI_ACTIONS else "exec"
    return act or "invoke"


def evaluate_visual_assertion_spec(
    spec: VisualAssertionSpec,
    *,
    node_id: str,
    lane_id: str,
    phase: str,
    frame_bytes: bytes | None = None,
    capture_arg: Any = None,
) -> VisualAssertionReceipt:
    """Evaluate a :class:`VisualAssertionSpec` ($0 local dHash + forbidden signature check).

    Raises :class:`VisualAssertionError` when the assertion fails.
    """
    t0 = time.perf_counter()
    raw_frame = frame_bytes
    if raw_frame is None and spec.capture_frame is not None:
        raw_frame = spec.capture_frame(capture_arg)

    if raw_frame is None:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        if spec.require_frame:
            receipt = VisualAssertionReceipt(
                node_id=node_id,
                lane_id=lane_id,
                phase=phase,
                passed=False,
                check_mode="skipped_no_frame",
                failure_reason="required_frame_missing",
                duration_ms=duration_ms,
                abort_latency_ms=duration_ms,
                label=spec.label,
            )
            raise VisualAssertionError(
                f"Visual {phase}-assertion failed for {node_id!r}: required frame missing",
                details={"receipt": receipt},
            )
        return VisualAssertionReceipt(
            node_id=node_id,
            lane_id=lane_id,
            phase=phase,
            passed=True,
            check_mode="skipped_no_frame",
            duration_ms=duration_ms,
            label=spec.label,
        )

    frame_sha256 = hashlib.sha256(raw_frame).hexdigest()
    observed_dhash = compute_dhash_64(raw_frame)

    for forbidden in spec.forbidden_dhashes:
        dist = dhash_hamming_distance(observed_dhash, forbidden)
        if dist <= spec.forbidden_max_distance:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            receipt = VisualAssertionReceipt(
                node_id=node_id,
                lane_id=lane_id,
                phase=phase,
                passed=False,
                check_mode="forbidden_signature",
                failure_reason=(
                    f"observed dHash {observed_dhash} matched forbidden {forbidden} "
                    f"(distance={dist} <= {spec.forbidden_max_distance})"
                ),
                frame_sha256=frame_sha256,
                observed_dhash=observed_dhash,
                dhash_distance=dist,
                matched_forbidden_dhash=forbidden,
                duration_ms=duration_ms,
                abort_latency_ms=duration_ms,
                label=spec.label,
            )
            raise VisualAssertionError(
                f"Visual {phase}-assertion failed for {node_id!r}: {receipt.failure_reason}",
                details={"receipt": receipt},
            )

    dhash_dist: int | None = None
    if spec.expected_dhash is not None:
        dhash_dist = dhash_hamming_distance(observed_dhash, spec.expected_dhash)
        if spec.max_dhash_distance is not None and dhash_dist > spec.max_dhash_distance:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            receipt = VisualAssertionReceipt(
                node_id=node_id,
                lane_id=lane_id,
                phase=phase,
                passed=False,
                check_mode="local_dhash",
                failure_reason=(
                    f"dHash distance {dhash_dist} > max_dhash_distance {spec.max_dhash_distance}"
                ),
                frame_sha256=frame_sha256,
                observed_dhash=observed_dhash,
                expected_dhash=spec.expected_dhash,
                dhash_distance=dhash_dist,
                duration_ms=duration_ms,
                abort_latency_ms=duration_ms,
                label=spec.label,
            )
            raise VisualAssertionError(
                f"Visual {phase}-assertion failed for {node_id!r}: {receipt.failure_reason}",
                details={"receipt": receipt},
            )
        if spec.min_dhash_distance is not None and dhash_dist < spec.min_dhash_distance:
            duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            receipt = VisualAssertionReceipt(
                node_id=node_id,
                lane_id=lane_id,
                phase=phase,
                passed=False,
                check_mode="local_dhash",
                failure_reason=(
                    f"dHash distance {dhash_dist} < min_dhash_distance {spec.min_dhash_distance}"
                ),
                frame_sha256=frame_sha256,
                observed_dhash=observed_dhash,
                expected_dhash=spec.expected_dhash,
                dhash_distance=dhash_dist,
                duration_ms=duration_ms,
                abort_latency_ms=duration_ms,
                label=spec.label,
            )
            raise VisualAssertionError(
                f"Visual {phase}-assertion failed for {node_id!r}: {receipt.failure_reason}",
                details={"receipt": receipt},
            )

    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return VisualAssertionReceipt(
        node_id=node_id,
        lane_id=lane_id,
        phase=phase,
        passed=True,
        check_mode="local_dhash",
        frame_sha256=frame_sha256,
        observed_dhash=observed_dhash,
        expected_dhash=spec.expected_dhash,
        dhash_distance=dhash_dist,
        duration_ms=duration_ms,
        label=spec.label,
    )


@dataclass(frozen=True)
class ChoreographyLaneSpec:
    """Declarative specification for a single isolated lane in a plan."""

    lane_id: str
    surface_kind: str
    app_origin: str
    action: str = "execute"
    target: str = ""
    depends_on: tuple[str, ...] = ()
    executable_path: str | None = None
    browser_profile_dir: str | None = None
    produces_artifact: str | None = None
    consumes_artifacts: tuple[str, ...] = ()
    barrier_phase: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    pre_visual_assertion: VisualAssertionSpec | None = None
    post_visual_assertion: VisualAssertionSpec | None = None
    rollback: Callable[[dict[str, Any], BaseException | None], Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.lane_id, str) or not self.lane_id.strip():
            raise ValueError("lane_id must be a non-empty string")
        if self.surface_kind not in VALID_SURFACE_KINDS:
            raise ValueError(
                f"surface_kind must be one of {VALID_SURFACE_KINDS}, "
                f"got {self.surface_kind!r}"
            )
        if not isinstance(self.app_origin, str) or not self.app_origin.strip():
            raise ValueError("app_origin must be a non-empty string")

    def to_surface_spec(self) -> SurfaceSpec:
        """Convert to a :class:`SurfaceSpec` with clipboard access always disabled."""
        return SurfaceSpec(
            surface_kind=self.surface_kind,
            surface_id=f"lane:{self.lane_id}",
            app_origin=self.app_origin,
            needs_clipboard=False,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "surface_kind": self.surface_kind,
            "app_origin": self.app_origin,
            "action": self.action,
            "target": self.target,
            "depends_on": list(self.depends_on),
            "executable_path": self.executable_path,
            "browser_profile_dir": self.browser_profile_dir,
            "produces_artifact": self.produces_artifact,
            "consumes_artifacts": list(self.consumes_artifacts),
            "barrier_phase": self.barrier_phase,
            "context": dict(self.context),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChoreographyLaneSpec:
        return cls(
            lane_id=str(data["lane_id"]),
            surface_kind=str(data["surface_kind"]),
            app_origin=str(data["app_origin"]),
            action=str(data.get("action", "execute")),
            target=str(data.get("target", "")),
            depends_on=tuple(str(d) for d in data.get("depends_on", ())),
            executable_path=(
                str(data["executable_path"])
                if data.get("executable_path") is not None
                else None
            ),
            browser_profile_dir=(
                str(data["browser_profile_dir"])
                if data.get("browser_profile_dir") is not None
                else None
            ),
            produces_artifact=(
                str(data["produces_artifact"])
                if data.get("produces_artifact") is not None
                else None
            ),
            consumes_artifacts=tuple(
                str(a) for a in data.get("consumes_artifacts", ())
            ),
            barrier_phase=(
                str(data["barrier_phase"])
                if data.get("barrier_phase") is not None
                else None
            ),
            context=dict(data.get("context") or {}),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class ChoreographyPlan:
    """Validated multi-app choreography plan over isolated lanes."""

    plan_id: str
    lanes: tuple[ChoreographyLaneSpec, ...]
    description: str = ""
    barriers: tuple[BarrierPhase, ...] = ()
    capture_dir: str | None = None
    capture_format: str = "jpeg"
    capture_quality: int = DEFAULT_CAPTURE_JPEG_QUALITY
    provenance: str = PROVENANCE_SYNTHETIC
    metadata: dict[str, Any] = field(default_factory=dict)

    def build_graph(self) -> ChoreographyGraph:
        """Build a :class:`ChoreographyGraph` for DAG validation."""
        graph = ChoreographyGraph()
        noop = lambda _ctx: None  # noqa: E731
        for lane in self.lanes:
            graph.add_node(
                ChoreographyNode(
                    node_id=lane.lane_id,
                    lane_id=lane.lane_id,
                    surface=lane.to_surface_spec(),
                    action=noop,
                    depends_on=lane.depends_on,
                    reversibility=ReversibilityClass.REVERSIBLE_LOCAL_UI,
                )
            )
        return graph

    def validate(self, repo_root: str | Path | None = None) -> list[str]:
        """Validate DAG acyclicity, executable paths, and capture privacy rail."""
        graph = self.build_graph()
        order = graph.validate()

        for lane in self.lanes:
            if lane.executable_path is not None:
                validate_native_executable_path(lane.executable_path)
            if lane.produces_artifact is not None:
                _validate_artifact_name(lane.produces_artifact)
            for art in lane.consumes_artifacts:
                _validate_artifact_name(art)

        if self.capture_dir is not None:
            validate_capture_spec(
                self.capture_dir,
                repo_root=repo_root,
                fmt=self.capture_format,
                quality=self.capture_quality,
            )

        lane_ids = {lane.lane_id for lane in self.lanes}
        barrier_ids: set[str] = set()
        for barrier in self.barriers:
            if barrier.phase_id in barrier_ids:
                raise ValueError(f"Duplicate barrier phase_id: {barrier.phase_id!r}")
            barrier_ids.add(barrier.phase_id)
            unknown = [lid for lid in barrier.expected_lanes if lid not in lane_ids]
            if unknown:
                raise ValueError(
                    f"Barrier {barrier.phase_id!r} references unknown lanes: {unknown}"
                )
        for lane in self.lanes:
            if lane.barrier_phase is not None and lane.barrier_phase not in barrier_ids:
                raise ValueError(
                    f"Lane {lane.lane_id!r} references unknown barrier_phase "
                    f"{lane.barrier_phase!r}"
                )
        return order

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "description": self.description,
            "lanes": [lane.to_dict() for lane in self.lanes],
            "barriers": [b.to_dict() for b in self.barriers],
            "capture_dir": self.capture_dir,
            "capture_format": self.capture_format,
            "capture_quality": self.capture_quality,
            "provenance": self.provenance,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChoreographyPlan:
        return cls(
            plan_id=str(data["plan_id"]),
            description=str(data.get("description", "")),
            lanes=tuple(
                ChoreographyLaneSpec.from_dict(item)
                for item in data.get("lanes", ())
            ),
            barriers=tuple(
                BarrierPhase.from_dict(item)
                for item in data.get("barriers", ())
            ),
            capture_dir=(
                str(data["capture_dir"])
                if data.get("capture_dir") is not None
                else None
            ),
            capture_format=str(data.get("capture_format", "jpeg")),
            capture_quality=int(
                data.get("capture_quality", DEFAULT_CAPTURE_JPEG_QUALITY)
            ),
            provenance=str(data.get("provenance", PROVENANCE_SYNTHETIC)),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class LaneExecutionResult:
    """Execution outcome for a single choreography lane."""

    lane_id: str
    surface_kind: str
    status: str
    started_at: float
    ended_at: float
    duration_ms: float
    artifact: dict[str, Any] | None = None
    output: Any = None
    policy_decision: dict[str, Any] | None = None
    handoff_reason: str | None = None
    error: str | None = None
    browser_profile_dir: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "surface_kind": self.surface_kind,
            "status": self.status,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_ms": self.duration_ms,
            "artifact": dict(self.artifact) if self.artifact is not None else None,
            "output": self.output,
            "policy_decision": (
                dict(self.policy_decision)
                if self.policy_decision is not None
                else None
            ),
            "handoff_reason": self.handoff_reason,
            "error": self.error,
            "browser_profile_dir": self.browser_profile_dir,
        }


@dataclass(frozen=True)
class GhostTraceStep:
    """Single step recorded inside a :class:`GhostTraceV2`."""

    step_id: str
    lane_id: str
    modality: str
    action: str
    target: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    timestamp: float = 0.0
    status: str = "SUCCEEDED"
    provenance: str = PROVENANCE_SYNTHETIC
    grounding_receipt: dict[str, Any] | None = None

    def to_trajectory_step(self, step_index: int = 0) -> TrajectoryStep:
        """Convert this step into a Procedural Cerebellum :class:`TrajectoryStep`."""
        modality = self.modality if self.modality in ("desktop", "browser", "cli") else "desktop"
        action = _normalize_trajectory_action(modality, self.action)
        desktop_anchor = (
            DesktopAnchor(window_title_pattern=self.target, process_name=self.lane_id)
            if modality == "desktop"
            else None
        )
        browser_anchor = (
            BrowserAnchor(url_pattern=self.target, css_selector=str(self.params.get("selector", "")))
            if modality == "browser"
            else None
        )
        cli_anchor = (
            CliAnchor(argv=[self.target] if self.target else [action])
            if modality == "cli"
            else None
        )
        step_metadata: dict[str, Any] = {
            "step_id": self.step_id,
            "lane_id": self.lane_id,
            "provenance": self.provenance,
            "timestamp": self.timestamp,
        }
        if self.grounding_receipt is not None:
            step_metadata["grounding_receipt"] = dict(self.grounding_receipt)
        return TrajectoryStep(
            step_index=step_index,
            modality=modality,
            action=action,
            params=dict(self.params),
            desktop_anchor=desktop_anchor,
            browser_anchor=browser_anchor,
            cli_anchor=cli_anchor,
            succeeded=(self.status == "SUCCEEDED"),
            metadata=step_metadata,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "lane_id": self.lane_id,
            "modality": self.modality,
            "action": self.action,
            "target": self.target,
            "params": dict(self.params),
            "timestamp": self.timestamp,
            "status": self.status,
            "provenance": self.provenance,
            "grounding_receipt": (
                dict(self.grounding_receipt)
                if self.grounding_receipt is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GhostTraceStep:
        raw_receipt = data.get("grounding_receipt")
        grounding_receipt = (
            dict(raw_receipt) if isinstance(raw_receipt, Mapping) else None
        )
        return cls(
            step_id=str(data["step_id"]),
            lane_id=str(data["lane_id"]),
            modality=str(data["modality"]),
            action=str(data["action"]),
            target=str(data.get("target", "")),
            params=dict(data.get("params") or {}),
            timestamp=float(data.get("timestamp", 0.0)),
            status=str(data.get("status", "SUCCEEDED")),
            provenance=str(data.get("provenance", PROVENANCE_SYNTHETIC)),
            grounding_receipt=grounding_receipt,
        )


@dataclass
class GhostTraceV2:
    """Multi-app execution trace convertible into :class:`ActionTrajectory`."""

    trace_id: str
    plan_id: str
    provenance: str = PROVENANCE_SYNTHETIC
    steps: list[GhostTraceStep] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def record_step(
        self,
        *,
        lane_id: str,
        modality: str,
        action: str,
        target: str = "",
        params: Mapping[str, Any] | None = None,
        status: str = "SUCCEEDED",
        step_id: str | None = None,
        timestamp: float | None = None,
        grounding_receipt: Mapping[str, Any] | None = None,
    ) -> GhostTraceStep:
        step = GhostTraceStep(
            step_id=step_id or f"step-{len(self.steps) + 1}",
            lane_id=lane_id,
            modality=modality,
            action=action,
            target=target,
            params=dict(params or {}),
            timestamp=time.time() if timestamp is None else float(timestamp),
            status=status,
            provenance=self.provenance,
            grounding_receipt=(
                dict(grounding_receipt) if grounding_receipt is not None else None
            ),
        )
        self.steps.append(step)
        return step

    def to_action_trajectory(
        self,
        task_label: str | None = None,
    ) -> ActionTrajectory:
        """Convert to a Procedural Cerebellum :class:`ActionTrajectory`."""
        traj_steps = [
            step.to_trajectory_step(step_index=idx)
            for idx, step in enumerate(self.steps)
        ]
        return ActionTrajectory(
            trajectory_id=self.trace_id,
            workflow_name=task_label or self.plan_id,
            steps=traj_steps,
            verified=(
                all(s.status == "SUCCEEDED" for s in self.steps)
                and bool(self.steps)
            ),
            provenance=self.provenance,
            source_tier="choreographer_v2",
            metadata=dict(self.metadata),
        )

    def export_for_cerebellum_compiler(
        self,
        compiler: ProceduralCerebellumCompiler | None = None,
        *,
        require_live_provenance: bool = True,
        task_label: str | None = None,
    ) -> ActionTrajectory:
        """Export an :class:`ActionTrajectory` guarded by provenance rules."""
        if require_live_provenance and self.provenance != PROVENANCE_LIVE:
            raise ValueError(
                f"Refusing to export trace with provenance={self.provenance!r} "
                f"when require_live_provenance=True (expected {PROVENANCE_LIVE!r})"
            )
        trajectory = self.to_action_trajectory(task_label=task_label)
        if compiler is not None:
            if getattr(compiler, "require_live_provenance", False) and (
                trajectory.provenance != PROVENANCE_LIVE
            ):
                raise ValueError(
                    "Compiler requires live_execution provenance"
                )
        return trajectory

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "plan_id": self.plan_id,
            "provenance": self.provenance,
            "steps": [step.to_dict() for step in self.steps],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GhostTraceV2:
        return cls(
            trace_id=str(data["trace_id"]),
            plan_id=str(data["plan_id"]),
            provenance=str(data.get("provenance", PROVENANCE_SYNTHETIC)),
            steps=[
                GhostTraceStep.from_dict(item) for item in data.get("steps", ())
            ],
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class ChoreographyPlanReport:
    """Aggregate execution report returned by :class:`MultiAppChoreographer`."""

    plan_id: str
    run_id: str
    status: str
    lane_results: dict[str, LaneExecutionResult]
    headroom: dict[str, Any]
    dynamic_concurrency: dict[str, Any]
    artifacts: dict[str, dict[str, Any]]
    trace: GhostTraceV2
    kill_switch_engaged: bool = False
    clipboard_used: bool = False
    artifact_dir: str = ""
    started_at: float = 0.0
    ended_at: float = 0.0
    focus_receipts: list[dict[str, Any]] = field(default_factory=list)
    barrier_receipts: list[dict[str, Any]] = field(default_factory=list)
    teardown_report: dict[str, Any] | None = None
    visual_assertion_receipts: list[dict[str, Any]] = field(default_factory=list)
    rollback_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "run_id": self.run_id,
            "status": self.status,
            "lane_results": {k: v.to_dict() for k, v in self.lane_results.items()},
            "headroom": dict(self.headroom),
            "dynamic_concurrency": dict(self.dynamic_concurrency),
            "artifacts": {k: dict(v) for k, v in self.artifacts.items()},
            "trace": self.trace.to_dict(),
            "kill_switch_engaged": self.kill_switch_engaged,
            "clipboard_used": self.clipboard_used,
            "artifact_dir": self.artifact_dir,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "focus_receipts": list(self.focus_receipts),
            "barrier_receipts": list(self.barrier_receipts),
            "teardown_report": (
                dict(self.teardown_report)
                if self.teardown_report is not None
                else None
            ),
            "visual_assertion_receipts": list(self.visual_assertion_receipts),
            "rollback_receipts": list(self.rollback_receipts),
        }


LaneExecutor = Callable[[ChoreographyLaneSpec, dict[str, Any]], Any]


class MultiAppChoreographer:
    """Executes multi-app choreography plans across isolated desktop/browser lanes."""

    def __init__(
        self,
        *,
        repo_root: str | Path | None = None,
        artifact_dir: str | Path | None = None,
        tier_policy: TierPolicy | None = None,
        pool_scheduler: PoolScheduler | None = None,
        kill_switch_path: str | Path | None = None,
        grounding_cascade: TieredGroundingCascade | None = None,
        focus_guard: ForegroundFocusGuard | None = None,
        teardown_registry: DeterministicTeardownRegistry | None = None,
    ) -> None:
        self.repo_root = Path(repo_root) if repo_root is not None else Path.cwd()
        self.artifact_dir = (
            Path(artifact_dir)
            if artifact_dir is not None
            else (self.repo_root / ".ops" / "choreographer_artifacts")
        )
        self.tier_policy = tier_policy or TierPolicy(
            repo_root=self.repo_root,
            kill_switch_path=kill_switch_path,
        )
        self._owns_scheduler = pool_scheduler is None
        self.pool_scheduler = pool_scheduler or PoolScheduler(
            ":memory:",
            kill_switch=self.tier_policy.is_kill_switch_engaged,
        )
        self.grounding_cascade: TieredGroundingCascade | None = grounding_cascade
        self.focus_guard: ForegroundFocusGuard = (
            focus_guard
            if focus_guard is not None
            else ForegroundFocusGuard(fail_closed=True, auto_restore=True)
        )
        self.teardown_registry: DeterministicTeardownRegistry = (
            teardown_registry
            if teardown_registry is not None
            else DeterministicTeardownRegistry()
        )

    def resolve_step_grounding(
        self,
        target: Any,
        *,
        ax_nodes: Any = None,
        image_bytes: bytes | None = None,
        force_tier: str | None = None,
        visual_drift_detected: bool = False,
    ) -> Any:
        """Resolve element grounding via ``self.grounding_cascade`` (lazily created if None)."""
        cascade = self.grounding_cascade
        if cascade is None:
            from fractalpus.cul.grounding_cascade import TieredGroundingCascade

            cascade = TieredGroundingCascade()
            self.grounding_cascade = cascade
        res = cascade.ground(
            target,
            ax_nodes=ax_nodes,
            image_bytes=image_bytes,
            force_tier=force_tier,
            visual_drift_detected=visual_drift_detected,
        )
        if res is None:
            tier_used = "unknown"
            hit = False
            has_coords = False
        else:
            raw_tier = (
                res.get("tier_used") if isinstance(res, Mapping) else getattr(res, "tier_used", None)
            )
            tier_used = str(raw_tier) if raw_tier else "unknown"
            raw_hit = res.get("hit") if isinstance(res, Mapping) else getattr(res, "hit", False)
            hit = bool(raw_hit)
            raw_bbox = res.get("bbox") if isinstance(res, Mapping) else getattr(res, "bbox", None)
            raw_center = (
                res.get("center") if isinstance(res, Mapping) else getattr(res, "center", None)
            )
            has_coords = raw_bbox is not None or raw_center is not None
        grounded_ok = bool(hit and has_coords)
        _emit_cul_decision_effect(
            action="resolve_step_grounding",
            consumer_id="cul.choreographer.grounding_consumer",
            activation_mechanism="fractalpus/cul/choreographer.py:MultiAppChoreographer.resolve_step_grounding",
            before=f"ungrounded:{type(target).__name__}",
            after=f"grounded:{tier_used}" if grounded_ok else "grounded:miss",
            receipt_id=f"ground:{tier_used}" if grounded_ok else f"ground:miss:{tier_used}",
            effective=grounded_ok,
            crashed=False,
            provenance="live_execution",
            detail={
                "tier_used": tier_used,
                "hit": hit,
                "has_coords": has_coords,
            },
        )
        return res

    def close(self) -> None:
        """Close the owned default PoolScheduler, if any."""
        if self._owns_scheduler and hasattr(self.pool_scheduler, "close"):
            try:
                self.pool_scheduler.close()
            except Exception:
                pass

    def _default_noop_executor(
        self,
        lane: ChoreographyLaneSpec,
        consumed: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "lane_id": lane.lane_id,
            "action": lane.action,
            "target": lane.target,
            "consumed_keys": sorted(consumed.keys()),
        }

    def run(
        self,
        plan: ChoreographyPlan,
        executors: Mapping[str, LaneExecutor] | None = None,
        *,
        default_executor: LaneExecutor | None = None,
        raise_on_kill_switch: bool = False,
    ) -> ChoreographyPlanReport:
        """Validate and execute *plan* across dynamically sized concurrent lanes."""
        started_at = time.time()
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        eff_prov = (
            plan.provenance
            if plan.provenance in ("live_execution", "dry_run", "synthetic_test")
            else "live_execution"
        )
        headroom = probe_live_host_headroom()
        dyn = compute_dynamic_concurrency(headroom)
        trace = GhostTraceV2(
            trace_id=f"trace-{run_id}",
            plan_id=plan.plan_id,
            provenance=plan.provenance,
        )

        # Fail-closed kill-switch check BEFORE validation/scheduling.
        if self.tier_policy.is_kill_switch_engaged():
            teardown_dict: dict[str, Any] | None = None
            if self.teardown_registry is not None:
                teardown_dict = self.teardown_registry.teardown_all(
                    reason="kill_switch_engaged"
                ).to_dict()
            if raise_on_kill_switch:
                raise KillSwitchError("Kill switch engaged before choreography run")
            _emit_cul_decision_effect(
                action="run",
                consumer_id="cul.choreographer.plan_report_consumer",
                activation_mechanism="fractalpus/cul/choreographer.py:MultiAppChoreographer.run",
                before=f"plan:{plan.plan_id}:lanes:{len(plan.lanes)}",
                after="status:HALTED_KILL_SWITCH",
                receipt_id=run_id,
                effective=False,
                crashed=False,
                provenance=eff_prov,
                detail={"plan_id": plan.plan_id, "status": "HALTED_KILL_SWITCH"},
            )
            return ChoreographyPlanReport(
                plan_id=plan.plan_id,
                run_id=run_id,
                status="HALTED_KILL_SWITCH",
                lane_results={},
                headroom=headroom,
                dynamic_concurrency=dyn,
                artifacts={},
                trace=trace,
                kill_switch_engaged=True,
                clipboard_used=False,
                artifact_dir=str(self.artifact_dir),
                started_at=started_at,
                ended_at=time.time(),
                teardown_report=teardown_dict,
            )

        plan.validate(repo_root=self.repo_root)
        validate_private_dir(
            self.artifact_dir,
            repo_root=self.repo_root,
            label="artifact_dir",
        )

        barrier_coord = BarrierCoordinator(plan.barriers)
        active_focus_guard = self.focus_guard
        if active_focus_guard is not None and active_focus_guard.baseline is None:
            active_focus_guard.capture_baseline()
        active_teardown = self.teardown_registry or DeterministicTeardownRegistry()

        lanes_by_id: dict[str, ChoreographyLaneSpec] = {
            lane.lane_id: lane for lane in plan.lanes
        }
        dependents: dict[str, set[str]] = {lid: set() for lid in lanes_by_id}
        remaining_deps: dict[str, set[str]] = {}
        for lid, lane in lanes_by_id.items():
            deps = set(lane.depends_on)
            remaining_deps[lid] = deps
            for dep in deps:
                dependents[dep].add(lid)

        results: dict[str, LaneExecutionResult] = {}
        artifacts: dict[str, dict[str, Any]] = {}
        visual_assertion_receipts: list[dict[str, Any]] = []
        rollback_receipts: list[dict[str, Any]] = []
        skipped_lanes: set[str] = set()
        kill_switch_tripped = False
        lock = threading.Lock()
        exec_map = dict(executors or {})
        fallback_exec = default_executor or self._default_noop_executor

        def _mark_dependents_skipped(root_id: str, reason: str) -> None:
            queue: deque[str] = deque(sorted(dependents[root_id]))
            while queue:
                child_id = queue.popleft()
                if child_id in results or child_id in skipped_lanes:
                    continue
                skipped_lanes.add(child_id)
                now = time.time()
                child_lane = lanes_by_id[child_id]
                results[child_id] = LaneExecutionResult(
                    lane_id=child_id,
                    surface_kind=child_lane.surface_kind,
                    status="SKIPPED",
                    started_at=now,
                    ended_at=now,
                    duration_ms=0.0,
                    handoff_reason=reason,
                )
                queue.extend(sorted(dependents[child_id]))

        def _execute_lane(lane: ChoreographyLaneSpec) -> LaneExecutionResult:
            t0 = time.time()
            profile_dir = lane.browser_profile_dir
            if lane.surface_kind == SURFACE_BROWSER_TAB_GROUP and not profile_dir:
                profile_dir = str(default_swarm_profile_dir())

            if self.tier_policy.is_kill_switch_engaged():
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status="HALTED_KILL_SWITCH",
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    browser_profile_dir=profile_dir,
                )

            policy_decision: PolicyDecision = self.tier_policy.evaluate(
                lane.action,
                lane.target,
                surface=_surface_label_for_policy(lane.surface_kind),
                context=lane.context,
            )
            if (
                policy_decision.requires_human_handoff
                or policy_decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value
                or policy_decision.tier == ActionTier.BLOCKED.value
            ):
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status=HUMAN_HANDOFF_REQUIRED,
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    policy_decision=policy_decision.to_dict(),
                    handoff_reason=policy_decision.reason,
                    browser_profile_dir=profile_dir,
                )

            # Read consumed artifacts with SHA-256 verification.
            consumed: dict[str, Any] = {}
            for art_name in lane.consumes_artifacts:
                with lock:
                    meta = artifacts.get(art_name)
                expected_sha = meta["sha256"] if meta else None
                consumed[art_name] = read_private_artifact(
                    self.artifact_dir,
                    art_name,
                    expected_sha256=expected_sha,
                )

            fn = exec_map.get(lane.lane_id, fallback_exec)
            pre_spec = lane.pre_visual_assertion or (
                lane.context.get("pre_visual_assertion")
                if isinstance(lane.context.get("pre_visual_assertion"), VisualAssertionSpec)
                else None
            )
            post_spec = lane.post_visual_assertion or (
                lane.context.get("post_visual_assertion")
                if isinstance(lane.context.get("post_visual_assertion"), VisualAssertionSpec)
                else None
            )
            rollback_fn = lane.rollback or (
                lane.context.get("rollback")
                if callable(lane.context.get("rollback"))
                else None
            )

            def _run_rollback(exc_obj: BaseException, reason_str: str) -> None:
                if rollback_fn is None:
                    return
                rb_t0 = time.perf_counter()
                rb_status = "ROLLED_BACK"
                rb_err_type: str | None = None
                try:
                    rollback_fn({"lane_id": lane.lane_id, "run_id": run_id}, exc_obj)
                except Exception as rb_exc:
                    rb_status = "ROLLBACK_FAILED"
                    rb_err_type = type(rb_exc).__name__
                rb_rec = RollbackReceipt(
                    node_id=lane.lane_id,
                    lane_id=lane.lane_id,
                    checkpoint_id=f"chk-{run_id}-{lane.lane_id}",
                    status=rb_status,
                    rollback_registered=True,
                    reason=reason_str,
                    error_type=rb_err_type,
                    duration_ms=round((time.perf_counter() - rb_t0) * 1000.0, 3),
                    completed_at=time.time(),
                )
                with lock:
                    rollback_receipts.append(
                        {
                            "node_id": rb_rec.node_id,
                            "lane_id": rb_rec.lane_id,
                            "checkpoint_id": rb_rec.checkpoint_id,
                            "status": rb_rec.status,
                            "rollback_registered": rb_rec.rollback_registered,
                            "reason": rb_rec.reason,
                            "error_type": rb_rec.error_type,
                            "duration_ms": rb_rec.duration_ms,
                            "completed_at": rb_rec.completed_at,
                        }
                    )

            try:
                if pre_spec is not None:
                    pre_rec = evaluate_visual_assertion_spec(
                        pre_spec,
                        node_id=lane.lane_id,
                        lane_id=lane.lane_id,
                        phase="pre",
                        capture_arg=lane,
                    )
                    with lock:
                        visual_assertion_receipts.append(vars(pre_rec))
                output = fn(lane, consumed)
                if post_spec is not None:
                    post_rec = evaluate_visual_assertion_spec(
                        post_spec,
                        node_id=lane.lane_id,
                        lane_id=lane.lane_id,
                        phase="post",
                        capture_arg=lane,
                    )
                    with lock:
                        visual_assertion_receipts.append(vars(post_rec))
                if lane.barrier_phase is not None:
                    barrier_coord.arrive(
                        lane.barrier_phase,
                        lane.lane_id,
                        surface_kind=lane.surface_kind,
                    )
                if active_focus_guard is not None:
                    active_focus_guard.verify(
                        lane_id=lane.lane_id,
                        surface_kind=lane.surface_kind,
                    )
            except VisualAssertionError as exc:
                failed_rec = (exc.details or {}).get("receipt")
                if isinstance(failed_rec, VisualAssertionReceipt):
                    with lock:
                        visual_assertion_receipts.append(vars(failed_rec))
                _run_rollback(exc, f"VisualAssertionError: {exc}")
                barrier_coord.poison_all(
                    f"VisualAssertionError: {exc}", source_lane=lane.lane_id
                )
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status="FAILED",
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    policy_decision=policy_decision.to_dict(),
                    error=f"VisualAssertionError: {exc}",
                    browser_profile_dir=profile_dir,
                )
            except (AuthGateError, PermissionDeniedError) as exc:
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status=HUMAN_HANDOFF_REQUIRED,
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    policy_decision=policy_decision.to_dict(),
                    handoff_reason=str(exc),
                    browser_profile_dir=profile_dir,
                )
            except KillSwitchError as exc:
                barrier_coord.poison_all("kill_switch_engaged", source_lane=lane.lane_id)
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status="HALTED_KILL_SWITCH",
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    policy_decision=policy_decision.to_dict(),
                    error=str(exc),
                    browser_profile_dir=profile_dir,
                )
            except (BarrierTimeoutError, BarrierPoisonedError, FocusViolationError) as exc:
                barrier_coord.poison_all(
                    f"{type(exc).__name__}: {exc}", source_lane=lane.lane_id
                )
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status="FAILED",
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    policy_decision=policy_decision.to_dict(),
                    error=f"{type(exc).__name__}: {exc}",
                    browser_profile_dir=profile_dir,
                )
            except Exception as exc:
                barrier_coord.poison_all(
                    f"{type(exc).__name__}: {exc}", source_lane=lane.lane_id
                )
                t1 = time.time()
                return LaneExecutionResult(
                    lane_id=lane.lane_id,
                    surface_kind=lane.surface_kind,
                    status="FAILED",
                    started_at=t0,
                    ended_at=t1,
                    duration_ms=(t1 - t0) * 1000.0,
                    policy_decision=policy_decision.to_dict(),
                    error=f"{type(exc).__name__}: {exc}",
                    browser_profile_dir=profile_dir,
                )

            art_meta: dict[str, Any] | None = None
            if lane.produces_artifact is not None:
                art_meta = write_private_artifact(
                    self.artifact_dir,
                    lane.produces_artifact,
                    output,
                )
                with lock:
                    artifacts[lane.produces_artifact] = art_meta

            t1 = time.time()
            return LaneExecutionResult(
                lane_id=lane.lane_id,
                surface_kind=lane.surface_kind,
                status="SUCCEEDED",
                started_at=t0,
                ended_at=t1,
                duration_ms=(t1 - t0) * 1000.0,
                artifact=art_meta,
                output=output,
                policy_decision=policy_decision.to_dict(),
                browser_profile_dir=profile_dir,
            )

        max_workers = max(1, int(dyn["recommended_lanes"]))
        ready: deque[str] = deque(
            sorted(lid for lid, deps in remaining_deps.items() if not deps)
        )
        in_flight: dict[Future[LaneExecutionResult], str] = {}
        teardown_report_dict: dict[str, Any] | None = None

        try:
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                while ready or in_flight:
                    while ready and not kill_switch_tripped:
                        if self.tier_policy.is_kill_switch_engaged():
                            kill_switch_tripped = True
                            barrier_coord.poison_all("kill_switch_engaged")
                            break
                        lid = ready.popleft()
                        if lid in skipped_lanes or lid in results:
                            continue
                        fut = pool.submit(_execute_lane, lanes_by_id[lid])
                        in_flight[fut] = lid

                    if not in_flight:
                        break

                    done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done:
                        lid = in_flight.pop(fut)
                        res = fut.result()
                        results[lid] = res
                        lane_spec = lanes_by_id[lid]
                        raw_receipt: Any = None
                        if isinstance(res.output, Mapping) and res.output.get("grounding_receipt") is not None:
                            raw_receipt = res.output.get("grounding_receipt")
                        elif lane_spec.context.get("grounding_receipt") is not None:
                            raw_receipt = lane_spec.context.get("grounding_receipt")
                        elif (
                            lane_spec.context.get("grounding_target") is not None
                            and self.grounding_cascade is not None
                        ):
                            raw_receipt = self.resolve_step_grounding(
                                lane_spec.context["grounding_target"],
                                ax_nodes=lane_spec.context.get("ax_nodes"),
                                image_bytes=lane_spec.context.get("image_bytes"),
                                force_tier=lane_spec.context.get("force_tier"),
                                visual_drift_detected=bool(
                                    lane_spec.context.get("visual_drift_detected", False)
                                ),
                            )
                        step_receipt: dict[str, Any] | None = None
                        if isinstance(raw_receipt, Mapping):
                            step_receipt = dict(raw_receipt)
                        elif raw_receipt is not None and hasattr(raw_receipt, "to_dict"):
                            converted = raw_receipt.to_dict()
                            if isinstance(converted, Mapping):
                                step_receipt = dict(converted)
                        trace.record_step(
                            lane_id=lid,
                            modality=_modality_for_lane(lane_spec),
                            action=lane_spec.action,
                            target=lane_spec.target,
                            status=res.status,
                            grounding_receipt=step_receipt,
                        )
                        if res.status == "HALTED_KILL_SWITCH":
                            kill_switch_tripped = True
                            barrier_coord.poison_all("kill_switch_engaged", source_lane=lid)
                            _mark_dependents_skipped(lid, "kill_switch_engaged")
                        elif res.status == HUMAN_HANDOFF_REQUIRED:
                            _mark_dependents_skipped(
                                lid, f"upstream_handoff:{lid}"
                            )
                        elif res.status == "FAILED":
                            barrier_coord.poison_all(
                                f"lane_failed:{lid}", source_lane=lid
                            )
                            _mark_dependents_skipped(
                                lid, f"upstream_failed:{lid}"
                            )
                        else:
                            for child_id in sorted(dependents[lid]):
                                remaining_deps[child_id].discard(lid)
                                if (
                                    not remaining_deps[child_id]
                                    and child_id not in skipped_lanes
                                    and child_id not in results
                                ):
                                    ready.append(child_id)
        finally:
            teardown_reason = (
                "kill_switch_engaged"
                if kill_switch_tripped
                else "choreography_run_complete"
            )
            teardown_report_dict = active_teardown.teardown_all(
                reason=teardown_reason
            ).to_dict()

        if kill_switch_tripped:
            if raise_on_kill_switch:
                raise KillSwitchError("Kill switch engaged during choreography run")
            overall = "HALTED_KILL_SWITCH"
        elif any(r.status == "FAILED" for r in results.values()):
            overall = "FAILED"
        elif any(r.status == HUMAN_HANDOFF_REQUIRED for r in results.values()):
            overall = "PARTIAL_HANDOFF"
        else:
            overall = "SUCCEEDED"

        _emit_cul_decision_effect(
            action="run",
            consumer_id="cul.choreographer.plan_report_consumer",
            activation_mechanism="fractalpus/cul/choreographer.py:MultiAppChoreographer.run",
            before=f"plan:{plan.plan_id}:lanes:{len(plan.lanes)}",
            after=f"status:{overall}:completed:{len(results)}",
            receipt_id=run_id,
            effective=overall in ("SUCCEEDED", "PARTIAL_HANDOFF"),
            crashed=False,
            provenance=eff_prov,
            detail={
                "plan_id": plan.plan_id,
                "status": overall,
                "completed_lanes": len(results),
            },
        )
        return ChoreographyPlanReport(
            plan_id=plan.plan_id,
            run_id=run_id,
            status=overall,
            lane_results=results,
            headroom=headroom,
            dynamic_concurrency=dyn,
            artifacts=artifacts,
            trace=trace,
            kill_switch_engaged=kill_switch_tripped,
            clipboard_used=False,
            artifact_dir=str(self.artifact_dir),
            started_at=started_at,
            ended_at=time.time(),
            focus_receipts=(
                active_focus_guard.receipts()
                if active_focus_guard is not None
                else []
            ),
            barrier_receipts=barrier_coord.receipts(),
            teardown_report=teardown_report_dict,
            visual_assertion_receipts=visual_assertion_receipts,
            rollback_receipts=rollback_receipts,
        )


def _run_verify_plan() -> dict[str, Any]:
    """Run synthetic dry-run verifying all 8 Multi-App Choreographer invariants."""
    checks: dict[str, dict[str, Any]] = {}
    headroom = probe_live_host_headroom()
    dyn = compute_dynamic_concurrency(headroom)

    with tempfile.TemporaryDirectory(prefix="w9_verify_") as tmp:
        tmp_path = Path(tmp)
        artifact_dir = tmp_path / "artifacts"
        ks_path = tmp_path / "KILL_SWITCH"
        choreo = MultiAppChoreographer(
            repo_root=tmp_path,
            artifact_dir=artifact_dir,
            tier_policy=TierPolicy(
                repo_root=tmp_path,
                kill_switch_path=ks_path,
                allowlisted_origins=("https://example.test", "https://shop.test"),
            ),
            kill_switch_path=ks_path,
        )

        try:
            # 1. DAG + artifact handoff
            handoff_plan = ChoreographyPlan(
                plan_id="verify-dag-handoff",
                lanes=(
                    ChoreographyLaneSpec(
                        lane_id="producer",
                        surface_kind=SURFACE_DESKTOP_HDESK,
                        app_origin="app://producer",
                        action="inspect",
                        produces_artifact="shared.json",
                    ),
                    ChoreographyLaneSpec(
                        lane_id="consumer",
                        surface_kind=SURFACE_BROWSER_TAB_GROUP,
                        app_origin="https://example.test",
                        action="navigate",
                        target="https://example.test/view",
                        depends_on=("producer",),
                        consumes_artifacts=("shared.json",),
                    ),
                ),
            )
            rep1 = choreo.run(
                handoff_plan,
                executors={
                    "producer": lambda _l, _c: {"token": "ok-123"},
                    "consumer": lambda _l, c: {"seen": c["shared.json"]["token"]},
                },
            )
            checks["dag_and_artifact_handoff"] = {
                "ok": (
                    rep1.status == "SUCCEEDED"
                    and rep1.lane_results["consumer"].output == {"seen": "ok-123"}
                    and not rep1.clipboard_used
                )
            }

            # 2. Parallel independent lanes
            barrier = threading.Barrier(2, timeout=2.0)

            def _sync_exec(lane: ChoreographyLaneSpec, _c: dict[str, Any]) -> dict[str, str]:
                barrier.wait()
                return {"lane": lane.lane_id}

            par_plan = ChoreographyPlan(
                plan_id="verify-parallel",
                lanes=(
                    ChoreographyLaneSpec(
                        lane_id="p1",
                        surface_kind=SURFACE_DESKTOP_HDESK,
                        app_origin="app://p1",
                        action="inspect",
                    ),
                    ChoreographyLaneSpec(
                        lane_id="p2",
                        surface_kind=SURFACE_DESKTOP_WATCHABLE_VD,
                        app_origin="app://p2",
                        action="inspect",
                    ),
                ),
            )
            par_ok = True
            try:
                rep2 = choreo.run(par_plan, default_executor=_sync_exec)
                par_ok = rep2.status == "SUCCEEDED"
            except Exception:
                par_ok = False
            checks["parallel_independent_lanes"] = {"ok": par_ok or dyn["recommended_lanes"] == 1}

            # 3. Tier-B single-lane pause without halting siblings
            tb_plan = ChoreographyPlan(
                plan_id="verify-tier-b",
                lanes=(
                    ChoreographyLaneSpec(
                        lane_id="checkout_lane",
                        surface_kind=SURFACE_BROWSER_TAB_GROUP,
                        app_origin="https://shop.test",
                        action="submit_payment",
                        target="https://shop.test/checkout",
                    ),
                    ChoreographyLaneSpec(
                        lane_id="checkout_child",
                        surface_kind=SURFACE_BROWSER_TAB_GROUP,
                        app_origin="https://shop.test",
                        action="read_dom",
                        depends_on=("checkout_lane",),
                    ),
                    ChoreographyLaneSpec(
                        lane_id="sibling_lane",
                        surface_kind=SURFACE_DESKTOP_HDESK,
                        app_origin="app://notes",
                        action="inspect",
                    ),
                ),
            )
            rep3 = choreo.run(tb_plan)
            checks["tier_b_single_lane_pause"] = {
                "ok": (
                    rep3.status == "PARTIAL_HANDOFF"
                    and rep3.lane_results["checkout_lane"].status == HUMAN_HANDOFF_REQUIRED
                    and rep3.lane_results["checkout_child"].status == "SKIPPED"
                    and rep3.lane_results["sibling_lane"].status == "SUCCEEDED"
                )
            }

            # 4. MSIX / WindowsApps guard
            msix_blocked = False
            try:
                validate_native_executable_path(
                    r"C:\Program Files\WindowsApps\Fake.App_1.0\app.exe"
                )
            except PermissionDeniedError:
                msix_blocked = True
            checks["msix_executable_guard"] = {"ok": msix_blocked}

            # 5. Kill-switch fail-closed
            ks_path.write_text("STOP", encoding="utf-8")
            rep5 = choreo.run(handoff_plan)
            ks_path.unlink(missing_ok=True)
            checks["kill_switch_fail_closed"] = {
                "ok": rep5.status == "HALTED_KILL_SWITCH" and rep5.kill_switch_engaged
            }

            # 6. Hard privacy rail
            privacy_blocked = False
            try:
                validate_capture_spec(tmp_path / "docs" / "captures", repo_root=tmp_path)
            except PermissionDeniedError:
                privacy_blocked = True
            checks["privacy_rail"] = {"ok": privacy_blocked}

            # 7. Dynamic headroom concurrency (no static caps)
            checks["dynamic_headroom_concurrency"] = {
                "ok": isinstance(dyn["recommended_lanes"], int) and dyn["recommended_lanes"] >= 1
            }

            # 8. GhostTraceV2 -> ActionTrajectory provenance guard
            prov_blocked = False
            try:
                rep1.trace.export_for_cerebellum_compiler(require_live_provenance=True)
            except ValueError:
                prov_blocked = True
            traj = rep1.trace.to_action_trajectory()
            checks["ghost_trace_provenance_guard"] = {
                "ok": prov_blocked and isinstance(traj, ActionTrajectory) and len(traj.steps) == 2
            }
        finally:
            choreo.close()

    all_ok = all(item["ok"] for item in checks.values())
    return {
        "ok": all_ok,
        "honesty_label": "unit_verified",
        "headroom": headroom,
        "dynamic_concurrency": dyn,
        "checks": checks,
        "provenance": PROVENANCE_SYNTHETIC,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Multi-App Choreographer CLI")
    parser.add_argument(
        "--verify-plan",
        action="store_true",
        help="Run synthetic dry-run verifying all 8 invariants",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output",
    )
    args = parser.parse_args(argv)

    if args.verify_plan:
        result = _run_verify_plan()
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["ok"] else 1

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
