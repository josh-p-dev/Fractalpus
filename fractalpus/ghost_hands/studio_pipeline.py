"""App-agnostic multi-app production DAG orchestrator for Ghost Hands StudioPipeline.

Implements a generic 7-stage DAG with topological sort and cycle rejection, dynamic
``StageAdapter`` registration (zero single-app hardcoding in the core DAG), exact
frame-to-millisecond sync math, EBU R128 LUFS validation, a closed-loop multimodal
visual/audio critique gate, and fail-closed ``DeliverableQAReceiptV1`` receipts.
"""

from __future__ import annotations

import hashlib
import time
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.ghost_hands.daw_orchestral_mixer import (
    DawOrchestralMixerAdapter,
    OrchestralMixerSpec,
    verify_orchestral_mix_wav,
)
from fractalpus.ghost_hands.mosaic_pip_v2 import (
    MosaicPipControlCenter,
    resolve_airlocked_capture_path,
)
from fractalpus.ghost_hands.visual_recovery.deopt_recovery_loop import (
    DeoptRecoveryLoop,
    RecoveryPolicy,
    RecoveryResult,
)
from fractalpus.ghost_hands.visual_recovery.modal_interrupt_detector import (
    ModalInterruptDetector,
)
from fractalpus.ghost_hands.visual_recovery.pixel_assertion_gate import (
    PixelAssertionGate,
)
from fractalpus.ghost_hands.watch_server import WatchServer

LUFS_TARGET_MIN: float = -14.0
LUFS_TARGET_MAX: float = -11.0
DEFAULT_SYNC_TOLERANCE_MS: float = 20.0
DEFAULT_MAX_CRITIQUE_RETRIES: int = 3


class PipelineCycleError(ValueError):
    """Raised when the stage dependency graph contains a cycle."""


class CritiqueExhaustedError(RuntimeError):
    """Raised when the critique gate exhausts its bounded retry budget."""


def frame_to_ms(frame: int, fps: float) -> float:
    """Convert a 0-based frame index at ``fps`` to an exact timestamp in milliseconds."""
    if frame < 0:
        raise ValueError(f"frame must be >= 0, got {frame}")
    if fps <= 0:
        raise ValueError(f"fps must be > 0, got {fps}")
    return (frame / fps) * 1000.0


def compute_onset_sync_delta_ms(
    expected_frame: int,
    observed_onset_ms: float,
    fps: float,
) -> float:
    """Return signed delta in ms between an observed audio onset and expected frame."""
    expected_ms = frame_to_ms(expected_frame, fps)
    return observed_onset_ms - expected_ms


def validate_lufs_window(
    integrated_lufs: float,
    min_lufs: float = LUFS_TARGET_MIN,
    max_lufs: float = LUFS_TARGET_MAX,
) -> tuple[bool, str]:
    """Validate integrated loudness against the EBU R128 target window."""
    if min_lufs <= integrated_lufs <= max_lufs:
        return True, f"LUFS {integrated_lufs:.2f} within [{min_lufs:.1f}, {max_lufs:.1f}]"
    return (
        False,
        f"LUFS {integrated_lufs:.2f} outside target window [{min_lufs:.1f}, {max_lufs:.1f}]",
    )


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class FrameSyncSpec:
    """Frame-accurate synchronization target for an audio/SFX event."""

    event_id: str
    frame: int
    fps: float
    tolerance_ms: float = DEFAULT_SYNC_TOLERANCE_MS

    @property
    def target_ms(self) -> float:
        return frame_to_ms(self.frame, self.fps)

    def check_onset(self, observed_onset_ms: float) -> tuple[bool, float]:
        delta_ms = compute_onset_sync_delta_ms(self.frame, observed_onset_ms, self.fps)
        return abs(delta_ms) <= self.tolerance_ms, delta_ms


@dataclass(frozen=True)
class AssetStagingReceipt:
    """Integrity receipt for a staged CC0/local asset."""

    asset_id: str
    source_url: str
    local_path: str
    sha256: str
    license_tag: str = "CC0"
    verified: bool = True


@dataclass(frozen=True)
class StudioStage:
    """Node in the app-agnostic StudioPipeline DAG."""

    stage_id: str
    tier: str
    kind: str
    depends_on: tuple[str, ...] = ()
    description: str = ""
    adapter_role: str = ""


@runtime_checkable
class StageAdapter(Protocol):
    """Dynamic adapter protocol for plugging external tools into the core DAG."""

    adapter_id: str
    role: str

    def execute(
        self,
        stage: StudioStage,
        context: dict[str, Any],
    ) -> dict[str, Any]:
        """Run the stage using this adapter and return structured outputs."""
        ...


@dataclass(frozen=True)
class CritiqueDecision:
    """Result from a single VisualAudioCritiqueGate evaluation."""

    passed: bool
    score: float
    reasons: tuple[str, ...] = ()
    refinement_hints: tuple[str, ...] = ()
    evaluator: str = "jev-1.16.0+s2_vision"


@dataclass
class VisualAudioCritiqueGate:
    """Closed-loop multimodal critique gate with bounded retry/refinement."""

    max_retries: int = DEFAULT_MAX_CRITIQUE_RETRIES
    min_score: float = 0.75
    evaluator: str = "jev-1.16.0+s2_vision"
    critique_fn: Callable[[dict[str, Any], int], CritiqueDecision] | None = None

    def evaluate(self, artifact: dict[str, Any], attempt: int = 1) -> CritiqueDecision:
        """Evaluate a render artifact, rejecting dark/plastic/primitive slop."""
        if self.critique_fn is not None:
            return self.critique_fn(artifact, attempt)

        reasons: list[str] = []
        hints: list[str] = []

        if artifact.get("is_dark", False):
            reasons.append("rejected: underexposed/dark keyframe")
            hints.append("raise key light exposure and fill ratio")
        if artifact.get("is_plastic", False):
            reasons.append("rejected: plastic specular response")
            hints.append("increase roughness variation and add micro-surface maps")
        if artifact.get("is_primitive_slop", False):
            reasons.append("rejected: primitive geometry slop")
            hints.append("swap placeholder primitives for staged CC0 hero assets")

        score = float(artifact.get("score", 0.0 if reasons else 0.9))
        if score < self.min_score:
            reasons.append(f"rejected: score {score:.2f} < min_score {self.min_score:.2f}")
            hints.append("refine lighting, composition, and materials")

        return CritiqueDecision(
            passed=not reasons,
            score=score,
            reasons=tuple(reasons),
            refinement_hints=tuple(hints),
            evaluator=self.evaluator,
        )

    def run_loop(
        self,
        render_fn: Callable[[int, tuple[str, ...]], dict[str, Any]],
    ) -> tuple[dict[str, Any], list[CritiqueDecision]]:
        """Run bounded render -> critique -> refine loop; fail closed on exhaustion."""
        history: list[CritiqueDecision] = []
        hints: tuple[str, ...] = ()
        for attempt in range(1, self.max_retries + 1):
            artifact = render_fn(attempt, hints)
            decision = self.evaluate(artifact, attempt=attempt)
            history.append(decision)
            if decision.passed:
                return artifact, history
            hints = decision.refinement_hints

        last = history[-1] if history else CritiqueDecision(passed=False, score=0.0)
        raise CritiqueExhaustedError(
            f"Critique gate exhausted after {self.max_retries} attempts: "
            + "; ".join(last.reasons)
        )


@dataclass(frozen=True)
class StudioReceipt:
    """Execution receipt for a single StudioPipeline stage."""

    stage_id: str
    adapter_id: str
    status: str
    duration_ms: float
    outputs: dict[str, Any] = field(default_factory=dict)
    errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class DeliverableQAReceiptV1:
    """Fail-closed final QA receipt for a StudioPipeline deliverable."""

    schema: str = "DeliverableQAReceiptV1"
    pipeline_id: str = "universal_studio_pipeline"
    passed: bool = False
    output_path: str = ""
    output_sha256: str = ""
    integrated_lufs: float | None = None
    lufs_ok: bool = False
    sync_deltas_ms: dict[str, float] = field(default_factory=dict)
    sync_ok: bool = False
    critique_passed: bool = False
    assets_verified: bool = False
    stage_receipts: tuple[StudioReceipt, ...] = ()
    failures: tuple[str, ...] = ()

    @classmethod
    def fail_closed(
        cls,
        *,
        pipeline_id: str = "universal_studio_pipeline",
        output_path: str = "",
        output_sha256: str = "",
        integrated_lufs: float | None = None,
        sync_specs: Sequence[FrameSyncSpec] = (),
        observed_onsets_ms: Mapping[str, float] | None = None,
        critique_passed: bool = False,
        assets: Sequence[AssetStagingReceipt] = (),
        stage_receipts: Sequence[StudioReceipt] = (),
        extra_failures: Iterable[str] = (),
    ) -> DeliverableQAReceiptV1:
        """Build a fail-closed QA receipt; ``passed`` is True only if every gate passes."""
        failures: list[str] = list(extra_failures)

        lufs_ok = False
        if integrated_lufs is None:
            failures.append("missing integrated_lufs measurement")
        else:
            lufs_ok, lufs_msg = validate_lufs_window(integrated_lufs)
            if not lufs_ok:
                failures.append(lufs_msg)

        sync_deltas_ms: dict[str, float] = {}
        onsets = observed_onsets_ms or {}
        sync_ok = True
        for spec in sync_specs:
            if spec.event_id not in onsets:
                sync_ok = False
                failures.append(f"missing onset measurement for {spec.event_id}")
                continue
            ok, delta = spec.check_onset(onsets[spec.event_id])
            sync_deltas_ms[spec.event_id] = round(delta, 4)
            if not ok:
                sync_ok = False
                failures.append(
                    f"sync drift on {spec.event_id}: {delta:+.2f}ms exceeds +/-{spec.tolerance_ms:.2f}ms"
                )

        if not critique_passed:
            failures.append("visual/audio critique gate did not pass")

        assets_verified = all(a.verified and bool(a.sha256) for a in assets)
        if not assets_verified:
            failures.append("one or more staged assets failed SHA-256 verification")

        stage_errors = [r.stage_id for r in stage_receipts if r.status != "ok"]
        if stage_errors:
            failures.append(f"stages failed: {', '.join(stage_errors)}")

        if not output_path:
            failures.append("missing output_path")

        passed = not failures
        return cls(
            pipeline_id=pipeline_id,
            passed=passed,
            output_path=output_path,
            output_sha256=output_sha256,
            integrated_lufs=integrated_lufs,
            lufs_ok=lufs_ok,
            sync_deltas_ms=sync_deltas_ms,
            sync_ok=sync_ok,
            critique_passed=critique_passed,
            assets_verified=assets_verified,
            stage_receipts=tuple(stage_receipts),
            failures=tuple(failures),
        )


def default_studio_stages() -> tuple[StudioStage, ...]:
    """Return the canonical 7-stage app-agnostic StudioPipeline DAG."""
    return (
        StudioStage(
            stage_id="stage_1_discovery",
            tier="S0",
            kind="capability_discovery",
            depends_on=(),
            description="App, GPU, and audio capability discovery.",
            adapter_role="discovery",
        ),
        StudioStage(
            stage_id="stage_2_asset_staging",
            tier="ghost_hands_tier_a",
            kind="asset_acquisition_and_sha256",
            depends_on=("stage_1_discovery",),
            description="Parallel private Chrome CC0 asset acquisition and SHA-256 staging.",
            adapter_role="asset_staging",
        ),
        StudioStage(
            stage_id="stage_3_keyframe_render",
            tier="visual_worker",
            kind="keyframe_beauty_render",
            depends_on=("stage_2_asset_staging",),
            description="3D/Visual keyframe beauty render.",
            adapter_role="visual_render",
        ),
        StudioStage(
            stage_id="stage_4_visual_critique_gate",
            tier="S1+S2_vision",
            kind="multimodal_critique_gate",
            depends_on=("stage_3_keyframe_render",),
            description=(
                "Closed-loop Multimodal Visual Critique Gate (jev-1.16.0 + S2 vision) "
                "rejecting dark/plastic/primitive slop with bounded retry/refinement."
            ),
            adapter_role="visual_critique",
        ),
        StudioStage(
            stage_id="stage_5_sequence_render",
            tier="visual_worker",
            kind="full_sequence_render",
            depends_on=("stage_4_visual_critique_gate",),
            description="Full visual sequence render after keyframe critique pass.",
            adapter_role="visual_render",
        ),
        StudioStage(
            stage_id="stage_6_audio_render_and_verify",
            tier="audio_worker",
            kind="daw_score_sfx_and_dsp_qa",
            depends_on=("stage_2_asset_staging",),
            description="Parallel DAW/Audio score + frame-synced SFX render + DSP/LUFS/onset verification.",
            adapter_role="audio_render",
        ),
        StudioStage(
            stage_id="stage_7_mux_and_qa",
            tier="S0+S1",
            kind="ffmpeg_mux_and_qa_receipt",
            depends_on=("stage_5_sequence_render", "stage_6_audio_render_and_verify"),
            description="Frame-accurate FFmpeg A/V muxing and final fail-closed DeliverableQAReceiptV1.",
            adapter_role="mux_and_qa",
        ),
    )


class _DefaultNoOpAdapter:
    """Fallback adapter used when no plugin is registered for a stage role."""

    def __init__(self, role: str) -> None:
        self.adapter_id = f"noop:{role}"
        self.role = role

    def execute(self, stage: StudioStage, context: dict[str, Any]) -> dict[str, Any]:
        return {"stage_id": stage.stage_id, "adapter_id": self.adapter_id, "status": "ok"}


class StudioMissionControlBridge:
    """Direct live seam wiring between StudioPipeline and WatchServer / MosaicPipControlCenter."""

    def __init__(
        self,
        watch_server: WatchServer | None = None,
        *,
        repo_root: Path | str = ".",
        seat_id: str = "studio_pipeline",
        seat_kind: str = "hdesk",
    ) -> None:
        self.watch_server = watch_server
        self.repo_root = Path(repo_root)
        self.seat_id = seat_id
        self.seat_kind = seat_kind

    @classmethod
    def create_local(
        cls,
        *,
        repo_root: Path | str = ".",
        host: str = "127.0.0.1",
        port: int = 0,
        seat_id: str = "studio_pipeline",
        seat_kind: str = "hdesk",
    ) -> StudioMissionControlBridge:
        """Create a loopback-only WatchServer and wrap it in a StudioMissionControlBridge."""
        server = WatchServer(host=host, port=port, repo_root=repo_root)
        return cls(
            server,
            repo_root=repo_root,
            seat_id=seat_id,
            seat_kind=seat_kind,
        )

    @property
    def mosaic(self) -> MosaicPipControlCenter | None:
        return self.watch_server.mosaic if self.watch_server is not None else None

    def publish_stage_event(
        self,
        stage_id: str,
        status: str,
        *,
        narration: str = "",
        frame_bytes: bytes | None = None,
        content_type: str = "image/png",
    ) -> dict[str, Any] | None:
        """Publish a stage lifecycle event and optional preview frame to WatchServer."""
        if self.watch_server is None:
            return None
        step_text = narration or f"{stage_id}: {status}"
        self.watch_server.register_surface(
            self.seat_id,
            seat_id=self.seat_id,
            seat_kind=self.seat_kind,
            read_only=True,
            step_narration=step_text,
        )
        if frame_bytes is not None:
            self.watch_server.update_frame(
                self.seat_id,
                bytes(frame_bytes),
                content_type=content_type,
                step_narration=step_text,
            )
        return self.watch_server.get_mission_control_feed()

    def save_stage_capture(self, capture_path: str | Path, data: bytes) -> Path:
        """Persist a stage capture strictly inside the airlocked capture root."""
        if self.watch_server is not None:
            return self.watch_server.save_airlocked_capture(capture_path, data)
        resolved = resolve_airlocked_capture_path(capture_path, repo_root=self.repo_root)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_bytes(data)
        return resolved


class StudioPipeline:
    """App-agnostic DAG orchestrator with dynamic StageAdapter registry."""

    def __init__(
        self,
        stages: Sequence[StudioStage] | None = None,
        pipeline_id: str = "universal_studio_pipeline",
        critique_gate: VisualAudioCritiqueGate | None = None,
        watch_server: WatchServer | None = None,
        repo_root: Path | str = ".",
        seat_id: str | None = None,
        seat_kind: str = "hdesk",
        register_default_audio_mixer: bool = False,
        visual_recovery: DeoptRecoveryLoop | None = None,
    ) -> None:
        self.pipeline_id = pipeline_id
        self._stages: dict[str, StudioStage] = {
            stage.stage_id: stage for stage in (stages if stages is not None else default_studio_stages())
        }
        self._adapters: dict[str, StageAdapter] = {}
        self.critique_gate = critique_gate or VisualAudioCritiqueGate()
        self.mission_control = StudioMissionControlBridge(
            watch_server,
            repo_root=repo_root,
            seat_id=seat_id or pipeline_id,
            seat_kind=seat_kind,
        )
        self.visual_recovery = visual_recovery or DeoptRecoveryLoop(
            pixel_gate=PixelAssertionGate(),
            modal_detector=ModalInterruptDetector(),
            policy=RecoveryPolicy(),
        )
        if register_default_audio_mixer:
            self.register_daw_orchestral_mixer()

    def register_daw_orchestral_mixer(
        self,
        spec: OrchestralMixerSpec | None = None,
        *,
        backend: str = "x11_xtest",
    ) -> DawOrchestralMixerAdapter:
        """Register ``DawOrchestralMixerAdapter`` for ``stage_6_audio_render_and_verify``."""
        adapter = DawOrchestralMixerAdapter(spec=spec, backend=backend)
        self.register_adapter(adapter, role="audio_render")
        return adapter

    def recover_stage_visual_drift(
        self,
        *,
        pre_png: bytes,
        post_png: bytes,
        capture_frame: Callable[[], bytes],
        hardware_executor: Callable[[dict[str, Any]], Mapping[str, Any]],
        reground_target: Callable[[bytes, str], Mapping[str, Any] | None] | None = None,
        target_query: str = "",
        target_roi: tuple[int, int, int, int] | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
        policy: RecoveryPolicy | None = None,
        expected_png: bytes | None = None,
        max_mismatch_ratio: float = 0.02,
        read_uia_metadata: (
            Callable[[], Mapping[str, Any] | Sequence[Mapping[str, Any]] | None] | None
        ) = None,
        seat_id: str | None = None,
    ) -> RecoveryResult:
        """Run Canon Law 1 hardware-only visual drift / modal interrupt recovery for a stage."""
        return self.visual_recovery.recover(
            pre_png=pre_png,
            post_png=post_png,
            capture_frame=capture_frame,
            hardware_executor=hardware_executor,
            reground_target=reground_target,
            target_query=target_query,
            target_roi=target_roi,
            sensitive_regions=sensitive_regions,
            policy=policy,
            expected_png=expected_png,
            max_mismatch_ratio=max_mismatch_ratio,
            read_uia_metadata=read_uia_metadata,
            seat_id=seat_id or self.mission_control.seat_id,
        )

    @property
    def stages(self) -> dict[str, StudioStage]:
        return dict(self._stages)

    @property
    def adapters(self) -> dict[str, StageAdapter]:
        return dict(self._adapters)

    def register_adapter(self, adapter: StageAdapter, *, role: str | None = None) -> None:
        """Dynamically register an adapter plugin for a generic stage role."""
        target_role = role or adapter.role
        if not target_role:
            raise ValueError("adapter role must be non-empty")
        self._adapters[target_role] = adapter

    def resolve_adapter(self, role: str) -> StageAdapter:
        """Return the registered adapter for ``role`` or a deterministic fallback."""
        return self._adapters.get(role, _DefaultNoOpAdapter(role))

    def topological_order(self) -> list[StudioStage]:
        """Return stages in valid topological order; raise ``PipelineCycleError`` on cycles."""
        in_degree: dict[str, int] = {stage_id: 0 for stage_id in self._stages}
        dependents: dict[str, list[str]] = {stage_id: [] for stage_id in self._stages}

        for stage in self._stages.values():
            for dep in stage.depends_on:
                if dep not in self._stages:
                    raise KeyError(f"Stage '{stage.stage_id}' depends on unknown stage '{dep}'")
                in_degree[stage.stage_id] += 1
                dependents[dep].append(stage.stage_id)

        queue: deque[str] = deque(
            stage_id for stage_id, deg in in_degree.items() if deg == 0
        )
        ordered: list[StudioStage] = []

        while queue:
            current_id = queue.popleft()
            ordered.append(self._stages[current_id])
            for nxt in dependents[current_id]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(ordered) != len(self._stages):
            remaining = sorted(set(self._stages) - {s.stage_id for s in ordered})
            raise PipelineCycleError(
                f"Cycle detected in StudioPipeline DAG involving: {', '.join(remaining)}"
            )
        return ordered

    def run(self, initial_context: dict[str, Any] | None = None) -> tuple[list[StudioReceipt], dict[str, Any]]:
        """Execute all stages in topological order and return receipts plus context."""
        context: dict[str, Any] = dict(initial_context or {})
        receipts: list[StudioReceipt] = []

        for stage in self.topological_order():
            adapter = self.resolve_adapter(stage.adapter_role or stage.kind)
            start = time.perf_counter()
            try:
                outputs = adapter.execute(stage, context)
                if stage.stage_id == "stage_6_audio_render_and_verify":
                    outputs = _enforce_stage_6_wav_honesty(outputs, context)
                duration_ms = (time.perf_counter() - start) * 1000.0
                context[stage.stage_id] = outputs
                receipts.append(
                    StudioReceipt(
                        stage_id=stage.stage_id,
                        adapter_id=adapter.adapter_id,
                        status="ok",
                        duration_ms=round(duration_ms, 3),
                        outputs=outputs,
                    )
                )
                if self.mission_control.watch_server is not None:
                    raw_frame = (
                        outputs.get("preview_frame_bytes") if isinstance(outputs, Mapping) else None
                    )
                    frame_bytes = (
                        bytes(raw_frame) if isinstance(raw_frame, (bytes, bytearray)) else None
                    )
                    self.mission_control.publish_stage_event(
                        stage.stage_id,
                        "ok",
                        narration=f"{stage.stage_id}: ok",
                        frame_bytes=frame_bytes,
                    )
            except (RuntimeError, ValueError, LookupError, OSError, TypeError) as exc:
                duration_ms = (time.perf_counter() - start) * 1000.0
                receipts.append(
                    StudioReceipt(
                        stage_id=stage.stage_id,
                        adapter_id=adapter.adapter_id,
                        status="error",
                        duration_ms=round(duration_ms, 3),
                        errors=(str(exc),),
                    )
                )
                if self.mission_control.watch_server is not None:
                    self.mission_control.publish_stage_event(
                        stage.stage_id,
                        "error",
                        narration=f"{stage.stage_id}: error ({exc})",
                    )
                break

        return receipts, context


def _enforce_stage_6_wav_honesty(
    outputs: dict[str, Any],
    context: Mapping[str, Any],
) -> dict[str, Any]:
    """Fail-closed WAV honesty enforcement for stage_6_audio_render_and_verify."""
    wav_path = (
        context.get("wav_path")
        or context.get("audio_path")
        or (outputs.get("wav_path") if isinstance(outputs, Mapping) else None)
        or (outputs.get("audio_path") if isinstance(outputs, Mapping) else None)
    )
    if wav_path is None:
        return outputs

    existing = outputs.get("wav_verification") if isinstance(outputs, Mapping) else None
    if isinstance(existing, Mapping) and existing.get("passed") is True:
        return outputs

    verification = verify_orchestral_mix_wav(wav_path)
    if not verification["passed"]:
        raise RuntimeError(
            "Orchestral WAV verification failed: "
            + "; ".join(verification.get("failures", ()))
        )

    enriched = dict(outputs) if isinstance(outputs, Mapping) else {}
    enriched["wav_verification"] = verification
    return enriched


def _run_single_stage(
    stage_id: str,
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    pipe = pipeline or StudioPipeline()
    stage = pipe.stages[stage_id]
    adapter = pipe.resolve_adapter(stage.adapter_role or stage.kind)
    ctx = dict(context or {})
    start = time.perf_counter()
    outputs = adapter.execute(stage, ctx)
    if stage.stage_id == "stage_6_audio_render_and_verify":
        outputs = _enforce_stage_6_wav_honesty(outputs, ctx)
    duration_ms = (time.perf_counter() - start) * 1000.0
    return StudioReceipt(
        stage_id=stage.stage_id,
        adapter_id=adapter.adapter_id,
        status="ok",
        duration_ms=round(duration_ms, 3),
        outputs=outputs,
    )


def run_stage_1_discovery(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_1_discovery", context=context, pipeline=pipeline)


def run_stage_2_asset_staging(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_2_asset_staging", context=context, pipeline=pipeline)


def run_stage_3_keyframe_render(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_3_keyframe_render", context=context, pipeline=pipeline)


def run_stage_4_visual_critique_gate(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_4_visual_critique_gate", context=context, pipeline=pipeline)


def run_stage_5_sequence_render(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_5_sequence_render", context=context, pipeline=pipeline)


def run_stage_6_audio_render_and_verify(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_6_audio_render_and_verify", context=context, pipeline=pipeline)


def run_stage_7_mux_and_qa(
    context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> StudioReceipt:
    return _run_single_stage("stage_7_mux_and_qa", context=context, pipeline=pipeline)


def create_orchestral_studio_pipeline(
    *,
    spec: OrchestralMixerSpec | None = None,
    backend: str = "x11_xtest",
    pipeline_id: str = "orchestral_studio_pipeline",
    watch_server: WatchServer | None = None,
    repo_root: Path | str = ".",
) -> StudioPipeline:
    """Create a ``StudioPipeline`` pre-wired with ``DawOrchestralMixerAdapter``."""
    pipeline = StudioPipeline(
        pipeline_id=pipeline_id,
        watch_server=watch_server,
        repo_root=repo_root,
    )
    pipeline.register_daw_orchestral_mixer(spec=spec, backend=backend)
    return pipeline


def run_studio_pipeline(
    initial_context: dict[str, Any] | None = None,
    pipeline: StudioPipeline | None = None,
) -> DeliverableQAReceiptV1:
    """Execute the full 7-stage StudioPipeline and emit a fail-closed QA receipt."""
    pipe = pipeline or StudioPipeline()
    receipts, ctx = pipe.run(initial_context=initial_context)
    mux_out = ctx.get("stage_7_mux_and_qa", {})
    audio_out = ctx.get("stage_6_audio_render_and_verify", {})
    critique_out = ctx.get("stage_4_visual_critique_gate", {})
    asset_out = ctx.get("stage_2_asset_staging", {})

    return DeliverableQAReceiptV1.fail_closed(
        pipeline_id=pipe.pipeline_id,
        output_path=str(mux_out.get("output_path", "")),
        output_sha256=str(mux_out.get("output_sha256", "")),
        integrated_lufs=audio_out.get("integrated_lufs"),
        sync_specs=ctx.get("sync_specs", ()),
        observed_onsets_ms=audio_out.get("observed_onsets_ms"),
        critique_passed=bool(critique_out.get("passed", False)),
        assets=asset_out.get("assets", ()),
        stage_receipts=receipts,
    )
