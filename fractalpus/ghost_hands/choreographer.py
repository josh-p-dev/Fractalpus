"""Multi-App Choreographer for isolated desktop and browser swarm workflows.

Composes:
- :mod:`fractalpus.ghost_hands.swarm_choreographer` (DAG validation via ``ChoreographyGraph``)
- :mod:`fractalpus.ghost_hands.pool_scheduler` (live headroom probing & pool scheduling)
- :mod:`fractalpus.ghost_hands.tier_policy` (Tier-A/Tier-B policy & fail-closed kill switch)
- :mod:`fractalpus.ghost_hands.real_browser_bridge` (default swarm browser profile dir)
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
from typing import TYPE_CHECKING, Any, Callable, Mapping, NoReturn, Sequence
import uuid

if TYPE_CHECKING:
    from fractalpus.ghost_hands.grounding_cascade import TieredGroundingCascade

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.errors import (
    AuthGateError,
    KillSwitchError,
    PermissionDeniedError,
)
from fractalpus.ghost_hands.hdesk_barrier import (
    BarrierCoordinator,
    BarrierPhase,
    BarrierPoisonedError,
    BarrierTimeoutError,
    DeterministicTeardownRegistry,
    FocusViolationError,
    ForegroundFocusGuard,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (
    compute_dhash_64,
    dhash_hamming_distance,
)
from fractalpus.ghost_hands.pool_scheduler import (
    PoolScheduler,
    SURFACE_BROWSER_TAB_GROUP,
    SURFACE_DESKTOP_HDESK,
    SURFACE_DESKTOP_WATCHABLE_VD,
    VALID_SURFACE_KINDS,
    probe_live_host_headroom,
)
from fractalpus.ghost_hands.real_browser_bridge import default_swarm_profile_dir
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from enum import Enum
import heapq
import hmac
from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.element_store import (
    ElementRecord,
    ElementStore,
    SharedElementAnchor,
    compute_semantic_fingerprint,
)
from fractalpus.ghost_hands.errors import GhostHandsError, TerminalUIError
from fractalpus.ghost_hands.jev_vision_pyramid import redact_png_regions
from fractalpus.ghost_hands.pool_scheduler import (
    ClipboardLease,
    SurfaceSlotLease,
)
@dataclass(frozen=True)
class ChoreographyArtifact:
    """Verified JSON-serializable artifact shared across choreography lanes."""

    artifact_id: str
    run_id: str
    topic: str
    source_lane: str
    source_surface: str
    target_lanes: tuple[str, ...]
    payload: dict[str, Any]
    content_sha256: str
    verified: bool
    fencing_token: int
    created_at: float
    ttl_s: float | None = 300.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "run_id": self.run_id,
            "topic": self.topic,
            "source_lane": self.source_lane,
            "source_surface": self.source_surface,
            "target_lanes": list(self.target_lanes),
            "payload": dict(self.payload),
            "content_sha256": self.content_sha256,
            "verified": bool(self.verified),
            "fencing_token": int(self.fencing_token),
            "created_at": float(self.created_at),
            "ttl_s": float(self.ttl_s) if self.ttl_s is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChoreographyArtifact:
        raw_targets = data.get("target_lanes", ())
        target_lanes = (
            tuple(str(item) for item in raw_targets)
            if isinstance(raw_targets, (list, tuple, set, frozenset))
            else ()
        )
        raw_payload = data.get("payload", {})
        payload = dict(raw_payload) if isinstance(raw_payload, Mapping) else {}
        ttl_raw = data.get("ttl_s", 300.0)
        ttl_s = float(ttl_raw) if ttl_raw is not None else None
        return cls(
            artifact_id=str(data["artifact_id"]),
            run_id=str(data["run_id"]),
            topic=str(data["topic"]),
            source_lane=str(data["source_lane"]),
            source_surface=str(data.get("source_surface", "browser_tab_group")),
            target_lanes=target_lanes,
            payload=payload,
            content_sha256=str(data["content_sha256"]),
            verified=bool(data.get("verified", True)),
            fencing_token=int(data.get("fencing_token", 0)),
            created_at=float(data["created_at"]),
            ttl_s=ttl_s,
        )


@dataclass(frozen=True)
class ChoreographyWakeEvent:
    """Zero-polling wake notification delivered to a subscribed choreography lane."""

    event_id: str
    run_id: str
    topic: str
    artifact: ChoreographyArtifact | None
    pheromone_kind: str
    target_lane: str
    reason: str
    woke_at: float
    llm_tokens_used: int = 0


StigmergicBusBridge = Any
from fractalpus.ghost_hands.tier_policy import (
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
    "ChoreographyError",
    "ChoreographyCycleError",
    "ChoreographyTimeoutError",
    "ChoreographyCollisionError",
    "VisualAssertionError",
    "IrreversibleActionError",
    "ReversibilityClass",
    "VisualAssertionSpec",
    "VisualAssertionReceipt",
    "RollbackReceipt",
    "SurfaceSpec",
    "CheckpointSnapshot",
    "WatchableVDTelemetry",
    "ChoreographyNode",
    "ChoreographyGraph",
    "ChoreographyContext",
    "NodeExecutionResult",
    "ChoreographyRunReport",
    "SwarmChoreographer",
    "CanonLawViolationError",
    "BANNED_HOLLOWING_PATTERNS",
    "validate_canon_law_1",
    "UniversalControlLandmark",
    "UniversalPerceptionResolver",
    "CrossAppHandoffArtifact",
    "CrossAppStepReceipt",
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


def _emit_ghost_hands_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    crash_count: int | None = None,
    provenance: str = "live_execution",
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    organ_id: str = "fractalpus.ghost_hands.choreographer",
    phase_prefix: str = "ghost_hands",
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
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
        "crash_count": int(crash_count) if crash_count is not None else (1 if crashed else 0),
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
            phase=f"{phase_prefix}:{action}",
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



def _emit_swarm_decision_effect(**kwargs: Any) -> dict[str, Any] | None:
    kwargs.setdefault("organ_id", "fractalpus.ghost_hands.swarm_choreographer")
    return _emit_ghost_hands_decision_effect(**kwargs)


def _emit_graph_validate(
    mechanism: str, after: str, receipt_id: str, effective: bool, detail: dict[str, Any],
) -> None:
    _emit_swarm_decision_effect(
        action="graph_validate",
        consumer_id="fractalpus.ghost_hands.swarm_choreographer.execute_graph",
        activation_mechanism=mechanism,
        before="topo_validated_graph" if mechanism == "choreography_graph_reversibility_gate" else "unvalidated_graph",
        after=after,
        receipt_id=receipt_id,
        effective=effective,
        detail=detail,
    )


class ChoreographyError(GhostHandsError):
    """Base error for multi-app swarm choreography failures."""

    code: str = "choreography_error"


class ChoreographyCycleError(ChoreographyError):
    """Raised when a choreography graph contains a cycle or invalid dependency."""

    code: str = "choreography_cycle"


class ChoreographyTimeoutError(ChoreographyError):
    """Raised when a choreography node or topic wait exceeds its timeout."""

    code: str = "choreography_timeout"


class ChoreographyCollisionError(ChoreographyError):
    """Raised when concurrent execution violates surface or clipboard exclusivity."""

    code: str = "choreography_collision"


class VisualAssertionError(ChoreographyError):
    """Raised when a visual pre- or post-condition assertion fails."""

    code: str = "visual_assertion_failed"


class IrreversibleActionError(TerminalUIError):
    """Raised when an irreversible external action is attempted without explicit opt-in."""

    code: str = "irreversible_action"


class CanonLawViolationError(ChoreographyError):
    """Raised when an action or metadata violates Canon Law 1 (Hybrid Read / Hardware Write)."""

    code: str = "canon_law_1_violation"

    def __init__(
        self,
        message: str,
        *,
        shortcut_category: str,
        matched_pattern: str,
        offending_text: str,
        context: str = "choreographer",
    ) -> None:
        self.shortcut_category = str(shortcut_category)
        self.matched_pattern = str(matched_pattern)
        self.offending_text = str(offending_text)
        self.context = str(context)
        super().__init__(
            message,
            details={
                "shortcut_category": self.shortcut_category,
                "matched_pattern": self.matched_pattern,
                "offending_text": self.offending_text,
                "context": self.context,
            },
        )


BANNED_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "headless_3d_python",
        re.compile(
            r"\b(?:3d_app|dcc)\b[^\n]*(?:--background|-b)\b[^\n]*(?:--python|-P)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "dcc_bpy_bypass",
        re.compile(r"\bimport\s+bpy\b|\bbpy\.[a-zA-Z_]|\bbpy\b", re.IGNORECASE),
    ),
    ("fluidsynth_cli", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    (
        "daw_cli_render",
        re.compile(r"\b(?:daw|audio_app)\b[^\n]*-renderproject\b", re.IGNORECASE),
    ),
    ("wm_settext_injection", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE)),
    (
        "api_download_bypass",
        re.compile(
            r"\b(?:urllib(?:\.request)?\.(?:urlopen|urlretrieve)|curl\s+(?:-[A-Za-z0-9]+\s+)*https?://|wget\s+https?://)",
            re.IGNORECASE,
        ),
    ),
)


def _iter_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for v in value.values():
            yield from _iter_strings(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_strings(item)


def validate_canon_law_1(
    action_text: str,
    *,
    context: str = "choreographer",
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Scan *action_text* and string values in *metadata* for banned hollowing patterns."""
    candidates: list[str] = []
    if action_text:
        candidates.append(str(action_text))
    if metadata is not None:
        candidates.extend(_iter_strings(metadata))

    for text in candidates:
        for category, pattern in BANNED_HOLLOWING_PATTERNS:
            match = pattern.search(text)
            if match is not None:
                raise CanonLawViolationError(
                    f"Canon Law 1 violation ({category}) in {context}: {match.group(0)!r}",
                    shortcut_category=category,
                    matched_pattern=pattern.pattern,
                    offending_text=match.group(0),
                    context=context,
                )


@dataclass(frozen=True)
class UniversalControlLandmark:
    """Universal read-only perception landmark resolved without hardcoded coordinates."""

    control_id: str
    label: str
    perception_source: str  # "uia_readonly" | "x11_readonly" | "jev_vision_landmark"
    bbox: tuple[int, int, int, int]
    confidence: float
    vision_model_slug: str = MODEL_SLUG_JEV_1_16_0
    hardware_input_channel: str = "os_hardware_input"
    zero_hardcoded_coords: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "control_id": self.control_id,
            "label": self.label,
            "perception_source": self.perception_source,
            "bbox": list(self.bbox),
            "confidence": float(self.confidence),
            "vision_model_slug": self.vision_model_slug,
            "hardware_input_channel": self.hardware_input_channel,
            "zero_hardcoded_coords": bool(self.zero_hardcoded_coords),
        }


class UniversalPerceptionResolver:
    """Resolves UI control landmarks via read-only UIA/X11 trees or hosted Jev Vision."""

    def __init__(
        self,
        *,
        vision_landmark_fn: Callable[
            [str, str, Mapping[str, Any] | None], Mapping[str, Any] | None
        ]
        | None = None,
    ) -> None:
        self._vision_landmark_fn = vision_landmark_fn

    def resolve(
        self,
        query: str,
        *,
        app_id: str,
        a11y_nodes: Sequence[Mapping[str, Any]] = (),
        perception_backend: str = "uia_readonly",
        frame_context: Mapping[str, Any] | None = None,
    ) -> UniversalControlLandmark:
        norm_query = str(query).strip().lower()
        query_tokens = [tok for tok in re.split(r"[\s_\-]+", norm_query) if tok]

        # 1. Search read-only UIA/X11 accessibility nodes first.
        for idx, node in enumerate(a11y_nodes):
            label = str(node.get("name") or node.get("label") or "").strip()
            role = str(node.get("role") or "").strip()
            haystack = f"{label} {role}".strip().lower()
            if not haystack or not norm_query:
                continue
            if norm_query in haystack or (
                query_tokens and all(tok in haystack for tok in query_tokens)
            ):
                raw_bbox = node.get("bbox") or (0, 0, 0, 0)
                bbox = (
                    int(raw_bbox[0]),
                    int(raw_bbox[1]),
                    int(raw_bbox[2]),
                    int(raw_bbox[3]),
                )
                control_id = str(
                    node.get("control_id") or node.get("id") or f"{app_id}:a11y:{idx}"
                )
                return UniversalControlLandmark(
                    control_id=control_id,
                    label=label or query,
                    perception_source=perception_backend,
                    bbox=bbox,
                    confidence=float(node.get("confidence", 1.0)),
                    vision_model_slug=MODEL_SLUG_JEV_1_16_0,
                    hardware_input_channel="os_hardware_input",
                    zero_hardcoded_coords=True,
                )

        # 2. Fallback to hosted Jev Vision landmark resolution.
        if self._vision_landmark_fn is not None:
            vision_hit = self._vision_landmark_fn(query, app_id, frame_context)
            if vision_hit is not None:
                raw_bbox = vision_hit.get("bbox") or (0, 0, 0, 0)
                bbox = (
                    int(raw_bbox[0]),
                    int(raw_bbox[1]),
                    int(raw_bbox[2]),
                    int(raw_bbox[3]),
                )
                return UniversalControlLandmark(
                    control_id=str(
                        vision_hit.get("control_id") or f"{app_id}:jev:{norm_query}"
                    ),
                    label=str(vision_hit.get("label") or query),
                    perception_source="jev_vision_landmark",
                    bbox=bbox,
                    confidence=float(vision_hit.get("confidence", 0.0)),
                    vision_model_slug=MODEL_SLUG_JEV_1_16_0,
                    hardware_input_channel="os_hardware_input",
                    zero_hardcoded_coords=True,
                )

        raise VisualAssertionError(
            f"Unable to resolve universal control landmark for {query!r} in {app_id!r}"
        )


@dataclass(frozen=True)
class CrossAppHandoffArtifact:
    """Verified handoff artifact passed between stages in a cross-app composition."""

    artifact_id: str
    stage_id: str
    source_app_id: str
    target_app_id: str
    artifact_name: str
    content_sha256: str
    payload: dict[str, Any]
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "stage_id": self.stage_id,
            "source_app_id": self.source_app_id,
            "target_app_id": self.target_app_id,
            "artifact_name": self.artifact_name,
            "content_sha256": self.content_sha256,
            "payload": dict(self.payload),
            "created_at": float(self.created_at),
        }


@dataclass(frozen=True)
class CrossAppStepReceipt:
    """Verifiable execution receipt emitted for each stage of a cross-app composition."""

    step_id: str
    app_id: str
    lane_id: str
    action: str
    hardware_input_channel: str
    perception_landmark: UniversalControlLandmark | None
    canon_law_1_verified: bool
    handoff_artifacts_in: tuple[str, ...]
    handoff_artifacts_out: tuple[str, ...]
    status: str
    jev_model_slug: str
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "app_id": self.app_id,
            "lane_id": self.lane_id,
            "action": self.action,
            "hardware_input_channel": self.hardware_input_channel,
            "perception_landmark": (
                self.perception_landmark.to_dict()
                if self.perception_landmark is not None
                else None
            ),
            "canon_law_1_verified": bool(self.canon_law_1_verified),
            "handoff_artifacts_in": list(self.handoff_artifacts_in),
            "handoff_artifacts_out": list(self.handoff_artifacts_out),
            "status": self.status,
            "jev_model_slug": self.jev_model_slug,
            "receipt_sha256": self.receipt_sha256,
        }


class ReversibilityClass(str, Enum):
    """Reversibility classification governing transactional choreography safety."""

    IDEMPOTENT_READ = "idempotent_read"
    REVERSIBLE_LOCAL_UI = "reversible_local_ui"
    COMPENSATABLE_LOCAL_FS = "compensatable_local_fs"
    IRREVERSIBLE_EXTERNAL = "irreversible_external"


@dataclass(frozen=True)
class VisualAssertionSpec:
    """Declarative visual pre/post-condition assertion for a ChoreographyNode.

    Supports ``$0`` local 64-bit dHash distance bounds, forbidden modal/dialog
    signature matching, and optional hosted Jev ``noul`` checks with ``#000000``
    region redaction before egress and deterministic fallback when unkeyed.
    """

    expected_dhash: str | None = None
    max_dhash_distance: int | None = None
    min_dhash_distance: int | None = None
    forbidden_dhashes: tuple[str, ...] = ()
    forbidden_max_distance: int = 6
    capture_frame: Callable[[ChoreographyContext], bytes | None] | None = None
    sensitive_regions: tuple[tuple[int, int, int, int], ...] = ()
    jev_noul_prompt: str | None = None
    jev_noul_min_score: float = 0.70
    jev_fail_closed: bool = False
    jev_model: str = HOSTED_JEV_MODEL_ID
    capture_provenance: str = "isolated_hdesk_hwnd"
    require_frame: bool = False
    label: str = ""

    def __post_init__(self) -> None:
        if self.capture_frame is not None and not callable(self.capture_frame):
            raise TypeError("capture_frame must be callable or None")
        if self.forbidden_max_distance < 0 or self.forbidden_max_distance > 64:
            raise ValueError(
                f"forbidden_max_distance must be in [0, 64], got {self.forbidden_max_distance!r}"
            )
        if self.max_dhash_distance is not None and not (0 <= self.max_dhash_distance <= 64):
            raise ValueError(
                f"max_dhash_distance must be in [0, 64], got {self.max_dhash_distance!r}"
            )
        if self.min_dhash_distance is not None and not (0 <= self.min_dhash_distance <= 64):
            raise ValueError(
                f"min_dhash_distance must be in [0, 64], got {self.min_dhash_distance!r}"
            )
        if not (0.0 <= float(self.jev_noul_min_score) <= 1.0):
            raise ValueError(
                f"jev_noul_min_score must be in [0.0, 1.0], got {self.jev_noul_min_score!r}"
            )


@dataclass(frozen=True)
class VisualAssertionReceipt:
    """Structured receipt emitted for every visual pre/post-condition check."""

    node_id: str
    lane_id: str
    phase: str  # "pre" | "post"
    passed: bool
    check_mode: str  # "local_dhash" | "forbidden_signature" | "jev_noul" | "jev_fallback" | "skipped_no_frame"
    failure_reason: str | None = None
    frame_sha256: str | None = None
    observed_dhash: str | None = None
    expected_dhash: str | None = None
    dhash_distance: int | None = None
    matched_forbidden_dhash: str | None = None
    redacted_region_count: int = 0
    jev_call_id: str | None = None
    jev_status: str | None = None
    jev_noul_score: float | None = None
    estimated_cost_usd: float | None = None
    duration_ms: float = 0.0
    abort_latency_ms: float | None = None
    label: str = ""


@dataclass(frozen=True)
class RollbackReceipt:
    """Structured receipt emitted for each CheckpointSnapshot rollback attempt."""

    node_id: str
    lane_id: str
    checkpoint_id: str
    status: str  # "ROLLED_BACK" | "ROLLBACK_FAILED"
    rollback_registered: bool
    reason: str
    error_type: str | None = None
    duration_ms: float = 0.0
    completed_at: float = 0.0


@dataclass(frozen=True)
class SurfaceSpec:
    """Declarative specification for an isolated desktop or browser execution surface."""

    surface_kind: str
    surface_id: str
    app_origin: str
    route_pattern: str = "/"
    app_family: str = ""
    needs_clipboard: bool = False
    watchable_vd_id: str | None = None
    tab_group_id: str | None = None
    allow_foreground_steal: bool = False

    def __post_init__(self) -> None:
        if self.surface_kind not in VALID_SURFACE_KINDS:
            raise ValueError(
                f"surface_kind must be one of {VALID_SURFACE_KINDS}, "
                f"got {self.surface_kind!r}"
            )
        if not isinstance(self.surface_id, str) or not self.surface_id.strip():
            raise ValueError("surface_id must be a non-empty string")
        if not isinstance(self.app_origin, str) or not self.app_origin.strip():
            raise ValueError("app_origin must be a non-empty string")


@dataclass(frozen=True)
class CheckpointSnapshot:
    """Immutable snapshot of a node checkpoint before, during, or after execution."""

    checkpoint_id: str
    run_id: str
    node_id: str
    lane_id: str
    surface_kind: str
    surface_id: str
    fencing_token: int
    captured_at: float
    state_snapshot: dict[str, Any]
    rollback_registered: bool
    status: str  # "CAPTURED" | "COMMITTED" | "ROLLED_BACK" | "ROLLBACK_FAILED"


@dataclass(frozen=True)
class WatchableVDTelemetry:
    """Runtime status snapshot for a Watchable Virtual Desktop surface."""

    vd_id: str
    lane_id: str
    node_id: str
    surface_id: str
    status: str  # "ACTIVE" | "COMPLETED" | "ROLLED_BACK" | "FAILED"
    focus_stolen: bool
    fencing_token: int
    updated_at: float


@dataclass
class ChoreographyNode:
    """Single executable node inside a multi-app choreography DAG."""

    node_id: str
    lane_id: str
    surface: SurfaceSpec
    action: Callable[[ChoreographyContext], Any]
    depends_on: tuple[str, ...] = ()
    consumes_topics: tuple[str, ...] = ()
    produces_topic: str | None = None
    target_lanes: tuple[str, ...] = ()
    reversibility: ReversibilityClass = ReversibilityClass.REVERSIBLE_LOCAL_UI
    rollback: Callable[[CheckpointSnapshot, BaseException | None], Any] | None = None
    timeout_s: float = 30.0
    lease_ttl_sec: float = 30.0
    element_query: str | None = None
    element_role_tag: str = ""
    element_attrs: str = ""
    element_visible_text: str = ""
    pre_visual_assertion: VisualAssertionSpec | None = None
    post_visual_assertion: VisualAssertionSpec | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.node_id, str) or not self.node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        if not isinstance(self.lane_id, str) or not self.lane_id.strip():
            raise ValueError("lane_id must be a non-empty string")
        if not callable(self.action):
            raise TypeError(f"action for node {self.node_id!r} must be callable")
        if self.rollback is not None and not callable(self.rollback):
            raise TypeError(f"rollback for node {self.node_id!r} must be callable")
        if isinstance(self.timeout_s, bool) or float(self.timeout_s) <= 0.0:
            raise ValueError(f"timeout_s must be > 0, got {self.timeout_s!r}")
        if isinstance(self.lease_ttl_sec, bool) or float(self.lease_ttl_sec) <= 0.0:
            raise ValueError(
                f"lease_ttl_sec must be > 0, got {self.lease_ttl_sec!r}"
            )
        self.depends_on = tuple(str(dep) for dep in self.depends_on)
        self.consumes_topics = tuple(str(topic) for topic in self.consumes_topics)
        self.target_lanes = tuple(str(lane) for lane in self.target_lanes)
        self.timeout_s = float(self.timeout_s)
        self.lease_ttl_sec = float(self.lease_ttl_sec)


class ChoreographyGraph:
    """Validated DAG describing multi-app nodes, dependencies, and lane handoffs."""

    def __init__(self) -> None:
        self._nodes: dict[str, ChoreographyNode] = {}

    def add_node(self, node: ChoreographyNode) -> ChoreographyGraph:
        """Add *node* to the graph fluently, rejecting duplicate node IDs."""
        if node.node_id in self._nodes:
            raise ValueError(f"Duplicate node_id: {node.node_id!r}")
        self._nodes[node.node_id] = node
        return self

    @property
    def nodes(self) -> dict[str, ChoreographyNode]:
        """Return a shallow copy of the graph node mapping."""
        return dict(self._nodes)

    def get_node(self, node_id: str) -> ChoreographyNode:
        """Return the node registered under *node_id* or raise ``KeyError``."""
        return self._nodes[node_id]

    def dependents_of(self, node_id: str) -> tuple[str, ...]:
        """Return sorted direct dependent node IDs for *node_id*."""
        return tuple(
            sorted(
                candidate_id
                for candidate_id, candidate in self._nodes.items()
                if node_id in candidate.depends_on
            )
        )

    def _validate_structure_and_topo(self) -> list[str]:
        in_degree: dict[str, int] = {}
        dependents: dict[str, list[str]] = {nid: [] for nid in self._nodes}

        for nid, node in self._nodes.items():
            seen_deps: set[str] = set()
            for dep in node.depends_on:
                if dep == nid:
                    _emit_graph_validate(
                        "choreography_graph_topo_validation", f"cycle_error:self_dependency:{nid}",
                        f"graph_validate:self_dep:{nid}", False,
                        {"node_id": nid, "error_type": "ChoreographyCycleError"},
                    )
                    raise ChoreographyCycleError(
                        f"Node {nid!r} cannot depend on itself",
                        details={"node_id": nid},
                    )
                if dep not in self._nodes:
                    _emit_graph_validate(
                        "choreography_graph_topo_validation", f"cycle_error:missing_dependency:{nid}:{dep}",
                        f"graph_validate:missing_dep:{nid}:{dep}", False,
                        {"node_id": nid, "missing_dependency": dep, "error_type": "ChoreographyCycleError"},
                    )
                    raise ChoreographyCycleError(
                        f"Node {nid!r} depends on missing node {dep!r}",
                        details={"node_id": nid, "missing_dependency": dep},
                    )
                if dep in seen_deps:
                    continue
                seen_deps.add(dep)
                dependents[dep].append(nid)
            in_degree[nid] = len(seen_deps)

        ready: list[str] = sorted(
            nid for nid, deg in in_degree.items() if deg == 0
        )
        heapq.heapify(ready)
        order: list[str] = []

        while ready:
            current = heapq.heappop(ready)
            order.append(current)
            for child in dependents[current]:
                in_degree[child] -= 1
                if in_degree[child] == 0:
                    heapq.heappush(ready, child)

        if len(order) != len(self._nodes):
            cycle_nodes = sorted(
                nid for nid, deg in in_degree.items() if deg > 0
            )
            _emit_graph_validate(
                "choreography_graph_topo_validation", f"cycle_error:{len(cycle_nodes)}_nodes",
                f"graph_validate:cycle:{len(cycle_nodes)}", False,
                {"cycle_nodes": cycle_nodes, "error_type": "ChoreographyCycleError"},
            )
            raise ChoreographyCycleError(
                f"Cycle detected in choreography graph involving: {cycle_nodes}",
                details={"cycle_nodes": cycle_nodes},
            )
        return order

    def validate(self, *, allow_irreversible: bool = False) -> list[str]:
        """Validate acyclicity and reversibility policy; return deterministic topo order."""
        order = self._validate_structure_and_topo()
        if not allow_irreversible:
            irreversible = sorted(
                nid
                for nid, node in self._nodes.items()
                if node.reversibility == ReversibilityClass.IRREVERSIBLE_EXTERNAL
            )
            if irreversible:
                _emit_graph_validate(
                    "choreography_graph_reversibility_gate", f"irreversible_rejected:{len(irreversible)}_nodes",
                    f"graph_validate:irreversible:{len(irreversible)}", False,
                    {"irreversible_nodes": irreversible, "allow_irreversible": allow_irreversible, "error_type": "IrreversibleActionError"},
                )
                raise IrreversibleActionError(
                    "Graph contains IRREVERSIBLE_EXTERNAL nodes without "
                    f"allow_irreversible=True: {irreversible}",
                    details={"irreversible_nodes": irreversible},
                )
        _emit_graph_validate(
            "choreography_graph_validation", f"validated_topo:{len(order)}_nodes",
            f"graph_validate:ok:{len(order)}", True,
            {"node_count": len(order), "allow_irreversible": allow_irreversible},
        )
        return order

    def topological_waves(self) -> list[list[str]]:
        """Return deterministic parallel execution waves after validating acyclicity."""
        self._validate_structure_and_topo()
        remaining_deps: dict[str, set[str]] = {
            nid: set(node.depends_on) for nid, node in self._nodes.items()
        }
        waves: list[list[str]] = []
        while remaining_deps:
            ready = sorted(
                nid for nid, deps in remaining_deps.items() if not deps
            )
            if not ready:
                raise ChoreographyCycleError(
                    "Cycle detected while computing topological waves"
                )
            waves.append(ready)
            ready_set = set(ready)
            for nid in ready:
                remaining_deps.pop(nid, None)
            for deps in remaining_deps.values():
                deps.difference_update(ready_set)
        return waves


@dataclass(frozen=True)
class NodeExecutionResult:
    """Per-node execution outcome recorded in a ChoreographyRunReport."""

    node_id: str
    lane_id: str
    surface_kind: str
    surface_id: str
    status: str  # "COMPLETED" | "FAILED" | "TIMED_OUT" | "ROLLED_BACK" | "SKIPPED_UPSTREAM_FAILED"
    output: Any = None
    error_type: str | None = None
    error_message: str | None = None
    fencing_token: int = 0
    checkpoint_id: str = ""
    rolled_back: bool = False
    duration_ms: float = 0.0
    published_artifact_id: str | None = None


@dataclass(frozen=True)
class ChoreographyRunReport:
    """Aggregated telemetry, checkpoints, and rollback outcomes for one run."""

    run_id: str
    status: str  # "COMMITTED" | "PARTIAL_ROLLBACK" | "ROLLED_BACK" | "FAILED"
    node_results: dict[str, NodeExecutionResult]
    checkpoints: tuple[CheckpointSnapshot, ...]
    rolled_back_nodes: tuple[str, ...]
    isolated_sibling_nodes: tuple[str, ...]
    watchable_vd_telemetry: tuple[WatchableVDTelemetry, ...]
    focus_collision_count: int
    clipboard_collision_count: int
    peak_concurrent_slots: int
    peak_concurrent_desktops: int
    peak_concurrent_browser_groups: int
    semantic_element_reuses: int
    handoff_events_delivered: int
    honesty_label: str = "unit_verified"
    visual_assertion_receipts: tuple[VisualAssertionReceipt, ...] = ()
    rollback_receipts: tuple[RollbackReceipt, ...] = ()


@dataclass
class _RunState:
    """Mutable per-run state guarded by an internal lock."""

    run_id: str
    lock: threading.Lock = field(default_factory=threading.Lock)
    active_surface_keys: set[str] = field(default_factory=set)
    active_slots: int = 0
    active_desktops: int = 0
    active_browser_groups: int = 0
    peak_concurrent_slots: int = 0
    peak_concurrent_desktops: int = 0
    peak_concurrent_browser_groups: int = 0
    active_clipboard_holders: int = 0
    focus_collision_count: int = 0
    clipboard_collision_count: int = 0
    semantic_element_reuses: int = 0
    handoff_events_delivered: int = 0
    same_lane_artifacts: dict[tuple[str, str], ChoreographyArtifact] = field(
        default_factory=dict
    )
    checkpoints_by_id: dict[str, CheckpointSnapshot] = field(default_factory=dict)
    checkpoint_state_maps: dict[str, dict[str, Any]] = field(default_factory=dict)
    uncommitted_order: list[str] = field(default_factory=list)
    lane_uncommitted: dict[str, list[str]] = field(default_factory=dict)
    node_by_checkpoint: dict[str, ChoreographyNode] = field(default_factory=dict)
    checkpoint_id_by_node: dict[str, str] = field(default_factory=dict)
    rolled_back_node_ids: list[str] = field(default_factory=list)
    watchable_vd_by_node: dict[str, WatchableVDTelemetry] = field(default_factory=dict)
    watchable_vd_events: list[WatchableVDTelemetry] = field(default_factory=list)
    node_results: dict[str, NodeExecutionResult] = field(default_factory=dict)
    abort_event: threading.Event = field(default_factory=threading.Event)
    kill_switch_exc: KillSwitchError | None = None
    visual_assertion_failed: bool = False
    visual_assertion_receipts: list[VisualAssertionReceipt] = field(default_factory=list)
    rollback_receipts: list[RollbackReceipt] = field(default_factory=list)


def _normalize_surface_key(surface_kind: str, surface_id: str) -> str:
    stripped = surface_id.strip()
    if surface_kind == SURFACE_DESKTOP_HDESK:
        return f"{SURFACE_DESKTOP_HDESK}:{stripped.lower().removeprefix('hdesk://')}"
    return f"{surface_kind}:{stripped}"


def _verify_artifact_digest(artifact: ChoreographyArtifact) -> None:
    canonical = json.dumps(
        artifact.payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    expected = hashlib.sha256(canonical).hexdigest()
    if not hmac.compare_digest(expected, str(artifact.content_sha256)):
        raise ChoreographyError(
            f"Artifact {artifact.artifact_id!r} failed content_sha256 verification",
            code="artifact_integrity_error",
            details={
                "artifact_id": artifact.artifact_id,
                "topic": artifact.topic,
            },
        )


def _compute_transitive_dependents(
    start_node_id: str,
    dependents_map: Mapping[str, Sequence[str]],
) -> set[str]:
    visited: set[str] = set()
    queue: deque[str] = deque(dependents_map.get(start_node_id, ()))
    while queue:
        current = queue.popleft()
        if current in visited:
            continue
        visited.add(current)
        for child in dependents_map.get(current, ()):
            if child not in visited:
                queue.append(child)
    return visited


class ChoreographyContext:
    """Execution context injected into each ChoreographyNode action."""

    def __init__(
        self,
        *,
        run_id: str,
        node: ChoreographyNode,
        surface_lease: SurfaceSlotLease,
        clipboard_lease: ClipboardLease | None,
        bus: StigmergicBusBridge,
        element_store: ElementStore,
        pool_scheduler: PoolScheduler,
        upstream_artifacts: dict[str, ChoreographyArtifact],
        checkpoint: CheckpointSnapshot,
        run_state: _RunState,
    ) -> None:
        self.run_id = run_id
        self._node = node
        self.node_id = node.node_id
        self.lane_id = node.lane_id
        self.surface_lease = surface_lease
        self.clipboard_lease = clipboard_lease
        self.bus = bus
        self.element_store = element_store
        self._pool_scheduler = pool_scheduler
        self.upstream_artifacts = upstream_artifacts
        self.checkpoint = checkpoint
        self._run_state = run_state
        self._published_topics: set[str] = set()
        self._last_published_artifact_id: str | None = None

    def record_state(self, key: str, value: Any) -> None:
        """Thread-safely record mutable state into the active node checkpoint."""
        with self._run_state.lock:
            state_map = self._run_state.checkpoint_state_maps.setdefault(
                self.checkpoint.checkpoint_id,
                {},
            )
            state_map[str(key)] = value
            updated = replace(
                self._run_state.checkpoints_by_id[self.checkpoint.checkpoint_id],
                state_snapshot=dict(state_map),
            )
            self._run_state.checkpoints_by_id[self.checkpoint.checkpoint_id] = updated
            self.checkpoint = updated

    def publish_artifact(
        self,
        topic: str,
        payload: Mapping[str, Any],
        *,
        target_lanes: Sequence[str] = (),
        verified: bool = True,
        ttl_s: float | None = 300.0,
    ) -> ChoreographyArtifact:
        """Publish a verified artifact on the stigmergic bus and record run cache."""
        targets = tuple(target_lanes) if target_lanes else self._node.target_lanes
        artifact = self.bus.publish_choreography_artifact(
            self.run_id,
            topic,
            payload,
            source_lane=self.lane_id,
            source_surface=self.surface_lease.surface_kind,
            target_lanes=targets,
            verified=verified,
            fencing_token=self.surface_lease.fencing_token,
            ttl_s=ttl_s,
        )
        with self._run_state.lock:
            self._run_state.same_lane_artifacts[(self.lane_id, artifact.topic)] = (
                artifact
            )
        self._published_topics.add(artifact.topic)
        self._last_published_artifact_id = artifact.artifact_id
        return artifact

    def wait_for_artifact(
        self,
        topic: str,
        *,
        timeout_s: float = 5.0,
    ) -> ChoreographyWakeEvent | None:
        """Wait event-driven for *topic*, verify SHA-256, and record handoff."""
        event = self.bus.wait_for_lane_wakeup(
            self.lane_id,
            topic=topic,
            run_id=self.run_id,
            timeout_s=0.0,
        )
        if event is not None:
            if event.artifact is not None:
                _verify_artifact_digest(event.artifact)
                self.upstream_artifacts[topic] = event.artifact
            with self._run_state.lock:
                self._run_state.handoff_events_delivered += 1
            return event

        # Fast-path same-lane cache when the producer was in this exact lane.
        with self._run_state.lock:
            cached = self._run_state.same_lane_artifacts.get((self.lane_id, topic))
        if cached is not None and cached.source_lane == self.lane_id:
            _verify_artifact_digest(cached)
            self.upstream_artifacts[topic] = cached
            with self._run_state.lock:
                self._run_state.handoff_events_delivered += 1
            return ChoreographyWakeEvent(
                event_id=f"cache-{uuid.uuid4().hex[:12]}",
                run_id=self.run_id,
                topic=topic,
                artifact=cached,
                pheromone_kind="attract",
                target_lane=self.lane_id,
                reason=f"same_lane_artifact:{cached.artifact_id}",
                woke_at=time.time(),
                llm_tokens_used=0,
            )

        event = self.bus.wait_for_lane_wakeup(
            self.lane_id,
            topic=topic,
            run_id=self.run_id,
            timeout_s=timeout_s,
        )
        if event is not None:
            if event.artifact is not None:
                _verify_artifact_digest(event.artifact)
                self.upstream_artifacts[topic] = event.artifact
            with self._run_state.lock:
                self._run_state.handoff_events_delivered += 1
            return event
        return None

    def resolve_shared_element(
        self,
        query: str = "",
        *,
        role_tag: str = "",
        attrs: str = "",
        visible_text: str = "",
        app_family: str | None = None,
        min_decayed_confidence: float = 0.50,
        now: float | None = None,
    ) -> SharedElementAnchor | None:
        """Resolve a cross-app shared element anchor and increment reuse count."""
        effective_query = query or (self._node.element_query or "")
        effective_role_tag = role_tag or self._node.element_role_tag
        effective_attrs = attrs or self._node.element_attrs
        effective_visible_text = visible_text or self._node.element_visible_text
        effective_family = (
            app_family
            if app_family is not None
            else (self._node.surface.app_family or None)
        )

        anchors = self.element_store.lookup_shared_anchor(
            query=effective_query or None,
            role_tag=effective_role_tag,
            attrs=effective_attrs,
            visible_text=effective_visible_text,
            app_family=effective_family,
            requesting_app_origin=self._node.surface.app_origin,
            min_decayed_confidence=min_decayed_confidence,
            now=now,
            limit=1,
        )
        if not anchors:
            return None
        anchor = anchors[0]
        new_count = self.element_store.record_shared_reuse(
            anchor.record.app_origin,
            anchor.record.route_pattern,
            anchor.record.element_key,
            now=now,
        )
        with self._run_state.lock:
            self._run_state.semantic_element_reuses += 1
        return replace(anchor, shared_reuse_count=new_count)

    def register_verified_element(
        self,
        element_key: str,
        *,
        role_tag: str,
        attrs: str = "",
        visible_text: str = "",
        bbox: Any | None = None,
        viewport_hash: str = "vp-default",
        locator: Any | None = None,
        app_family: str | None = None,
        base_confidence: float = 1.0,
    ) -> ElementRecord:
        """Register or refresh a verified UI element with its semantic fingerprint."""
        effective_family = (
            app_family if app_family is not None else self._node.surface.app_family
        )
        fingerprint = compute_semantic_fingerprint(
            role_tag,
            attrs,
            visible_text,
            app_family=effective_family,
        )
        return self.element_store.upsert(
            self._node.surface.app_origin,
            self._node.surface.route_pattern,
            element_key,
            role_tag=role_tag,
            attrs=attrs,
            visible_text=visible_text,
            bbox=bbox,
            viewport_hash=viewport_hash,
            locator=locator,
            app_family=effective_family,
            semantic_fingerprint=fingerprint,
            base_confidence=base_confidence,
        )

    @contextmanager
    def clipboard_guard(
        self,
        ttl_sec: float = 5.0,
        wait_timeout_sec: float = 5.0,
    ) -> Iterator[ClipboardLease]:
        """Acquire exclusive clipboard lease re-entrantly with collision checking."""
        if self.clipboard_lease is not None:
            yield self.clipboard_lease
            return

        lease = self._pool_scheduler.acquire_clipboard_lease(
            self.node_id,
            self.surface_lease.surface_id,
            lease_ttl_sec=ttl_sec,
            wait_timeout_sec=wait_timeout_sec,
        )
        with self._run_state.lock:
            self._run_state.active_clipboard_holders += 1
            if self._run_state.active_clipboard_holders > 1:
                self._run_state.clipboard_collision_count += 1
                self._run_state.active_clipboard_holders = max(
                    0, self._run_state.active_clipboard_holders - 1
                )
                collision = True
            else:
                collision = False
        if collision:
            self._pool_scheduler.release_clipboard_lease(lease)
            raise ChoreographyCollisionError(
                "Concurrent clipboard ownership detected",
                code="clipboard_collision",
                details={
                    "node_id": self.node_id,
                    "surface_id": self.surface_lease.surface_id,
                },
            )
        try:
            yield lease
        finally:
            with self._run_state.lock:
                self._run_state.active_clipboard_holders = max(
                    0, self._run_state.active_clipboard_holders - 1
                )
            self._pool_scheduler.release_clipboard_lease(lease)


class SwarmChoreographer:
    """Event-driven parallel DAG choreographer across isolated desktop/browser surfaces."""

    def __init__(
        self,
        pool_scheduler: PoolScheduler,
        element_store: ElementStore,
        bus_bridge: StigmergicBusBridge,
        *,
        max_workers: int | None = None,
        isolate_lane_failures: bool = True,
        honesty_label: str = "unit_verified",
        frame_provider: Callable[[ChoreographyContext], bytes | None] | None = None,
        jev_ask_pack: Callable[..., Any] | None = None,
    ) -> None:
        if max_workers is not None and (
            isinstance(max_workers, bool)
            or not isinstance(max_workers, int)
            or max_workers < 1
        ):
            raise ValueError(
                f"max_workers must be None or >= 1, got {max_workers!r}"
            )
        if frame_provider is not None and not callable(frame_provider):
            raise TypeError("frame_provider must be callable or None")
        if jev_ask_pack is not None and not callable(jev_ask_pack):
            raise TypeError("jev_ask_pack must be callable or None")
        self._pool_scheduler = pool_scheduler
        self._element_store = element_store
        self._bus_bridge = bus_bridge
        self._max_workers: int | None = (
            int(max_workers) if max_workers is not None else None
        )
        self._isolate_lane_failures = bool(isolate_lane_failures)
        self._honesty_label = str(honesty_label)
        self._frame_provider = frame_provider
        self._jev_ask_pack = jev_ask_pack

    @staticmethod
    def _extract_noul_score(answer: Any, question_id: str = "visual_ok") -> float | None:
        if isinstance(answer, bool):
            return 1.0 if answer else 0.0
        if isinstance(answer, (int, float)):
            return float(answer)
        if isinstance(answer, Mapping):
            raw = answer.get(question_id)
            if raw is None and len(answer) == 1:
                raw = next(iter(answer.values()))
            if isinstance(raw, bool):
                return 1.0 if raw else 0.0
            if isinstance(raw, (int, float)):
                return float(raw)
            if isinstance(raw, Mapping):
                for key in ("noul", "score", "probability", "value"):
                    val = raw.get(key)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        return float(val)
        return None

    def _fail_visual_assertion(
        self,
        run_state: _RunState,
        receipt: VisualAssertionReceipt,
        detect_start_mono: float,
    ) -> VisualAssertionError:
        """Trip run abort_event immediately and raise VisualAssertionError."""
        run_state.abort_event.set()
        abort_ms = (time.monotonic() - detect_start_mono) * 1000.0
        with run_state.lock:
            run_state.visual_assertion_failed = True
        final_receipt = replace(
            receipt,
            passed=False,
            abort_latency_ms=abort_ms,
        )
        with run_state.lock:
            run_state.visual_assertion_receipts.append(final_receipt)
        _emit_swarm_decision_effect(
            action="visual_assertion",
            consumer_id="fractalpus.ghost_hands.swarm_choreographer._execute_node",
            activation_mechanism="visual_assertion_fail_fast",
            before=f"{receipt.node_id}:{receipt.phase}:checking",
            after=f"{receipt.node_id}:{receipt.phase}:failed",
            receipt_id=f"{receipt.node_id}:{receipt.phase}",
            effective=False,
            detail={
                "check_mode": receipt.check_mode,
                "failure_reason": receipt.failure_reason,
            },
        )
        return VisualAssertionError(
            f"Visual {receipt.phase}-assertion failed for node {receipt.node_id!r}: "
            f"{receipt.failure_reason}",
            details={
                "node_id": receipt.node_id,
                "lane_id": receipt.lane_id,
                "phase": receipt.phase,
                "check_mode": receipt.check_mode,
                "failure_reason": receipt.failure_reason,
                "observed_dhash": receipt.observed_dhash,
                "expected_dhash": receipt.expected_dhash,
                "dhash_distance": receipt.dhash_distance,
                "matched_forbidden_dhash": receipt.matched_forbidden_dhash,
                "abort_latency_ms": abort_ms,
                "jev_call_id": receipt.jev_call_id,
                "jev_status": receipt.jev_status,
            },
        )

    def _evaluate_visual_assertion(
        self,
        *,
        run_state: _RunState,
        node: ChoreographyNode,
        ctx: ChoreographyContext,
        spec: VisualAssertionSpec,
        phase: str,
    ) -> VisualAssertionReceipt:
        """Evaluate a visual pre- or post-condition assertion fail-fast."""
        receipt = evaluate_visual_assertion_spec(
            spec,
            node_id=node.node_id,
            lane_id=node.lane_id,
            phase=phase,
            capture_arg=ctx,
            frame_provider=self._frame_provider,
            jev_ask_pack=self._jev_ask_pack,
            enable_jev=True,
            on_fail=lambda r, t0: self._fail_visual_assertion(run_state, r, t0),
        )
        with run_state.lock:
            run_state.visual_assertion_receipts.append(receipt)
        detail: dict[str, Any] = {"check_mode": receipt.check_mode}
        if receipt.jev_status is not None:
            detail["jev_status"] = receipt.jev_status
        _emit_swarm_decision_effect(
            action="visual_assertion",
            consumer_id="fractalpus.ghost_hands.swarm_choreographer._execute_node",
            activation_mechanism="visual_assertion_evaluation",
            before=f"{receipt.node_id}:{receipt.phase}:checking",
            after=f"{receipt.node_id}:{receipt.phase}:passed:{receipt.check_mode}",
            receipt_id=f"{receipt.node_id}:{receipt.phase}",
            effective=True,
            crash_count=1 if (receipt.check_mode == "jev_fallback" and receipt.jev_status == "unavailable") else None,
            detail=detail,
        )
        return receipt

    def _unwind_checkpoint(
        self,
        run_state: _RunState,
        checkpoint_id: str,
        exc: BaseException | None,
        *,
        mark_prior_result_rolled_back: bool,
    ) -> bool:
        with run_state.lock:
            snapshot = run_state.checkpoints_by_id.get(checkpoint_id)
            node = run_state.node_by_checkpoint.get(checkpoint_id)
            if snapshot is None or node is None:
                return False
            if snapshot.status in ("ROLLED_BACK", "ROLLBACK_FAILED", "COMMITTED"):
                return snapshot.status == "ROLLED_BACK"
            state_copy = dict(run_state.checkpoint_state_maps.get(checkpoint_id, {}))
            snapshot_for_hook = replace(snapshot, state_snapshot=state_copy)

        rb_start = time.monotonic()
        rollback_failed = False
        rollback_error_type: str | None = None
        if node.rollback is not None:
            try:
                node.rollback(snapshot_for_hook, exc)
            except Exception as rb_exc:
                rollback_failed = True
                rollback_error_type = type(rb_exc).__name__

        new_status = "ROLLBACK_FAILED" if rollback_failed else "ROLLED_BACK"
        now = time.time()
        rb_duration_ms = (time.monotonic() - rb_start) * 1000.0
        rb_receipt = RollbackReceipt(
            node_id=node.node_id,
            lane_id=node.lane_id,
            checkpoint_id=checkpoint_id,
            status=new_status,
            rollback_registered=node.rollback is not None,
            reason=f"{type(exc).__name__}: {exc}" if exc is not None else "rollback",
            error_type=rollback_error_type,
            duration_ms=rb_duration_ms,
            completed_at=now,
        )
        with run_state.lock:
            updated_cp = replace(
                run_state.checkpoints_by_id[checkpoint_id],
                state_snapshot=state_copy,
                status=new_status,
            )
            run_state.checkpoints_by_id[checkpoint_id] = updated_cp
            run_state.rollback_receipts.append(rb_receipt)
            if checkpoint_id in run_state.uncommitted_order:
                run_state.uncommitted_order.remove(checkpoint_id)
            lane_stack = run_state.lane_uncommitted.get(node.lane_id)
            if lane_stack and checkpoint_id in lane_stack:
                lane_stack.remove(checkpoint_id)
            if node.node_id not in run_state.rolled_back_node_ids:
                run_state.rolled_back_node_ids.append(node.node_id)

            if mark_prior_result_rolled_back:
                existing_res = run_state.node_results.get(node.node_id)
                if existing_res is not None and existing_res.status == "COMPLETED":
                    run_state.node_results[node.node_id] = replace(
                        existing_res,
                        status="ROLLED_BACK",
                        rolled_back=True,
                    )

            vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
            if vd_entry is not None:
                target_vd_status = "FAILED" if rollback_failed else "ROLLED_BACK"
                if vd_entry.status != target_vd_status:
                    updated_vd = replace(
                        vd_entry,
                        status=target_vd_status,
                        updated_at=now,
                    )
                    run_state.watchable_vd_by_node[node.node_id] = updated_vd
                    run_state.watchable_vd_events.append(updated_vd)
        return not rollback_failed

    def _unwind_lane_lifo(
        self,
        run_state: _RunState,
        lane_id: str,
        exc: BaseException | None,
        *,
        exclude_checkpoint_id: str | None = None,
    ) -> None:
        while True:
            with run_state.lock:
                stack = run_state.lane_uncommitted.get(lane_id, [])
                if not stack:
                    return
                cp_id = stack.pop()
                if cp_id in run_state.uncommitted_order:
                    run_state.uncommitted_order.remove(cp_id)
            is_prior = cp_id != exclude_checkpoint_id
            self._unwind_checkpoint(
                run_state,
                cp_id,
                exc,
                mark_prior_result_rolled_back=is_prior,
            )

    def _unwind_all_lifo(
        self,
        run_state: _RunState,
        exc: BaseException | None,
        *,
        only_completed_results: bool = True,
    ) -> None:
        while True:
            with run_state.lock:
                if not run_state.uncommitted_order:
                    return
                cp_id = run_state.uncommitted_order.pop()
                node = run_state.node_by_checkpoint.get(cp_id)
                if node is not None:
                    lane_stack = run_state.lane_uncommitted.get(node.lane_id)
                    if lane_stack and cp_id in lane_stack:
                        lane_stack.remove(cp_id)
                mark_prior = True
                if only_completed_results and node is not None:
                    res = run_state.node_results.get(node.node_id)
                    mark_prior = res is not None and res.status == "COMPLETED"
            self._unwind_checkpoint(
                run_state,
                cp_id,
                exc,
                mark_prior_result_rolled_back=mark_prior,
            )

    def _record_vd_and_hazard(
        self,
        run_state: _RunState,
        node: ChoreographyNode,
        checkpoint_id: str,
        hazard_reason: str,
    ) -> bool:
        with run_state.lock:
            cp_after = run_state.checkpoints_by_id.get(checkpoint_id) if checkpoint_id else None
            rolled_back_self = bool(cp_after is not None and cp_after.status == "ROLLED_BACK")
            vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
            if vd_entry is not None:
                target_vd_status = "ROLLED_BACK" if rolled_back_self else "FAILED"
                if vd_entry.status != target_vd_status:
                    updated_vd = replace(vd_entry, status=target_vd_status, updated_at=time.time())
                    run_state.watchable_vd_by_node[node.node_id] = updated_vd
                    run_state.watchable_vd_events.append(updated_vd)
        try:
            self._bus_bridge.deposit_choreography_hazard(
                run_state.run_id,
                node.produces_topic or f"node.{node.node_id}",
                source_lane=node.lane_id,
                reason=hazard_reason,
                target_lanes=node.target_lanes,
            )
        except (OSError, TimeoutError):
            pass
        return rolled_back_self

    @staticmethod
    def _finish_node(
        run_state: _RunState,
        node: ChoreographyNode,
        *,
        status: str,
        start_mono: float,
        before: str,
        after: str,
        effective: bool,
        surface_id: str,
        output: Any = None,
        error_type: str | None = None,
        error_message: str | None = None,
        fencing_token: int = 0,
        checkpoint_id: str = "",
        rolled_back: bool = False,
        published_artifact_id: str | None = None,
        crash_count: int | None = None,
    ) -> NodeExecutionResult:
        detail: dict[str, Any] = {"node_id": node.node_id, "lane_id": node.lane_id, "status": status}
        if error_type is not None:
            detail["error_type"] = error_type
        _emit_swarm_decision_effect(
            action="node_execute",
            consumer_id="fractalpus.ghost_hands.swarm_choreographer.execute_graph",
            activation_mechanism="choreography_node_execution",
            before=before,
            after=after,
            receipt_id=f"{run_state.run_id}:{node.node_id}",
            effective=effective,
            crash_count=crash_count,
            detail=detail,
        )
        return NodeExecutionResult(
            node_id=node.node_id,
            lane_id=node.lane_id,
            surface_kind=node.surface.surface_kind,
            surface_id=surface_id,
            status=status,
            output=output,
            error_type=error_type,
            error_message=error_message,
            fencing_token=fencing_token,
            checkpoint_id=checkpoint_id,
            rolled_back=rolled_back,
            duration_ms=(time.monotonic() - start_mono) * 1000.0,
            published_artifact_id=published_artifact_id,
        )

    def _execute_node(
        self,
        node: ChoreographyNode,
        run_state: _RunState,
        *,
        atomic_all_or_nothing: bool,
    ) -> NodeExecutionResult:
        start_mono = time.monotonic()
        surface_lease: SurfaceSlotLease | None = None
        clipboard_lease: ClipboardLease | None = None
        surface_key_registered = False
        clipboard_holder_registered = False
        desktop_counted = False
        browser_counted = False
        checkpoint_id = ""
        fencing_token = 0
        published_artifact_id: str | None = None
        surface_key = _normalize_surface_key(
            node.surface.surface_kind,
            node.surface.surface_id,
        )

        try:
            if run_state.abort_event.is_set():
                return self._finish_node(
                    run_state, node,
                    status="SKIPPED_UPSTREAM_FAILED", start_mono=start_mono,
                    before=f"{node.node_id}:pending", after=f"{node.node_id}:SKIPPED_UPSTREAM_FAILED",
                    effective=False, surface_id=node.surface.surface_id,
                )

            surface_lease = self._pool_scheduler.acquire_surface_lease(
                node.node_id,
                node.surface.app_origin,
                node.surface.surface_kind,
                node.surface.surface_id,
                lease_ttl_sec=node.lease_ttl_sec,
                wait_timeout_sec=node.timeout_s,
                allow_foreground_steal=node.surface.allow_foreground_steal,
                watchable_vd_id=node.surface.watchable_vd_id,
                tab_group_id=node.surface.tab_group_id,
            )
            fencing_token = surface_lease.fencing_token

            with run_state.lock:
                if not surface_lease.focus_isolated:
                    run_state.focus_collision_count += 1
                if surface_key in run_state.active_surface_keys:
                    run_state.focus_collision_count += 1
                    collision = True
                else:
                    collision = False
                    run_state.active_surface_keys.add(surface_key)
                    surface_key_registered = True
                    run_state.active_slots += 1
                    if run_state.active_slots > run_state.peak_concurrent_slots:
                        run_state.peak_concurrent_slots = run_state.active_slots
                    if node.surface.surface_kind in (
                        SURFACE_DESKTOP_HDESK,
                        SURFACE_DESKTOP_WATCHABLE_VD,
                    ):
                        run_state.active_desktops += 1
                        desktop_counted = True
                        if (
                            run_state.active_desktops
                            > run_state.peak_concurrent_desktops
                        ):
                            run_state.peak_concurrent_desktops = (
                                run_state.active_desktops
                            )
                    elif node.surface.surface_kind == SURFACE_BROWSER_TAB_GROUP:
                        run_state.active_browser_groups += 1
                        browser_counted = True
                        if (
                            run_state.active_browser_groups
                            > run_state.peak_concurrent_browser_groups
                        ):
                            run_state.peak_concurrent_browser_groups = (
                                run_state.active_browser_groups
                            )
            if collision:
                raise ChoreographyCollisionError(
                    f"Concurrent active lease on surface {surface_key!r}",
                    code="surface_collision",
                    details={"node_id": node.node_id, "surface_key": surface_key},
                )

            if node.surface.needs_clipboard:
                clipboard_lease = self._pool_scheduler.acquire_clipboard_lease(
                    node.node_id,
                    surface_lease.surface_id,
                    lease_ttl_sec=min(node.lease_ttl_sec, 30.0),
                    wait_timeout_sec=node.timeout_s,
                )
                with run_state.lock:
                    run_state.active_clipboard_holders += 1
                    if run_state.active_clipboard_holders > 1:
                        run_state.clipboard_collision_count += 1
                        run_state.active_clipboard_holders = max(
                            0, run_state.active_clipboard_holders - 1
                        )
                        clip_collision = True
                    else:
                        clip_collision = False
                        clipboard_holder_registered = True
                if clip_collision:
                    raise ChoreographyCollisionError(
                        "Concurrent clipboard lease holder detected",
                        code="clipboard_collision",
                        details={
                            "node_id": node.node_id,
                            "surface_id": surface_lease.surface_id,
                        },
                    )

            if node.surface.surface_kind == SURFACE_DESKTOP_WATCHABLE_VD:
                vd_id = (
                    surface_lease.watchable_vd_id
                    or node.surface.watchable_vd_id
                    or surface_lease.surface_id
                )
                telemetry = WatchableVDTelemetry(
                    vd_id=vd_id,
                    lane_id=node.lane_id,
                    node_id=node.node_id,
                    surface_id=surface_lease.surface_id,
                    status="ACTIVE",
                    focus_stolen=not surface_lease.focus_isolated,
                    fencing_token=fencing_token,
                    updated_at=time.time(),
                )
                with run_state.lock:
                    run_state.watchable_vd_by_node[node.node_id] = telemetry
                    run_state.watchable_vd_events.append(telemetry)

            deadline = start_mono + node.timeout_s
            upstream_artifacts: dict[str, ChoreographyArtifact] = {}
            for topic in node.consumes_topics:
                if topic in upstream_artifacts:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise ChoreographyTimeoutError(
                        f"Node {node.node_id!r} timed out waiting for topic {topic!r}",
                        code="choreography_timeout",
                        details={"node_id": node.node_id, "topic": topic},
                    )
                event = self._bus_bridge.wait_for_lane_wakeup(
                    node.lane_id,
                    topic=topic,
                    run_id=run_state.run_id,
                    timeout_s=0.0,
                )
                if event is None:
                    with run_state.lock:
                        cached = run_state.same_lane_artifacts.get(
                            (node.lane_id, topic)
                        )
                    if cached is not None and cached.source_lane == node.lane_id:
                        _verify_artifact_digest(cached)
                        upstream_artifacts[topic] = cached
                        with run_state.lock:
                            run_state.handoff_events_delivered += 1
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        raise ChoreographyTimeoutError(
                            f"Node {node.node_id!r} timed out waiting for topic {topic!r}",
                            code="choreography_timeout",
                            details={"node_id": node.node_id, "topic": topic},
                        )
                    event = self._bus_bridge.wait_for_lane_wakeup(
                        node.lane_id,
                        topic=topic,
                        run_id=run_state.run_id,
                        timeout_s=remaining,
                    )
                if event is None:
                    raise ChoreographyTimeoutError(
                        f"Node {node.node_id!r} timed out waiting for topic {topic!r}",
                        code="choreography_timeout",
                        details={"node_id": node.node_id, "topic": topic},
                    )
                if event.pheromone_kind == "repel":
                    raise ChoreographyError(
                        f"Hazard received on topic {topic!r}: {event.reason}",
                        code="CHOREOGRAPHY_HAZARD",
                        details={
                            "node_id": node.node_id,
                            "topic": topic,
                            "reason": event.reason,
                        },
                    )
                if event.artifact is not None:
                    _verify_artifact_digest(event.artifact)
                    upstream_artifacts[topic] = event.artifact
                with run_state.lock:
                    run_state.handoff_events_delivered += 1

            checkpoint_id = f"cp-{uuid.uuid4().hex[:12]}"
            checkpoint = CheckpointSnapshot(
                checkpoint_id=checkpoint_id,
                run_id=run_state.run_id,
                node_id=node.node_id,
                lane_id=node.lane_id,
                surface_kind=node.surface.surface_kind,
                surface_id=surface_lease.surface_id,
                fencing_token=fencing_token,
                captured_at=time.time(),
                state_snapshot={},
                rollback_registered=node.rollback is not None,
                status="CAPTURED",
            )
            with run_state.lock:
                run_state.checkpoints_by_id[checkpoint_id] = checkpoint
                run_state.checkpoint_state_maps[checkpoint_id] = {}
                run_state.node_by_checkpoint[checkpoint_id] = node
                run_state.checkpoint_id_by_node[node.node_id] = checkpoint_id
                run_state.uncommitted_order.append(checkpoint_id)
                run_state.lane_uncommitted.setdefault(node.lane_id, []).append(
                    checkpoint_id
                )

            ctx = ChoreographyContext(
                run_id=run_state.run_id,
                node=node,
                surface_lease=surface_lease,
                clipboard_lease=clipboard_lease,
                bus=self._bus_bridge,
                element_store=self._element_store,
                pool_scheduler=self._pool_scheduler,
                upstream_artifacts=upstream_artifacts,
                checkpoint=checkpoint,
                run_state=run_state,
            )

            if node.pre_visual_assertion is not None:
                self._evaluate_visual_assertion(
                    run_state=run_state,
                    node=node,
                    ctx=ctx,
                    spec=node.pre_visual_assertion,
                    phase="pre",
                )

            remaining_action = deadline - time.monotonic()
            if remaining_action <= 0.0:
                raise ChoreographyTimeoutError(
                    f"Node {node.node_id!r} exceeded timeout_s={node.timeout_s}",
                    code="choreography_timeout",
                    details={"node_id": node.node_id},
                )

            done_event = threading.Event()
            output_box: list[Any] = []
            exc_box: list[BaseException] = []

            def _run_action() -> None:
                try:
                    output_box.append(node.action(ctx))
                except BaseException as action_exc:
                    exc_box.append(action_exc)
                finally:
                    done_event.set()

            action_thread = threading.Thread(
                target=_run_action,
                name=f"choreo-{node.node_id}",
                daemon=True,
            )
            action_thread.start()
            if not done_event.wait(timeout=remaining_action):
                raise ChoreographyTimeoutError(
                    f"Node {node.node_id!r} exceeded timeout_s={node.timeout_s}",
                    code="choreography_timeout",
                    details={"node_id": node.node_id, "timeout_s": node.timeout_s},
                )
            if exc_box:
                raise exc_box[0]

            if node.post_visual_assertion is not None:
                self._evaluate_visual_assertion(
                    run_state=run_state,
                    node=node,
                    ctx=ctx,
                    spec=node.post_visual_assertion,
                    phase="post",
                )

            output = output_box[0] if output_box else None
            if (
                node.produces_topic
                and isinstance(output, Mapping)
                and node.produces_topic not in ctx._published_topics
            ):
                auto_art = ctx.publish_artifact(
                    node.produces_topic,
                    output,
                    target_lanes=node.target_lanes,
                    verified=True,
                )
                published_artifact_id = auto_art.artifact_id
            else:
                published_artifact_id = ctx._last_published_artifact_id

            with run_state.lock:
                vd_entry = run_state.watchable_vd_by_node.get(node.node_id)
                if vd_entry is not None and vd_entry.status != "COMPLETED":
                    updated_vd = replace(
                        vd_entry,
                        status="COMPLETED",
                        updated_at=time.time(),
                    )
                    run_state.watchable_vd_by_node[node.node_id] = updated_vd
                    run_state.watchable_vd_events.append(updated_vd)

            return self._finish_node(
                run_state, node,
                status="COMPLETED", start_mono=start_mono,
                before=f"{node.node_id}:pending", after=f"{node.node_id}:COMPLETED",
                effective=True, surface_id=surface_lease.surface_id,
                output=output, fencing_token=fencing_token, checkpoint_id=checkpoint_id,
                rolled_back=False, published_artifact_id=published_artifact_id,
            )
        except KillSwitchError as exc:
            with run_state.lock:
                if run_state.kill_switch_exc is None:
                    run_state.kill_switch_exc = exc
                run_state.abort_event.set()
            if checkpoint_id:
                self._unwind_checkpoint(run_state, checkpoint_id, exc, mark_prior_result_rolled_back=False)
            return self._finish_node(
                run_state, node,
                status="FAILED", start_mono=start_mono,
                before=f"{node.node_id}:running", after=f"{node.node_id}:FAILED:KillSwitchError",
                effective=False, crash_count=1,
                surface_id=surface_lease.surface_id if surface_lease is not None else node.surface.surface_id,
                error_type=type(exc).__name__, error_message=str(exc),
                fencing_token=fencing_token, checkpoint_id=checkpoint_id, rolled_back=bool(checkpoint_id),
            )
        except VisualAssertionError as exc:
            run_state.abort_event.set()
            with run_state.lock:
                run_state.visual_assertion_failed = True
            self._unwind_all_lifo(run_state, exc, only_completed_results=False)
            rolled_back_self = self._record_vd_and_hazard(
                run_state, node, checkpoint_id, f"visual_assertion_failed:{node.node_id}",
            )
            node_status = "ROLLED_BACK" if rolled_back_self else "FAILED"
            return self._finish_node(
                run_state, node,
                status=node_status, start_mono=start_mono,
                before=f"{node.node_id}:running", after=f"{node.node_id}:{node_status}:VisualAssertionError",
                effective=False, crash_count=1,
                surface_id=surface_lease.surface_id if surface_lease is not None else node.surface.surface_id,
                error_type=type(exc).__name__, error_message=str(exc),
                fencing_token=fencing_token, checkpoint_id=checkpoint_id, rolled_back=rolled_back_self,
            )
        except BaseException as exc:
            node_status = "TIMED_OUT" if isinstance(exc, ChoreographyTimeoutError) else "FAILED"
            if atomic_all_or_nothing or not self._isolate_lane_failures:
                run_state.abort_event.set()
            self._unwind_lane_lifo(
                run_state, node.lane_id, exc,
                exclude_checkpoint_id=checkpoint_id if checkpoint_id else None,
            )
            rolled_back_self = self._record_vd_and_hazard(
                run_state, node, checkpoint_id, f"node_failed:{node.node_id}:{type(exc).__name__}",
            )
            return self._finish_node(
                run_state, node,
                status=node_status, start_mono=start_mono,
                before=f"{node.node_id}:running", after=f"{node.node_id}:{node_status}:{type(exc).__name__}",
                effective=False, crash_count=1,
                surface_id=surface_lease.surface_id if surface_lease is not None else node.surface.surface_id,
                error_type=type(exc).__name__, error_message=str(exc),
                fencing_token=fencing_token, checkpoint_id=checkpoint_id, rolled_back=rolled_back_self,
            )
        finally:
            if clipboard_holder_registered:
                with run_state.lock:
                    run_state.active_clipboard_holders = max(
                        0, run_state.active_clipboard_holders - 1
                    )
            if clipboard_lease is not None:
                self._pool_scheduler.release_clipboard_lease(clipboard_lease)

            if surface_key_registered:
                with run_state.lock:
                    run_state.active_surface_keys.discard(surface_key)
                    run_state.active_slots = max(0, run_state.active_slots - 1)
                    if desktop_counted:
                        run_state.active_desktops = max(
                            0, run_state.active_desktops - 1
                        )
                    if browser_counted:
                        run_state.active_browser_groups = max(
                            0, run_state.active_browser_groups - 1
                        )
            if surface_lease is not None:
                self._pool_scheduler.release_surface_lease(surface_lease)

    def execute_graph(
        self,
        graph: ChoreographyGraph,
        *,
        run_id: str | None = None,
        allow_irreversible: bool = False,
        atomic_all_or_nothing: bool = False,
    ) -> ChoreographyRunReport:
        """Validate and execute *graph* with event-driven parallel DAG scheduling."""
        topo_order = graph.validate(allow_irreversible=allow_irreversible)
        actual_run_id = run_id or f"choreo-{uuid.uuid4().hex[:12]}"
        nodes = graph.nodes

        before_stats = self._pool_scheduler.stats()
        run_state = _RunState(run_id=actual_run_id)

        dependents_map: dict[str, list[str]] = {nid: [] for nid in nodes}
        pending_deps: dict[str, set[str]] = {}
        for nid, node in nodes.items():
            deps = set(node.depends_on)
            pending_deps[nid] = deps
            for dep in deps:
                dependents_map[dep].append(nid)

        topics_by_lane: dict[str, set[str]] = {}
        for node in nodes.values():
            for topic in node.consumes_topics:
                topics_by_lane.setdefault(node.lane_id, set()).add(topic)

        subscription_ids: list[str] = []
        failed_node_ids: list[str] = []

        try:
            # Pre-subscribe all consuming lanes before dispatching any producer.
            for lane_id in sorted(topics_by_lane):
                sub_id = self._bus_bridge.subscribe_lane(
                    lane_id,
                    sorted(topics_by_lane[lane_id]),
                    run_id=actual_run_id,
                )
                subscription_ids.append(sub_id)

            worker_count = (
                max(1, len(nodes))
                if self._max_workers is None
                else max(1, min(self._max_workers, len(nodes) or 1))
            )
            in_flight: dict[Future[NodeExecutionResult], str] = {}
            scheduled: set[str] = set()
            skipped: set[str] = set()

            with ThreadPoolExecutor(
                max_workers=worker_count,
                thread_name_prefix="swarm-choreo",
            ) as executor:

                def _schedule_ready() -> None:
                    if run_state.abort_event.is_set():
                        return
                    for nid in topo_order:
                        if nid in scheduled or nid in skipped:
                            continue
                        if not pending_deps[nid]:
                            scheduled.add(nid)
                            fut = executor.submit(
                                self._execute_node,
                                nodes[nid],
                                run_state,
                                atomic_all_or_nothing=atomic_all_or_nothing,
                            )
                            in_flight[fut] = nid

                _schedule_ready()

                while in_flight:
                    done, _ = wait(
                        list(in_flight.keys()),
                        return_when=FIRST_COMPLETED,
                    )
                    for fut in done:
                        nid = in_flight.pop(fut)
                        result = fut.result()
                        with run_state.lock:
                            run_state.node_results[nid] = result

                        if result.status == "COMPLETED":
                            for child in dependents_map[nid]:
                                pending_deps[child].discard(nid)
                        else:
                            failed_node_ids.append(nid)
                            transitive = _compute_transitive_dependents(
                                nid,
                                dependents_map,
                            )
                            for dep_nid in sorted(transitive):
                                if dep_nid in scheduled or dep_nid in skipped:
                                    continue
                                skipped.add(dep_nid)
                                dep_node = nodes[dep_nid]
                                with run_state.lock:
                                    run_state.node_results[dep_nid] = (
                                        NodeExecutionResult(
                                            node_id=dep_nid,
                                            lane_id=dep_node.lane_id,
                                            surface_kind=dep_node.surface.surface_kind,
                                            surface_id=dep_node.surface.surface_id,
                                            status="SKIPPED_UPSTREAM_FAILED",
                                        )
                                    )
                    _schedule_ready()

            # Mark any remaining unscheduled nodes (e.g. aborted run) as skipped.
            for nid in topo_order:
                if nid not in run_state.node_results:
                    node = nodes[nid]
                    with run_state.lock:
                        run_state.node_results[nid] = NodeExecutionResult(
                            node_id=nid,
                            lane_id=node.lane_id,
                            surface_kind=node.surface.surface_kind,
                            surface_id=node.surface.surface_id,
                            status="SKIPPED_UPSTREAM_FAILED",
                        )

            # KillSwitch takes highest precedence: unwind all and re-raise.
            if run_state.kill_switch_exc is not None:
                self._unwind_all_lifo(
                    run_state,
                    run_state.kill_switch_exc,
                    only_completed_results=True,
                )
                _emit_swarm_decision_effect(
                    action="graph_execute",
                    consumer_id="fractalpus.ghost_hands.swarm_choreographer",
                    activation_mechanism="choreography_graph_execution",
                    before=f"{actual_run_id}:running",
                    after=f"{actual_run_id}:ABORTED:KillSwitchError",
                    receipt_id=actual_run_id,
                    effective=False,
                    detail={
                        "run_status": "KILL_SWITCH",
                        "error_type": type(run_state.kill_switch_exc).__name__,
                        "node_count": len(nodes),
                    },
                )
                raise run_state.kill_switch_exc

            if failed_node_ids and (
                atomic_all_or_nothing or run_state.visual_assertion_failed
            ):
                first_exc = ChoreographyError(
                    f"Atomic choreography aborted due to failures: {sorted(failed_node_ids)}",
                    code="atomic_rollback",
                    details={"failed_nodes": sorted(failed_node_ids)},
                )
                self._unwind_all_lifo(
                    run_state,
                    first_exc,
                    only_completed_results=True,
                )
            else:
                with run_state.lock:
                    for cp_id in list(run_state.uncommitted_order):
                        cp = run_state.checkpoints_by_id[cp_id]
                        if cp.status == "CAPTURED":
                            run_state.checkpoints_by_id[cp_id] = replace(
                                cp,
                                status="COMMITTED",
                            )
                    run_state.uncommitted_order.clear()
                    run_state.lane_uncommitted.clear()

            after_stats = self._pool_scheduler.stats()
            scheduler_focus_delta = max(
                0,
                int(after_stats.get("focus_collision_rejections", 0))
                - int(before_stats.get("focus_collision_rejections", 0)),
            )
            scheduler_clipboard_delta = max(
                0,
                int(after_stats.get("clipboard_collision_rejections", 0))
                - int(before_stats.get("clipboard_collision_rejections", 0)),
            )

            with run_state.lock:
                final_results = dict(run_state.node_results)
                checkpoints = tuple(run_state.checkpoints_by_id.values())
                rolled_back_nodes = tuple(run_state.rolled_back_node_ids)
                vd_telemetry = tuple(run_state.watchable_vd_events)
                focus_collisions = (
                    run_state.focus_collision_count + scheduler_focus_delta
                )
                clipboard_collisions = (
                    run_state.clipboard_collision_count + scheduler_clipboard_delta
                )
                completed_nodes = sorted(
                    nid
                    for nid, res in final_results.items()
                    if res.status == "COMPLETED"
                )
                if not failed_node_ids:
                    run_status = "COMMITTED"
                    isolated_siblings: tuple[str, ...] = ()
                elif atomic_all_or_nothing or run_state.visual_assertion_failed or (
                    rolled_back_nodes and not completed_nodes
                ):
                    run_status = "ROLLED_BACK"
                    isolated_siblings = ()
                elif rolled_back_nodes and completed_nodes:
                    run_status = "PARTIAL_ROLLBACK"
                    isolated_siblings = tuple(completed_nodes)
                else:
                    run_status = "FAILED"
                    isolated_siblings = tuple(completed_nodes)

                _emit_swarm_decision_effect(
                    action="graph_execute",
                    consumer_id="fractalpus.ghost_hands.swarm_choreographer",
                    activation_mechanism="choreography_graph_execution",
                    before=f"{actual_run_id}:running",
                    after=f"{actual_run_id}:{run_status}",
                    receipt_id=actual_run_id,
                    effective=(run_status == "COMMITTED"),
                    detail={
                        "run_status": run_status,
                        "node_count": len(nodes),
                        "completed_count": len(completed_nodes),
                        "failed_count": len(failed_node_ids),
                    },
                )
                return ChoreographyRunReport(
                    run_id=actual_run_id,
                    status=run_status,
                    node_results=final_results,
                    checkpoints=checkpoints,
                    rolled_back_nodes=rolled_back_nodes,
                    isolated_sibling_nodes=isolated_siblings,
                    watchable_vd_telemetry=vd_telemetry,
                    focus_collision_count=focus_collisions,
                    clipboard_collision_count=clipboard_collisions,
                    peak_concurrent_slots=run_state.peak_concurrent_slots,
                    peak_concurrent_desktops=run_state.peak_concurrent_desktops,
                    peak_concurrent_browser_groups=run_state.peak_concurrent_browser_groups,
                    semantic_element_reuses=run_state.semantic_element_reuses,
                    handoff_events_delivered=run_state.handoff_events_delivered,
                    honesty_label=self._honesty_label,
                    visual_assertion_receipts=tuple(
                        run_state.visual_assertion_receipts
                    ),
                    rollback_receipts=tuple(run_state.rollback_receipts),
                )
        finally:
            for sub_id in subscription_ids:
                self._bus_bridge.unsubscribe_lane(sub_id)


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
    frame_provider: Callable[[Any], bytes | None] | None = None,
    jev_ask_pack: Callable[..., Any] | None = None,
    enable_jev: bool = False,
    on_fail: Callable[[VisualAssertionReceipt, float], VisualAssertionError] | None = None,
) -> VisualAssertionReceipt:
    """Canonical visual assertion engine ($0 local dHash + optional hosted Jev noul).

    Raises :class:`VisualAssertionError` when the assertion fails.
    """
    start_mono = time.monotonic()

    def _make_receipt(
        *,
        passed: bool,
        check_mode: str,
        failure_reason: str | None = None,
        frame_sha256: str | None = None,
        observed_dhash: str | None = None,
        dhash_distance: int | None = None,
        matched_forbidden_dhash: str | None = None,
        redacted_region_count: int = 0,
        jev_call_id: str | None = None,
        jev_status: str | None = None,
        jev_noul_score: float | None = None,
        estimated_cost_usd: float = 0.0,
        abort_latency_ms: float | None = None,
    ) -> VisualAssertionReceipt:
        return VisualAssertionReceipt(
            node_id=node_id,
            lane_id=lane_id,
            phase=phase,
            passed=passed,
            check_mode=check_mode,
            failure_reason=failure_reason,
            frame_sha256=frame_sha256,
            observed_dhash=observed_dhash,
            expected_dhash=spec.expected_dhash,
            dhash_distance=dhash_distance,
            matched_forbidden_dhash=matched_forbidden_dhash,
            redacted_region_count=redacted_region_count,
            jev_call_id=jev_call_id,
            jev_status=jev_status,
            jev_noul_score=jev_noul_score,
            estimated_cost_usd=estimated_cost_usd,
            duration_ms=round((time.monotonic() - start_mono) * 1000.0, 3),
            abort_latency_ms=abort_latency_ms,
            label=spec.label,
        )

    def _fail(receipt: VisualAssertionReceipt, cause: BaseException | None = None) -> NoReturn:
        if on_fail is not None:
            raise on_fail(receipt, start_mono) from cause
        err = VisualAssertionError(
            f"Visual {phase}-assertion failed for {node_id!r}: {receipt.failure_reason}",
            details={"receipt": receipt},
        )
        if cause is not None:
            raise err from cause
        raise err

    raw_frame = frame_bytes
    if raw_frame is None:
        capture_fn = spec.capture_frame or frame_provider
        raw_frame = capture_fn(capture_arg) if capture_fn is not None else None

    if not raw_frame:
        if spec.require_frame:
            elapsed = round((time.monotonic() - start_mono) * 1000.0, 3)
            _fail(_make_receipt(passed=False, check_mode="skipped_no_frame", failure_reason="missing_frame", abort_latency_ms=elapsed))
        return _make_receipt(passed=True, check_mode="skipped_no_frame")

    frame_sha256 = hashlib.sha256(raw_frame).hexdigest()
    try:
        observed_dhash = compute_dhash_64(raw_frame)
    except (ValueError, OSError) as exc:
        elapsed = round((time.monotonic() - start_mono) * 1000.0, 3)
        _fail(
            _make_receipt(
                passed=False,
                check_mode="local_dhash",
                failure_reason=f"invalid_frame_png:{type(exc).__name__}",
                frame_sha256=frame_sha256,
                abort_latency_ms=elapsed,
            ),
            exc,
        )

    for forbidden in spec.forbidden_dhashes:
        dist = dhash_hamming_distance(observed_dhash, forbidden)
        if dist <= spec.forbidden_max_distance:
            elapsed = round((time.monotonic() - start_mono) * 1000.0, 3)
            _fail(
                _make_receipt(
                    passed=False,
                    check_mode="forbidden_signature",
                    failure_reason=f"forbidden_signature_matched:distance={dist}<={spec.forbidden_max_distance}",
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    dhash_distance=dist,
                    matched_forbidden_dhash=forbidden,
                    abort_latency_ms=elapsed,
                )
            )

    expected_distance: int | None = None
    if spec.expected_dhash is not None:
        expected_distance = dhash_hamming_distance(observed_dhash, spec.expected_dhash)
        if spec.max_dhash_distance is not None and expected_distance > spec.max_dhash_distance:
            elapsed = round((time.monotonic() - start_mono) * 1000.0, 3)
            _fail(
                _make_receipt(
                    passed=False,
                    check_mode="local_dhash",
                    failure_reason=f"dhash_distance_exceeded:{expected_distance}>{spec.max_dhash_distance}",
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    dhash_distance=expected_distance,
                    abort_latency_ms=elapsed,
                )
            )
        if spec.min_dhash_distance is not None and expected_distance < spec.min_dhash_distance:
            elapsed = round((time.monotonic() - start_mono) * 1000.0, 3)
            _fail(
                _make_receipt(
                    passed=False,
                    check_mode="local_dhash",
                    failure_reason=f"dhash_distance_below_min:{expected_distance}<{spec.min_dhash_distance}",
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    dhash_distance=expected_distance,
                    abort_latency_ms=elapsed,
                )
            )

    if enable_jev and spec.jev_noul_prompt:
        redacted_bytes, redacted_count = redact_png_regions(raw_frame, spec.sensitive_regions, fill_rgb=(0, 0, 0))
        ask_pack_fn = jev_ask_pack
        if ask_pack_fn is None:
            from fractalpus.jev_adapter import ask_pack as _default_ask_pack

            ask_pack_fn = _default_ask_pack
        try:
            decision = ask_pack_fn(
                {"task": "swarm_choreographer_visual_assertion", "node_id": node_id, "lane_id": lane_id, "phase": phase},
                [{"id": "visual_ok", "type": "noul", "instructions": spec.jev_noul_prompt}],
                model=spec.jev_model,
                assets={"frame.png": redacted_bytes},
                enable_images=True,
                capture_provenance=spec.capture_provenance,
                caller_scope="fractalpus.ghost_hands.swarm_choreographer.visual_assert",
            )
            jev_status = str(getattr(decision, "status", "unknown"))
            jev_call_id = getattr(decision, "call_id", None)
            est_cost = estimate_hosted_jev_cost_usd(
                getattr(decision, "input_tokens", None),
                getattr(decision, "output_tokens", 0),
            )
            if jev_status == "ok":
                score = SwarmChoreographer._extract_noul_score(getattr(decision, "answer", None), "visual_ok")
                passed_jev = score is not None and score >= spec.jev_noul_min_score
                receipt = _make_receipt(
                    passed=passed_jev,
                    check_mode="jev_noul",
                    failure_reason=None if passed_jev else f"jev_noul_below_threshold:{score}<{spec.jev_noul_min_score}",
                    frame_sha256=frame_sha256,
                    observed_dhash=observed_dhash,
                    dhash_distance=expected_distance,
                    redacted_region_count=redacted_count,
                    jev_call_id=jev_call_id,
                    jev_status=jev_status,
                    jev_noul_score=score,
                    estimated_cost_usd=est_cost,
                )
                if not passed_jev:
                    _fail(receipt)
                return receipt
            passed_fallback = not spec.jev_fail_closed
            receipt = _make_receipt(
                passed=passed_fallback,
                check_mode="jev_fallback",
                failure_reason=None if passed_fallback else f"jev_unavailable:{jev_status}",
                frame_sha256=frame_sha256,
                observed_dhash=observed_dhash,
                dhash_distance=expected_distance,
                redacted_region_count=redacted_count,
                jev_call_id=jev_call_id,
                jev_status=jev_status,
                estimated_cost_usd=est_cost,
            )
            if not passed_fallback:
                _fail(receipt)
            return receipt
        except VisualAssertionError:
            raise
        except Exception as exc:
            passed_fallback = not spec.jev_fail_closed
            receipt = _make_receipt(
                passed=passed_fallback,
                check_mode="jev_fallback",
                failure_reason=None if passed_fallback else f"jev_error:{type(exc).__name__}",
                frame_sha256=frame_sha256,
                observed_dhash=observed_dhash,
                dhash_distance=expected_distance,
                redacted_region_count=redacted_count,
                jev_status="unavailable",
            )
            if not passed_fallback:
                _fail(receipt, exc)
            return receipt

    return _make_receipt(
        passed=True,
        check_mode="local_dhash",
        frame_sha256=frame_sha256,
        observed_dhash=observed_dhash,
        dhash_distance=expected_distance,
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
            from fractalpus.ghost_hands.grounding_cascade import TieredGroundingCascade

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
        _emit_ghost_hands_decision_effect(
            action="resolve_step_grounding",
            consumer_id="ghost_hands.choreographer.grounding_consumer",
            activation_mechanism="fractalpus/ghost_hands/choreographer.py:MultiAppChoreographer.resolve_step_grounding",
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
            _emit_ghost_hands_decision_effect(
                action="run",
                consumer_id="ghost_hands.choreographer.plan_report_consumer",
                activation_mechanism="fractalpus/ghost_hands/choreographer.py:MultiAppChoreographer.run",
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
        for _lane in plan.lanes:
            validate_canon_law_1(
                _lane.action,
                context=f"choreographer.lane:{_lane.lane_id}.action",
            )
            if _lane.target:
                validate_canon_law_1(
                    _lane.target,
                    context=f"choreographer.lane:{_lane.lane_id}.target",
                )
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

        _emit_ghost_hands_decision_effect(
            action="run",
            consumer_id="ghost_hands.choreographer.plan_report_consumer",
            activation_mechanism="fractalpus/ghost_hands/choreographer.py:MultiAppChoreographer.run",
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

    def execute_composition(
        self,
        receipt: Any,
        *,
        stage_executors: Mapping[
            str,
            Callable[
                [str, dict[str, Any], UniversalControlLandmark | None],
                dict[str, Any],
            ],
        ]
        | None = None,
        perception_resolver: UniversalPerceptionResolver | None = None,
        a11y_snapshots: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        control_queries: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Execute a composed cross-app plan with Canon Law 1 and perception receipts."""
        raw_nodes = getattr(getattr(receipt, "plan", None), "nodes", ()) or ()
        act_nodes = [
            node for node in raw_nodes if getattr(node, "kind", None) == "ghost_hands_act"
        ]

        lanes: list[ChoreographyLaneSpec] = []
        node_by_id: dict[str, Any] = {}
        producer_by_artifact: dict[str, str] = {}
        consumers_by_artifact: dict[str, list[str]] = {}
        landmarks_by_node: dict[str, UniversalControlLandmark | None] = {}

        for node in act_nodes:
            node_id = str(getattr(node, "id", None) or getattr(node, "node_id", ""))
            spec = dict(getattr(node, "spec", {}) or {})
            node_by_id[node_id] = node
            validate_canon_law_1(
                str(spec.get("action", "")),
                context=f"execute_composition:{node_id}",
                metadata=spec,
            )
            handoff_out = spec.get("handoff_out")
            if isinstance(handoff_out, str) and handoff_out.strip():
                producer_by_artifact[handoff_out] = node_id
            handoff_in = spec.get("handoff_in")
            if isinstance(handoff_in, str) and handoff_in.strip():
                consumers_by_artifact.setdefault(handoff_in, []).append(node_id)
            elif isinstance(handoff_in, (list, tuple)):
                for art in handoff_in:
                    if isinstance(art, str) and art.strip():
                        consumers_by_artifact.setdefault(art, []).append(node_id)

        for node in act_nodes:
            node_id = str(getattr(node, "id", None) or getattr(node, "node_id", ""))
            spec = dict(getattr(node, "spec", {}) or {})
            app_id = str(spec.get("app_id") or spec.get("target_app_id") or node_id)
            action = str(spec.get("action") or "inspect")
            target = str(spec.get("target") or "")
            surface_kind = (
                SURFACE_BROWSER_TAB_GROUP
                if spec.get("lane_kind") == "private_chrome"
                else SURFACE_DESKTOP_HDESK
            )

            handoff_out = spec.get("handoff_out")
            produces_artifact = (
                str(handoff_out)
                if isinstance(handoff_out, str) and handoff_out.strip()
                else None
            )

            raw_in = spec.get("handoff_in")
            consumes_list: list[str] = []
            if isinstance(raw_in, str) and raw_in.strip():
                consumes_list.append(raw_in)
            elif isinstance(raw_in, (list, tuple)):
                consumes_list.extend(str(a) for a in raw_in if isinstance(a, str) and a.strip())

            deps: list[str] = list(getattr(node, "depends_on", ()) or ())
            for art in consumes_list:
                prod_id = producer_by_artifact.get(art)
                if prod_id and prod_id not in deps and prod_id != node_id:
                    deps.append(prod_id)

            query = (
                (control_queries or {}).get(node_id)
                or (control_queries or {}).get(app_id)
                or spec.get("control_query")
            )
            landmark: UniversalControlLandmark | None = None
            if (
                perception_resolver is not None
                and query
                and (
                    (a11y_snapshots and node_id in a11y_snapshots)
                    or (a11y_snapshots and app_id in a11y_snapshots)
                    or perception_resolver._vision_landmark_fn is not None
                )
            ):
                nodes_for_app = ()
                if a11y_snapshots:
                    nodes_for_app = (
                        a11y_snapshots.get(node_id)
                        or a11y_snapshots.get(app_id)
                        or ()
                    )
                landmark = perception_resolver.resolve(
                    str(query),
                    app_id=app_id,
                    a11y_nodes=nodes_for_app,
                    perception_backend=str(
                        spec.get("perception_backend", "uia_readonly")
                    ),
                    frame_context=spec,
                )
            landmarks_by_node[node_id] = landmark

            policy_action = (
                ("navigate" if surface_kind == SURFACE_BROWSER_TAB_GROUP else "inspect")
                if action.startswith("execute_workflow_step:")
                else action
            )
            lanes.append(
                ChoreographyLaneSpec(
                    lane_id=node_id,
                    surface_kind=surface_kind,
                    app_origin=(
                        f"https://{app_id}.local"
                        if surface_kind == SURFACE_BROWSER_TAB_GROUP
                        else f"app://{app_id}"
                    ),
                    action=policy_action,
                    target=target,
                    depends_on=tuple(deps),
                    produces_artifact=produces_artifact,
                    consumes_artifacts=tuple(consumes_list),
                    context=spec,
                )
            )

        plan_id = f"comp-{getattr(receipt, 'receipt_id', None) or uuid.uuid4().hex[:8]}"
        plan = ChoreographyPlan(plan_id=plan_id, lanes=tuple(lanes))

        exec_map: dict[
            str, Callable[[ChoreographyLaneSpec, dict[str, Any]], Any]
        ] = {}
        stage_exec_map = dict(stage_executors or {})
        for lane in lanes:
            nid = lane.lane_id
            lane_app_id = str((lane.context or {}).get("app_id") or nid)
            stage_fn = stage_exec_map.get(nid) or stage_exec_map.get(lane_app_id)
            lm = landmarks_by_node.get(nid)
            if stage_fn is not None:

                def _make_exec(
                    _fn: Callable[
                        [str, dict[str, Any], UniversalControlLandmark | None],
                        dict[str, Any],
                    ],
                    _nid: str,
                    _lm: UniversalControlLandmark | None,
                ) -> Callable[[ChoreographyLaneSpec, dict[str, Any]], dict[str, Any]]:
                    def _run(_lane: ChoreographyLaneSpec, consumed: dict[str, Any]) -> dict[str, Any]:
                        return _fn(_nid, consumed, _lm)

                    return _run

                exec_map[nid] = _make_exec(stage_fn, nid, lm)

        report = self.run(plan, executors=exec_map)

        step_receipts: list[CrossAppStepReceipt] = []
        handoff_artifacts: list[CrossAppHandoffArtifact] = []
        now = time.time()

        for lane in lanes:
            nid = lane.lane_id
            res = report.lane_results.get(nid)
            status = res.status if res is not None else "SKIPPED"
            spec = dict(lane.context)
            app_id = str(spec.get("app_id") or spec.get("target_app_id") or nid)
            lm = landmarks_by_node.get(nid)
            h_in = tuple(lane.consumes_artifacts)
            h_out = (lane.produces_artifact,) if lane.produces_artifact else ()

            digest_payload = json.dumps(
                {
                    "step_id": nid,
                    "app_id": app_id,
                    "lane_id": nid,
                    "action": lane.action,
                    "status": status,
                    "handoff_artifacts_in": list(h_in),
                    "handoff_artifacts_out": list(h_out),
                    "jev_model_slug": MODEL_SLUG_JEV_1_16_0,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            receipt_sha256 = hashlib.sha256(digest_payload).hexdigest()

            step_receipts.append(
                CrossAppStepReceipt(
                    step_id=nid,
                    app_id=app_id,
                    lane_id=nid,
                    action=lane.action,
                    hardware_input_channel="os_hardware_input",
                    perception_landmark=lm,
                    canon_law_1_verified=True,
                    handoff_artifacts_in=h_in,
                    handoff_artifacts_out=h_out,
                    status=status,
                    jev_model_slug=MODEL_SLUG_JEV_1_16_0,
                    receipt_sha256=receipt_sha256,
                )
            )

            if lane.produces_artifact and res is not None and res.status == "SUCCEEDED":
                art_name = lane.produces_artifact
                payload = res.output if isinstance(res.output, dict) else {"value": res.output}
                art_bytes = json.dumps(
                    payload, sort_keys=True, separators=(",", ":"), default=str
                ).encode("utf-8")
                content_sha = hashlib.sha256(art_bytes).hexdigest()
                consumer_ids = consumers_by_artifact.get(art_name, [])
                target_app = (
                    str(
                        dict(getattr(node_by_id[consumer_ids[0]], "spec", {}) or {}).get(
                            "app_id", consumer_ids[0]
                        )
                    )
                    if consumer_ids
                    else ""
                )
                handoff_artifacts.append(
                    CrossAppHandoffArtifact(
                        artifact_id=f"art-{report.run_id}-{nid}",
                        stage_id=nid,
                        source_app_id=app_id,
                        target_app_id=target_app,
                        artifact_name=art_name,
                        content_sha256=content_sha,
                        payload=dict(payload),
                        created_at=now,
                    )
                )

        return {
            "status": report.status,
            "plan_id": report.plan_id,
            "run_id": report.run_id,
            "jev_model_slug": MODEL_SLUG_JEV_1_16_0,
            "canon_law_1_enforced": True,
            "step_receipts": step_receipts,
            "handoff_artifacts": handoff_artifacts,
            "plan_report": report,
        }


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
