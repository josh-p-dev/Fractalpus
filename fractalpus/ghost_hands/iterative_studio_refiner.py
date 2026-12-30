"""Crash-safe multi-app creative project persistence and iterative critic-driven refinement loop.

Integrates real ``multimodal_critic`` forensics, Canon Law 1 hardware-input enforcement,
the 5 Immutable Standing Human Authority Hard Walls, Hard Privacy Rail containment,
and honest ``DecisionContractV1`` / ``DecisionEffectV1`` telemetry.

Invariants:
- Atomic JSON checkpoint persistence (temp file in same directory + flush + fsync + os.replace).
- Zero invented caps: ``max_iterations`` defaults to ``None`` (caller-configurable).
- 100% Canon Law 1 hardware-input actions routed through ``ClosedLoopAgent.step``-compatible
  ``step_executor``.
- Hard Privacy Rail enforced by default via ``validate_capture_path_local``.
"""

from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import logging
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopStepResult,
    InputActionSpec,
    ObservationFrame,
    detect_hard_wall,
)
from fractalpus.ghost_hands.input_purity_gate import _scan_banned_shortcuts
from fractalpus.ghost_hands.multimodal_critic import (
    AdversarialCriticVerdict,
    AudioForensicsMetrics,
    FrameDiffMetrics,
    MultimodalCriticReport,
    analyze_frame_pair,
    analyze_wav_audio,
    detect_tkinter_standin,
    evaluate_multimodal_av,
    run_adversarial_anti_hollowing_critic,
    validate_capture_path_local,
)

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID

logger = logging.getLogger(__name__)

VALID_HARDWARE_ACTION_TYPES: frozenset[str] = frozenset(
    {"click", "drag", "scroll", "hotkey", "type", "menu"}
)

_OCCLUDED_OR_STALE_MARKERS: tuple[str, ...] = (
    "occluded",
    "occlusion",
    "expired",
    "stale",
    "target_missing",
    "target_lost",
    "not_found",
    "obscured",
)

_EXTRA_CANON_LAW_1_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    ("SHORTCUT_BPY_MODULE", re.compile(r"\bbpy\b", re.IGNORECASE), "bpy"),
    ("SHORTCUT_BLENDER_BG", re.compile(r"\bblender\s+--background\b", re.IGNORECASE), "blender --background"),
    ("SHORTCUT_FLUIDSYNTH", re.compile(r"\bfluidsynth\b", re.IGNORECASE), "fluidsynth"),
    ("SHORTCUT_REAPER_RENDER", re.compile(r"\breaper\s+-renderproject\b", re.IGNORECASE), "reaper -renderproject"),
    ("SHORTCUT_WM_SETTEXT", re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE), "WM_SETTEXT"),
    ("SHORTCUT_CDP_EVAL", re.compile(r"\bRuntime\.evaluate\b"), "Runtime.evaluate"),
)

__all__ = [
    "MODEL_SLUG_JEV_1_16_0",
    "VALID_HARDWARE_ACTION_TYPES",
    "CanonLawViolationError",
    "CreativeProjectCheckpoint",
    "IterationSnapshot",
    "IterativeStudioRefiner",
    "RefinementAction",
    "RefinementIterationResult",
    "RefinementPlan",
    "RefinementRunReport",
    "RefinementThresholds",
    "RollbackSnapshot",
    "StudioProjectStore",
    "validate_canon_law_1_action",
]


class CanonLawViolationError(ValueError):
    """Raised when a refinement action violates Canon Law 1 hardware-input purity."""


def _utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).isoformat()


def _emit_refiner_telemetry(
    event: str,
    payload: Mapping[str, Any] | None = None,
    *,
    decision_id: str | None = None,
    emitter: Callable[[dict[str, Any]], Any] | None = None,
) -> dict[str, Any] | None:
    """Fail-open DecisionContractV1 / DecisionEffectV1 telemetry emitter."""
    try:
        dec_id = decision_id or f"refiner-{uuid.uuid4().hex[:12]}"
        body = dict(payload or {})
        contract: dict[str, Any] = {
            "schema_version": "DecisionContractV1",
            "decision_id": dec_id,
            "module": "iterative_studio_refiner",
            "event": str(event),
            "model_slug": MODEL_SLUG_JEV_1_16_0,
            "timestamp_utc": _utc_now_iso(),
            "inputs": body,
        }
        effect: dict[str, Any] = {
            "schema_version": "DecisionEffectV1",
            "decision_id": dec_id,
            "module": "iterative_studio_refiner",
            "event": str(event),
            "status": str(body.get("status", "recorded")),
            "timestamp_utc": _utc_now_iso(),
            "outcome": body,
        }
        bundle = {"contract": contract, "effect": effect}
        if emitter is not None:
            emitter(bundle)
        return bundle
    except Exception as exc:  # noqa: BLE001 - fail-open telemetry
        logger.debug("Refiner telemetry emission failed open for %s: %s", event, exc)
        return None


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> Path:
    """Write JSON atomically via temp file in same directory + flush + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, indent=2, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
    except BaseException:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return path


def _validate_artifact_paths(
    artifact_paths: Mapping[str, str],
    *,
    privacy_rail_enforced: bool = True,
    repo_root: Path | None = None,
) -> dict[str, str]:
    """Validate artifact/capture paths against the Hard Privacy Rail."""
    validated: dict[str, str] = {}
    for key, raw_path in artifact_paths.items():
        if not raw_path:
            continue
        if privacy_rail_enforced:
            resolved = validate_capture_path_local(raw_path, repo_root=repo_root)
            validated[str(key)] = str(resolved)
        else:
            validated[str(key)] = str(raw_path)
    return validated


@dataclasses.dataclass(frozen=True)
class IterationSnapshot:
    """Immutable snapshot of a single refinement iteration."""

    iteration: int
    visual_score: float
    audio_score: float
    motion_delta_score: float
    overall_score: float
    status: str
    defects: tuple[str, ...] = ()
    actions_executed: tuple[str, ...] = ()
    stale_targets: tuple[str, ...] = ()
    artifact_paths: dict[str, str] = dataclasses.field(default_factory=dict)
    timestamp_utc: str = dataclasses.field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": int(self.iteration),
            "visual_score": float(self.visual_score),
            "audio_score": float(self.audio_score),
            "motion_delta_score": float(self.motion_delta_score),
            "overall_score": float(self.overall_score),
            "status": str(self.status),
            "defects": list(self.defects),
            "actions_executed": list(self.actions_executed),
            "stale_targets": list(self.stale_targets),
            "artifact_paths": dict(self.artifact_paths),
            "timestamp_utc": str(self.timestamp_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> IterationSnapshot:
        return cls(
            iteration=int(data["iteration"]),
            visual_score=float(data.get("visual_score", 0.0)),
            audio_score=float(data.get("audio_score", 0.0)),
            motion_delta_score=float(data.get("motion_delta_score", 0.0)),
            overall_score=float(data.get("overall_score", 0.0)),
            status=str(data.get("status", "pending")),
            defects=tuple(str(d) for d in data.get("defects", ())),
            actions_executed=tuple(str(a) for a in data.get("actions_executed", ())),
            stale_targets=tuple(str(s) for s in data.get("stale_targets", ())),
            artifact_paths={str(k): str(v) for k, v in dict(data.get("artifact_paths", {})).items()},
            timestamp_utc=str(data.get("timestamp_utc", _utc_now_iso())),
        )


@dataclasses.dataclass(frozen=True)
class RollbackSnapshot:
    """Verified rollback point capturing multi-app creative project state."""

    snapshot_id: str
    iteration: int
    phase: str
    artifact_paths: dict[str, str]
    critic_scores: dict[str, float]
    reason: str = "verified_checkpoint"
    created_utc: str = dataclasses.field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": str(self.snapshot_id),
            "iteration": int(self.iteration),
            "phase": str(self.phase),
            "artifact_paths": dict(self.artifact_paths),
            "critic_scores": {str(k): float(v) for k, v in self.critic_scores.items()},
            "reason": str(self.reason),
            "created_utc": str(self.created_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RollbackSnapshot:
        return cls(
            snapshot_id=str(data["snapshot_id"]),
            iteration=int(data["iteration"]),
            phase=str(data.get("phase", "refine")),
            artifact_paths={str(k): str(v) for k, v in dict(data.get("artifact_paths", {})).items()},
            critic_scores={str(k): float(v) for k, v in dict(data.get("critic_scores", {})).items()},
            reason=str(data.get("reason", "verified_checkpoint")),
            created_utc=str(data.get("created_utc", _utc_now_iso())),
        )


@dataclasses.dataclass
class CreativeProjectCheckpoint:
    """Crash-safe serializable state for a multi-app creative session."""

    project_id: str
    apps: tuple[str, ...] = ("blender", "daw", "chromium")
    phase: str = "init"
    iteration: int = 0
    artifact_paths: dict[str, str] = dataclasses.field(default_factory=dict)
    critic_scores: dict[str, float] = dataclasses.field(default_factory=dict)
    history: list[IterationSnapshot] = dataclasses.field(default_factory=list)
    rollback_snapshots: list[RollbackSnapshot] = dataclasses.field(default_factory=list)
    status: str = "initialized"
    wall_triggered: str | None = None
    stale_targets: list[str] = dataclasses.field(default_factory=list)
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)
    updated_utc: str = dataclasses.field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": str(self.project_id),
            "apps": list(self.apps),
            "phase": str(self.phase),
            "iteration": int(self.iteration),
            "artifact_paths": dict(self.artifact_paths),
            "critic_scores": {str(k): float(v) for k, v in self.critic_scores.items()},
            "history": [snap.to_dict() for snap in self.history],
            "rollback_snapshots": [rb.to_dict() for rb in self.rollback_snapshots],
            "status": str(self.status),
            "wall_triggered": self.wall_triggered,
            "stale_targets": list(self.stale_targets),
            "metadata": dict(self.metadata),
            "updated_utc": str(self.updated_utc),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CreativeProjectCheckpoint:
        return cls(
            project_id=str(data["project_id"]),
            apps=tuple(str(a) for a in data.get("apps", ("blender", "daw", "chromium"))),
            phase=str(data.get("phase", "init")),
            iteration=int(data.get("iteration", 0)),
            artifact_paths={str(k): str(v) for k, v in dict(data.get("artifact_paths", {})).items()},
            critic_scores={str(k): float(v) for k, v in dict(data.get("critic_scores", {})).items()},
            history=[IterationSnapshot.from_dict(item) for item in data.get("history", [])],
            rollback_snapshots=[RollbackSnapshot.from_dict(item) for item in data.get("rollback_snapshots", [])],
            status=str(data.get("status", "initialized")),
            wall_triggered=str(data["wall_triggered"]) if data.get("wall_triggered") is not None else None,
            stale_targets=[str(t) for t in data.get("stale_targets", [])],
            metadata=dict(data.get("metadata", {})),
            updated_utc=str(data.get("updated_utc", _utc_now_iso())),
        )


class StudioProjectStore:
    """Crash-safe atomic checkpoint & rollback store for multi-app creative projects."""

    def __init__(
        self,
        store_dir: Path | str,
        *,
        privacy_rail_enforced: bool = True,
        repo_root: Path | None = None,
    ) -> None:
        self.store_dir = Path(store_dir)
        self.privacy_rail_enforced = bool(privacy_rail_enforced)
        self.repo_root = Path(repo_root) if repo_root is not None else None

    def checkpoint_path(self, project_id: str) -> Path:
        safe_id = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(project_id)).strip("_") or "project"
        return self.store_dir / f"{safe_id}.checkpoint.json"

    def save_checkpoint(self, checkpoint: CreativeProjectCheckpoint) -> Path:
        """Atomically persist a creative project checkpoint after privacy rail validation."""
        checkpoint.artifact_paths = _validate_artifact_paths(
            checkpoint.artifact_paths,
            privacy_rail_enforced=self.privacy_rail_enforced,
            repo_root=self.repo_root,
        )
        checkpoint.updated_utc = _utc_now_iso()
        target = self.checkpoint_path(checkpoint.project_id)
        _atomic_write_json(target, checkpoint.to_dict())
        _emit_refiner_telemetry(
            "checkpoint_saved",
            {
                "project_id": checkpoint.project_id,
                "iteration": checkpoint.iteration,
                "phase": checkpoint.phase,
                "status": checkpoint.status,
            },
        )
        return target

    def load_checkpoint(self, project_id: str) -> CreativeProjectCheckpoint:
        """Load the latest persisted checkpoint for ``project_id``."""
        target = self.checkpoint_path(project_id)
        if not target.exists():
            raise FileNotFoundError(f"No checkpoint found for project {project_id!r} at {target}")
        raw = json.loads(target.read_text(encoding="utf-8"))
        checkpoint = CreativeProjectCheckpoint.from_dict(raw)
        if self.privacy_rail_enforced and checkpoint.artifact_paths:
            _validate_artifact_paths(
                checkpoint.artifact_paths,
                privacy_rail_enforced=True,
                repo_root=self.repo_root,
            )
        return checkpoint

    def resume_from_checkpoint(self, project_id: str) -> CreativeProjectCheckpoint:
        """Resume an interrupted creative project from its last verified checkpoint."""
        checkpoint = self.load_checkpoint(project_id)
        if checkpoint.status == "paused_hard_wall":
            return checkpoint
        checkpoint.status = "resumed"
        checkpoint.updated_utc = _utc_now_iso()
        self.save_checkpoint(checkpoint)
        return checkpoint

    def rollback_to_snapshot(self, project_id: str, snapshot_id: str) -> CreativeProjectCheckpoint:
        """Rollback a creative project to a prior verified ``RollbackSnapshot``."""
        checkpoint = self.load_checkpoint(project_id)
        matched = next(
            (rb for rb in checkpoint.rollback_snapshots if rb.snapshot_id == snapshot_id),
            None,
        )
        if matched is None:
            raise KeyError(f"Rollback snapshot {snapshot_id!r} not found in project {project_id!r}")
        if self.privacy_rail_enforced and matched.artifact_paths:
            _validate_artifact_paths(
                matched.artifact_paths,
                privacy_rail_enforced=True,
                repo_root=self.repo_root,
            )
        checkpoint.iteration = matched.iteration
        checkpoint.phase = matched.phase
        checkpoint.artifact_paths = dict(matched.artifact_paths)
        checkpoint.critic_scores = dict(matched.critic_scores)
        checkpoint.status = "rolled_back"
        checkpoint.wall_triggered = None
        checkpoint.updated_utc = _utc_now_iso()
        self.save_checkpoint(checkpoint)
        _emit_refiner_telemetry(
            "checkpoint_rolled_back",
            {
                "project_id": project_id,
                "snapshot_id": snapshot_id,
                "iteration": matched.iteration,
                "status": "rolled_back",
            },
        )
        return checkpoint


@dataclasses.dataclass(frozen=True)
class RefinementThresholds:
    """Caller-configurable convergence & plateau thresholds (zero invented caps)."""

    min_visual_score: float = 0.75
    min_audio_score: float = 0.75
    min_motion_delta_score: float = 0.10
    min_improvement_delta: float = 0.01
    plateau_patience: int = 2
    max_iterations: int | None = None


@dataclasses.dataclass(frozen=True)
class RefinementAction:
    """Single Canon Law 1 hardware-input refinement action targeting a creative app."""

    action_id: str
    app: str  # "blender" | "daw" | "chromium"
    domain: str  # "lighting" | "composition" | "orchestral_dynamics" | "reference"
    intent: str
    action_type: str = "click"  # "click" | "drag" | "scroll" | "hotkey" | "type" | "menu"
    text: str | None = None
    expected_artifact_path: str | None = None
    sensitive_regions: tuple[Any, ...] = ()
    wall_signals: tuple[str, ...] = ()
    metadata: dict[str, Any] = dataclasses.field(default_factory=dict)

    def to_input_action_spec(self) -> InputActionSpec:
        """Convert to a ``ClosedLoopAgent`` ``InputActionSpec`` after validation."""
        validate_canon_law_1_action(self)
        merged_meta = dict(self.metadata)
        merged_meta.setdefault("action_id", self.action_id)
        merged_meta.setdefault("app", self.app)
        merged_meta.setdefault("domain", self.domain)
        return InputActionSpec(
            intent=self.intent,
            action_type=self.action_type,
            text=self.text,
            expected_artifact_path=self.expected_artifact_path,
            sensitive_regions=self.sensitive_regions,
            wall_signals=self.wall_signals,
            metadata=merged_meta,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "action_id": str(self.action_id),
            "app": str(self.app),
            "domain": str(self.domain),
            "intent": str(self.intent),
            "action_type": str(self.action_type),
            "text": self.text,
            "expected_artifact_path": self.expected_artifact_path,
            "wall_signals": list(self.wall_signals),
            "metadata": dict(self.metadata),
        }


@dataclasses.dataclass(frozen=True)
class RefinementPlan:
    """Ordered hardware-input refinement plan produced from critic deficits."""

    iteration: int
    defects: tuple[str, ...]
    actions: tuple[RefinementAction, ...]
    rationale: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": int(self.iteration),
            "defects": list(self.defects),
            "actions": [a.to_dict() for a in self.actions],
            "rationale": str(self.rationale),
        }


@dataclasses.dataclass(frozen=True)
class RefinementIterationResult:
    """Outcome of one critic-evaluate -> plan -> hardware-act -> persist iteration."""

    iteration: int
    visual_score: float
    audio_score: float
    motion_delta_score: float
    overall_score: float
    status: str
    defects: tuple[str, ...]
    plan: RefinementPlan
    step_results: tuple[dict[str, Any], ...]
    stale_targets: tuple[str, ...]
    wall_triggered: str | None = None
    adversarial_verdict: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "iteration": int(self.iteration),
            "visual_score": float(self.visual_score),
            "audio_score": float(self.audio_score),
            "motion_delta_score": float(self.motion_delta_score),
            "overall_score": float(self.overall_score),
            "status": str(self.status),
            "defects": list(self.defects),
            "plan": self.plan.to_dict(),
            "step_results": list(self.step_results),
            "stale_targets": list(self.stale_targets),
            "wall_triggered": self.wall_triggered,
            "adversarial_verdict": self.adversarial_verdict,
        }


@dataclasses.dataclass(frozen=True)
class RefinementRunReport:
    """Summary report for a complete ``IterativeStudioRefiner.run`` session."""

    project_id: str
    status: str  # "converged" | "plateau_escalated" | "paused_hard_wall" | "iteration_limit_reached"
    iterations_completed: int
    final_scores: dict[str, float]
    wall_triggered: str | None
    checkpoint_path: str
    history: tuple[RefinementIterationResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": str(self.project_id),
            "status": str(self.status),
            "iterations_completed": int(self.iterations_completed),
            "final_scores": {str(k): float(v) for k, v in self.final_scores.items()},
            "wall_triggered": self.wall_triggered,
            "checkpoint_path": str(self.checkpoint_path),
            "history": [item.to_dict() for item in self.history],
        }


def validate_canon_law_1_action(
    action: RefinementAction | InputActionSpec | Mapping[str, Any],
) -> None:
    """Enforce Canon Law 1: reject any non-hardware shortcut or Tkinter stand-in.

    Raises:
        CanonLawViolationError: If the action violates Canon Law 1.
    """
    if isinstance(action, RefinementAction):
        payload: dict[str, Any] = action.to_dict()
        action_type = action.action_type
        window_meta: Mapping[str, Any] = action.metadata
    elif isinstance(action, InputActionSpec):
        payload = {
            "intent": action.intent,
            "action_type": action.action_type,
            "text": action.text,
            "expected_artifact_path": action.expected_artifact_path,
            "metadata": dict(action.metadata),
        }
        action_type = action.action_type
        window_meta = action.metadata
    elif isinstance(action, Mapping):
        payload = dict(action)
        action_type = str(payload.get("action_type", ""))
        nested = payload.get("metadata")
        window_meta = nested if isinstance(nested, Mapping) else payload
    else:
        raise CanonLawViolationError(f"Unsupported action type for Canon Law 1 validation: {type(action).__name__}")

    if action_type and action_type.lower() not in VALID_HARDWARE_ACTION_TYPES:
        raise CanonLawViolationError(
            f"Canon Law 1 violation: action_type {action_type!r} is not an allowed hardware input action "
            f"({sorted(VALID_HARDWARE_ACTION_TYPES)})"
        )

    banned_hits = _scan_banned_shortcuts(payload)
    if banned_hits:
        formatted = ", ".join(
            f"{h[0]}:{h[1]}" if isinstance(h, tuple) and len(h) >= 2 else str(h)
            for h in banned_hits
        )
        raise CanonLawViolationError(
            f"Canon Law 1 violation: banned shortcut(s) detected: {formatted}"
        )

    raw_text = json.dumps(payload, default=str)
    for code, pattern, label in _EXTRA_CANON_LAW_1_PATTERNS:
        if pattern.search(raw_text):
            raise CanonLawViolationError(
                f"Canon Law 1 violation ({code}): forbidden non-hardware bypass {label!r}"
            )

    if isinstance(window_meta, Mapping):
        is_tk, tk_reason = detect_tkinter_standin(window_meta)
        if is_tk:
            raise CanonLawViolationError(
                f"Canon Law 1 violation: Tkinter stand-in detected ({tk_reason})"
            )
        for key in ("wm_class", "WM_CLASS", "window_class", "class_name", "app_class"):
            val = window_meta.get(key)
            if isinstance(val, str) and any(
                marker in val.lower() for marker in ("tktoplevel", "tkinter", "tkchild", "tkdialog")
            ):
                raise CanonLawViolationError(
                    f"Canon Law 1 violation: Tkinter stand-in class detected ({key}={val!r})"
                )


def _is_occluded_or_stale_step(step_result: ClosedLoopStepResult) -> bool:
    """Return True when a step result indicates an occluded, expired, or ungrounded target."""
    if step_result.grounding_source == "none":
        return True
    reason_low = (step_result.reason or "").lower()
    return any(marker in reason_low for marker in _OCCLUDED_OR_STALE_MARKERS)


class IterativeStudioRefiner:
    """Critic-driven iterative multi-app refinement loop with crash-safe persistence."""

    def __init__(
        self,
        store: StudioProjectStore,
        step_executor: Callable[[InputActionSpec], ClosedLoopStepResult],
        *,
        thresholds: RefinementThresholds | None = None,
        telemetry_emitter: Callable[[dict[str, Any]], Any] | None = None,
    ) -> None:
        self.store = store
        self.step_executor = step_executor
        self.thresholds = thresholds or RefinementThresholds()
        self.telemetry_emitter = telemetry_emitter

    def evaluate_artifacts(
        self,
        artifact_paths: Mapping[str, str],
        *,
        before_frame_path: str | None = None,
        after_frame_path: str | None = None,
        audio_wav_path: str | None = None,
        window_meta: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, float], tuple[str, ...], AdversarialCriticVerdict | None]:
        """Run real ``multimodal_critic`` forensics on capture artifacts."""
        if self.store.privacy_rail_enforced:
            _validate_artifact_paths(
                artifact_paths,
                privacy_rail_enforced=True,
                repo_root=self.store.repo_root,
            )

        defects: list[str] = []
        visual_score = 0.0
        audio_score = 0.0
        motion_delta_score = 0.0
        adversarial_verdict: AdversarialCriticVerdict | None = None

        b_path = before_frame_path or artifact_paths.get("before_frame")
        a_path = after_frame_path or artifact_paths.get("after_frame")
        w_path = audio_wav_path or artifact_paths.get("audio_wav")

        if window_meta:
            is_tk, tk_reason = detect_tkinter_standin(window_meta)
            if is_tk:
                defects.append(f"tkinter_standin:{tk_reason}")

        frame_metrics: FrameDiffMetrics | None = None
        if b_path and a_path and Path(b_path).exists() and Path(a_path).exists():
            frame_metrics = analyze_frame_pair(b_path, a_path)
            motion_delta_score = min(1.0, max(0.0, float(frame_metrics.diff_ratio)))
            if frame_metrics.is_blank_after:
                defects.append("blank_after_frame")
                visual_score = 0.0
            elif frame_metrics.is_frozen:
                defects.append("frozen_visual_frame")
                visual_score = 0.15
            else:
                visual_score = min(1.0, 0.50 + motion_delta_score * 0.50)

        audio_metrics: AudioForensicsMetrics | None = None
        if w_path and Path(w_path).exists():
            audio_metrics = analyze_wav_audio(w_path)
            if audio_metrics.is_silent:
                defects.append("silent_audio")
                audio_score = 0.0
            elif audio_metrics.clipping_detected:
                defects.append("clipping_audio")
                audio_score = 0.35
            else:
                audio_score = min(1.0, 0.70 + max(0.0, min(0.30, float(audio_metrics.rms_linear) * 0.30)))

        if b_path and a_path and Path(b_path).exists() and Path(a_path).exists():
            try:
                av_report: MultimodalCriticReport = evaluate_multimodal_av(
                    before_frame=b_path,
                    after_frame=a_path,
                    audio_clip=w_path if (w_path and Path(w_path).exists()) else None,
                    repo_root=self.store.repo_root,
                )
                if str(av_report.verdict).upper() not in {"PASS", "OK", "PASSED"}:
                    defects.append("multimodal_av_failed")
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("evaluate_multimodal_av skipped/failed: %s", exc)

            try:
                adversarial_verdict = run_adversarial_anti_hollowing_critic(
                    before_frame=b_path,
                    after_frame=a_path,
                    audio_clip=w_path if (w_path and Path(w_path).exists()) else None,
                    window_meta=window_meta,
                )
                if not adversarial_verdict.ok:
                    defects.append("adversarial_anti_hollowing_failed")
            except (OSError, ValueError, RuntimeError) as exc:
                logger.debug("run_adversarial_anti_hollowing_critic skipped/failed: %s", exc)

        overall_score = round((visual_score * 0.5) + (audio_score * 0.5), 4)
        if visual_score < self.thresholds.min_visual_score:
            defects.append("low_visual_score")
        if audio_score < self.thresholds.min_audio_score:
            defects.append("low_audio_score")
        if motion_delta_score < self.thresholds.min_motion_delta_score:
            defects.append("low_motion_delta_score")

        scores = {
            "visual_score": round(visual_score, 4),
            "audio_score": round(audio_score, 4),
            "motion_delta_score": round(motion_delta_score, 4),
            "overall_score": overall_score,
        }
        return scores, tuple(dict.fromkeys(defects)), adversarial_verdict

    def plan_refinement(
        self,
        iteration: int,
        scores: Mapping[str, float],
        defects: Sequence[str],
    ) -> RefinementPlan:
        """Generate targeted Canon Law 1 hardware-input actions from critic deficits."""
        actions: list[RefinementAction] = []
        defect_set = set(defects)

        if (
            scores.get("visual_score", 0.0) < self.thresholds.min_visual_score
            or "frozen_visual_frame" in defect_set
            or "blank_after_frame" in defect_set
            or "low_motion_delta_score" in defect_set
        ):
            actions.append(
                RefinementAction(
                    action_id=f"iter{iteration}_blender_lighting",
                    app="blender",
                    domain="lighting",
                    intent="Adjust key light elevation and intensity in Blender viewport",
                    action_type="drag",
                    metadata={"iteration": iteration, "target_domain": "lighting"},
                )
            )
            actions.append(
                RefinementAction(
                    action_id=f"iter{iteration}_blender_composition",
                    app="blender",
                    domain="composition",
                    intent="Reframe active camera composition in Blender viewport",
                    action_type="hotkey",
                    text="numpad0",
                    metadata={"iteration": iteration, "target_domain": "composition"},
                )
            )

        if (
            scores.get("audio_score", 0.0) < self.thresholds.min_audio_score
            or "silent_audio" in defect_set
            or "clipping_audio" in defect_set
        ):
            actions.append(
                RefinementAction(
                    action_id=f"iter{iteration}_daw_dynamics",
                    app="daw",
                    domain="orchestral_dynamics",
                    intent="Adjust orchestral brass and string fader dynamics in DAW mixer",
                    action_type="drag",
                    metadata={"iteration": iteration, "target_domain": "orchestral_dynamics"},
                )
            )

        if not actions:
            actions.append(
                RefinementAction(
                    action_id=f"iter{iteration}_chromium_reference",
                    app="chromium",
                    domain="reference",
                    intent="Verify visual reference palette in Chromium tab",
                    action_type="scroll",
                    metadata={"iteration": iteration, "target_domain": "reference"},
                )
            )

        rationale = f"Addressing defects: {', '.join(defects)}" if defects else "Final reference check"
        return RefinementPlan(
            iteration=iteration,
            defects=tuple(defects),
            actions=tuple(actions),
            rationale=rationale,
        )

    def _thresholds_met(self, scores: Mapping[str, float]) -> bool:
        return (
            scores.get("visual_score", 0.0) >= self.thresholds.min_visual_score
            and scores.get("audio_score", 0.0) >= self.thresholds.min_audio_score
            and scores.get("motion_delta_score", 0.0) >= self.thresholds.min_motion_delta_score
        )

    def run(
        self,
        checkpoint: CreativeProjectCheckpoint,
        *,
        evaluator: Callable[[int, CreativeProjectCheckpoint], tuple[dict[str, float], tuple[str, ...]]] | None = None,
        planner: Callable[[int, Mapping[str, float], Sequence[str]], RefinementPlan] | None = None,
        observation_provider: Callable[[RefinementAction], ObservationFrame] | None = None,
    ) -> RefinementRunReport:
        """Execute the critic-driven refinement loop with crash-safe checkpointing."""
        history_results: list[RefinementIterationResult] = []
        best_overall = max(
            (snap.overall_score for snap in checkpoint.history),
            default=-1.0,
        )
        plateau_count = 0
        final_status = "converged"
        wall_triggered: str | None = None

        iteration = checkpoint.iteration
        while True:
            if (
                self.thresholds.max_iterations is not None
                and iteration >= self.thresholds.max_iterations
            ):
                final_status = "iteration_limit_reached"
                checkpoint.status = final_status
                break

            iteration += 1
            adversarial_dict: dict[str, Any] | None = None
            if evaluator is not None:
                scores, defects = evaluator(iteration, checkpoint)
            else:
                scores, defects, adv = self.evaluate_artifacts(checkpoint.artifact_paths)
                adversarial_dict = adv.to_dict() if adv is not None else None

            checkpoint.critic_scores = dict(scores)
            checkpoint.iteration = iteration

            if self._thresholds_met(scores):
                final_status = "converged"
                checkpoint.status = final_status
                snap = IterationSnapshot(
                    iteration=iteration,
                    visual_score=scores.get("visual_score", 0.0),
                    audio_score=scores.get("audio_score", 0.0),
                    motion_delta_score=scores.get("motion_delta_score", 0.0),
                    overall_score=scores.get("overall_score", 0.0),
                    status=final_status,
                    defects=tuple(defects),
                    artifact_paths=dict(checkpoint.artifact_paths),
                )
                checkpoint.history.append(snap)
                checkpoint.rollback_snapshots.append(
                    RollbackSnapshot(
                        snapshot_id=f"rb-iter{iteration}-{uuid.uuid4().hex[:8]}",
                        iteration=iteration,
                        phase=checkpoint.phase,
                        artifact_paths=dict(checkpoint.artifact_paths),
                        critic_scores=dict(scores),
                        reason="converged",
                    )
                )
                history_results.append(
                    RefinementIterationResult(
                        iteration=iteration,
                        visual_score=snap.visual_score,
                        audio_score=snap.audio_score,
                        motion_delta_score=snap.motion_delta_score,
                        overall_score=snap.overall_score,
                        status=final_status,
                        defects=snap.defects,
                        plan=RefinementPlan(iteration=iteration, defects=(), actions=(), rationale="thresholds_met"),
                        step_results=(),
                        stale_targets=(),
                        adversarial_verdict=adversarial_dict,
                    )
                )
                self.store.save_checkpoint(checkpoint)
                break

            plan = (
                planner(iteration, scores, defects)
                if planner is not None
                else self.plan_refinement(iteration, scores, defects)
            )

            step_results: list[dict[str, Any]] = []
            executed_ids: list[str] = []
            iter_stale_targets: list[str] = []
            iter_defects = list(defects)
            paused_wall: str | None = None

            for action in plan.actions:
                spec = action.to_input_action_spec()
                obs = (
                    observation_provider(action)
                    if observation_provider is not None
                    else ObservationFrame(window_title=f"{action.app} studio window")
                )
                detected_wall = detect_hard_wall(spec, obs)
                if detected_wall is not None:
                    paused_wall = detected_wall
                    wall_triggered = detected_wall
                    final_status = "paused_hard_wall"
                    checkpoint.status = final_status
                    checkpoint.wall_triggered = detected_wall
                    break

                step_res = self.step_executor(spec)
                step_results.append(step_res.to_dict())
                if step_res.paused and step_res.wall_triggered:
                    paused_wall = step_res.wall_triggered
                    wall_triggered = step_res.wall_triggered
                    final_status = "paused_hard_wall"
                    checkpoint.status = final_status
                    checkpoint.wall_triggered = step_res.wall_triggered
                    break

                if _is_occluded_or_stale_step(step_res):
                    iter_stale_targets.append(action.action_id)
                    iter_defects.append(f"occluded_or_stale_target:{action.action_id}")
                    if action.action_id not in checkpoint.stale_targets:
                        checkpoint.stale_targets.append(action.action_id)
                elif step_res.success:
                    executed_ids.append(action.action_id)

            overall = float(scores.get("overall_score", 0.0))
            if paused_wall is not None:
                iter_status = "paused_hard_wall"
            else:
                if overall - best_overall >= self.thresholds.min_improvement_delta:
                    best_overall = overall
                    plateau_count = 0
                else:
                    plateau_count += 1

                if plateau_count >= self.thresholds.plateau_patience:
                    iter_status = "plateau_escalated"
                    final_status = "plateau_escalated"
                else:
                    iter_status = "continuing"

            snap = IterationSnapshot(
                iteration=iteration,
                visual_score=scores.get("visual_score", 0.0),
                audio_score=scores.get("audio_score", 0.0),
                motion_delta_score=scores.get("motion_delta_score", 0.0),
                overall_score=overall,
                status=iter_status,
                defects=tuple(dict.fromkeys(iter_defects)),
                actions_executed=tuple(executed_ids),
                stale_targets=tuple(iter_stale_targets),
                artifact_paths=dict(checkpoint.artifact_paths),
            )
            checkpoint.history.append(snap)
            checkpoint.rollback_snapshots.append(
                RollbackSnapshot(
                    snapshot_id=f"rb-iter{iteration}-{uuid.uuid4().hex[:8]}",
                    iteration=iteration,
                    phase=checkpoint.phase,
                    artifact_paths=dict(checkpoint.artifact_paths),
                    critic_scores=dict(scores),
                    reason=iter_status,
                )
            )
            checkpoint.status = iter_status
            self.store.save_checkpoint(checkpoint)

            history_results.append(
                RefinementIterationResult(
                    iteration=iteration,
                    visual_score=snap.visual_score,
                    audio_score=snap.audio_score,
                    motion_delta_score=snap.motion_delta_score,
                    overall_score=snap.overall_score,
                    status=iter_status,
                    defects=snap.defects,
                    plan=plan,
                    step_results=tuple(step_results),
                    stale_targets=snap.stale_targets,
                    wall_triggered=paused_wall,
                    adversarial_verdict=adversarial_dict,
                )
            )

            _emit_refiner_telemetry(
                "iteration_completed",
                {
                    "project_id": checkpoint.project_id,
                    "iteration": iteration,
                    "status": iter_status,
                    "overall_score": overall,
                    "wall_triggered": paused_wall,
                },
                emitter=self.telemetry_emitter,
            )

            if paused_wall is not None or iter_status == "plateau_escalated":
                break

        saved_path = self.store.save_checkpoint(checkpoint)
        return RefinementRunReport(
            project_id=checkpoint.project_id,
            status=final_status,
            iterations_completed=len(history_results),
            final_scores=dict(checkpoint.critic_scores),
            wall_triggered=wall_triggered,
            checkpoint_path=str(saved_path),
            history=tuple(history_results),
        )
