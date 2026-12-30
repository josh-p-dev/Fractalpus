"""End-to-end Ghost Hands + Temporal A/V + SmartScript v2 compiler & replay loop.

Connects:
- Ghost Hands redacted trajectories (:mod:`fractalpus.ghost_hands.trajectory_recorder`)
- In-RAM temporal A/V ring evidence (:mod:`fractalpus.ghost_hands.temporal_ring`)
- SmartScript v2 Hybrid DAG compilation (:mod:`fractalpus.ghost_hands.trajectory_compiler_v2`)
- Optional multimodal S2 provider dispatch (:mod:`fractalpus.smartscripts.s2_providers`)
- Persistent SHA-256 verified capability index (:mod:`fractalpus.smartscripts.capability_index`)
- Deterministic local replay with per-step latency receipts and fail-closed
  ``deopt_bailout`` escalation on selector or visual drift.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.temporal_ring import (
    DEFAULT_CHANNELS,
    DEFAULT_SAMPLE_RATE_HZ,
    TemporalAVRingBuffer,
    detect_audio_onsets,
    detect_visual_flash_onsets,
)
from fractalpus.ghost_hands.trajectory_compiler_v2 import (
    TrajectoryCompilerV2,
    build_default_deopt_policy,
)
from fractalpus.ghost_hands.trajectory_distiller import (
    SMARTSCRIPT_SCHEMA_VERSION,
    _slugify,
    validate_smartscript_v2_pack,
)
from fractalpus.ghost_hands.trajectory_recorder import (
    TrajectoryRecord,
    redact_trajectory_record,
)
from fractalpus.smartscripts.capability_index import (
    CapabilityEntry,
    CapabilityIndex,
    compute_artifact_sha256,
)
from fractalpus.smartscripts.s2_providers.base import (
    MultimodalS2Provider,
    MultimodalS2Request,
    S2ProviderError,
)

DEFAULT_STEP_BUDGET_MS = 50.0


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> Path:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target_path


@dataclass
class TemporalAVEvidence:
    """Privacy-safe temporal A/V evidence summary (zero raw pixels/PCM/secrets)."""

    frame_count: int = 0
    audio_chunk_count: int = 0
    rms_dbfs: float = -120.0
    peak_dbfs: float = -120.0
    t_onset_ms: list[float] = field(default_factory=list)
    t_motion_onset_ms: list[float] = field(default_factory=list)
    sha256: str = ""
    window_s: float = 0.0
    clip_path: str | None = None
    source: str = "temporal_ring"

    def __post_init__(self) -> None:
        if not self.sha256:
            self.sha256 = _canonical_sha256(
                {
                    "frame_count": int(self.frame_count),
                    "audio_chunk_count": int(self.audio_chunk_count),
                    "rms_dbfs": float(self.rms_dbfs),
                    "peak_dbfs": float(self.peak_dbfs),
                    "t_onset_ms": [float(x) for x in self.t_onset_ms],
                    "t_motion_onset_ms": [float(x) for x in self.t_motion_onset_ms],
                    "window_s": float(self.window_s),
                    "clip_path": self.clip_path,
                    "source": str(self.source),
                }
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame_count": int(self.frame_count),
            "audio_chunk_count": int(self.audio_chunk_count),
            "rms_dbfs": float(self.rms_dbfs),
            "peak_dbfs": float(self.peak_dbfs),
            "t_onset_ms": [float(x) for x in self.t_onset_ms],
            "t_motion_onset_ms": [float(x) for x in self.t_motion_onset_ms],
            "sha256": str(self.sha256),
            "window_s": float(self.window_s),
            "clip_path": str(self.clip_path) if self.clip_path is not None else None,
            "source": str(self.source),
        }


def extract_temporal_av_evidence(
    av_ring: TemporalAVRingBuffer | None,
    *,
    window_s: float | None = None,
    clip_path: str | Path | None = None,
) -> TemporalAVEvidence:
    """Extract privacy-safe temporal A/V metadata and SHA-256 digest from a ring buffer."""
    if av_ring is None:
        return TemporalAVEvidence(
            window_s=float(window_s or 0.0),
            clip_path=str(clip_path) if clip_path is not None else None,
            source="none",
        )

    effective_window = float(window_s if window_s is not None else av_ring.window_seconds)
    videos, audios, _ram_used = av_ring._snapshot_trailing(effective_window)

    frame_digests: list[str] = []
    flash_input: list[tuple[int, bytes, int, int]] = []
    pixel_format = "bgra"
    for frame in videos:
        pixel_format = frame.pixel_format
        frame_digests.append(hashlib.sha256(frame.data).hexdigest())
        flash_input.append((frame.timestamp_us, frame.data, frame.width, frame.height))

    motion_onsets = (
        detect_visual_flash_onsets(flash_input, pixel_format=pixel_format)
        if len(flash_input) >= 2
        else []
    )

    audio_digests: list[str] = []
    pcm_concat = bytearray()
    sample_rate_hz = DEFAULT_SAMPLE_RATE_HZ
    channels = DEFAULT_CHANNELS
    for chunk in audios:
        sample_rate_hz = chunk.sample_rate_hz
        channels = chunk.channels
        audio_digests.append(hashlib.sha256(chunk.pcm_f32).hexdigest())
        pcm_concat.extend(chunk.pcm_f32)

    if pcm_concat:
        audio_stats = detect_audio_onsets(
            bytes(pcm_concat),
            sample_rate_hz=sample_rate_hz,
            channels=channels,
        )
        rms_dbfs = float(audio_stats["rms_dbfs"])
        peak_dbfs = float(audio_stats["peak_dbfs"])
        t_onset_ms = [float(x) for x in audio_stats["t_onset_ms"]]
    else:
        rms_dbfs = -120.0
        peak_dbfs = -120.0
        t_onset_ms = []

    ring_stats = av_ring.stats()
    observed_window = max(
        float(ring_stats.get("video_span_s", 0.0)),
        float(ring_stats.get("audio_span_s", 0.0)),
    )
    resolved_window = observed_window if observed_window > 0.0 else effective_window

    evidence_sha256 = _canonical_sha256(
        {
            "frame_count": len(videos),
            "audio_chunk_count": len(audios),
            "frame_digests": frame_digests,
            "audio_digests": audio_digests,
            "rms_dbfs": rms_dbfs,
            "peak_dbfs": peak_dbfs,
            "t_onset_ms": t_onset_ms,
            "t_motion_onset_ms": motion_onsets,
            "window_s": resolved_window,
            "clip_path": str(clip_path) if clip_path is not None else None,
        }
    )

    return TemporalAVEvidence(
        frame_count=len(videos),
        audio_chunk_count=len(audios),
        rms_dbfs=rms_dbfs,
        peak_dbfs=peak_dbfs,
        t_onset_ms=t_onset_ms,
        t_motion_onset_ms=motion_onsets,
        sha256=evidence_sha256,
        window_s=resolved_window,
        clip_path=str(clip_path) if clip_path is not None else None,
        source="temporal_ring",
    )


@dataclass
class CompilationResult:
    """Result of compiling a Ghost Hands workflow into a verified ``smartscript.v2`` pack."""

    pack: dict[str, Any]
    sha256: str
    compiler_mode: str
    av_evidence: TemporalAVEvidence
    s2_receipt: dict[str, Any]
    jev_feedback: dict[str, Any]
    artifact_path: Path | None = None
    promoted_entry: CapabilityEntry | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack": copy.deepcopy(self.pack),
            "sha256": str(self.sha256),
            "compiler_mode": str(self.compiler_mode),
            "av_evidence": self.av_evidence.to_dict(),
            "s2_receipt": copy.deepcopy(self.s2_receipt),
            "jev_feedback": copy.deepcopy(self.jev_feedback),
            "artifact_path": str(self.artifact_path) if self.artifact_path is not None else None,
            "promoted_entry": (
                self.promoted_entry.to_dict() if self.promoted_entry is not None else None
            ),
        }


@dataclass
class ReplayStepReceipt:
    """Per-step timing and status receipt emitted by deterministic replay."""

    node_id: str
    action: str
    status: str
    latency_ms: float
    selector: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": str(self.node_id),
            "action": str(self.action),
            "status": str(self.status),
            "latency_ms": float(self.latency_ms),
            "selector": str(self.selector),
            "detail": copy.deepcopy(self.detail),
        }


@dataclass
class ReplayResult:
    """Aggregate deterministic replay result with latency budget & drift bailout info."""

    status: str
    steps_executed: int
    step_receipts: list[ReplayStepReceipt]
    step_latencies_ms: list[float]
    max_step_ms: float
    total_ms: float
    step_budget_ms: float = DEFAULT_STEP_BUDGET_MS
    within_budget: bool = True
    deopt_bailout: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": str(self.status),
            "steps_executed": int(self.steps_executed),
            "step_receipts": [r.to_dict() for r in self.step_receipts],
            "step_latencies_ms": [float(x) for x in self.step_latencies_ms],
            "max_step_ms": float(self.max_step_ms),
            "total_ms": float(self.total_ms),
            "step_budget_ms": float(self.step_budget_ms),
            "within_budget": bool(self.within_budget),
            "deopt_bailout": (
                copy.deepcopy(self.deopt_bailout) if self.deopt_bailout is not None else None
            ),
        }


def _check_runtime_drift(
    node_id: str,
    node: Mapping[str, Any],
    runtime_state: Mapping[str, Any] | None,
) -> tuple[str, Any, Any] | None:
    """Return ``(reason, expected, observed)`` if selector/visual drift is detected."""
    if not isinstance(runtime_state, Mapping):
        return None

    spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
    expected_selector = str(spec.get("selector") or node.get("selector") or "")

    # 1. Explicit drifted_nodes map or collection.
    drifted_nodes = runtime_state.get("drifted_nodes")
    if isinstance(drifted_nodes, Mapping) and node_id in drifted_nodes:
        return (
            str(drifted_nodes[node_id] or "explicit_node_drift"),
            expected_selector or node_id,
            drifted_nodes[node_id],
        )
    if isinstance(drifted_nodes, (set, frozenset, list, tuple)) and node_id in drifted_nodes:
        return ("explicit_node_drift", expected_selector or node_id, "drifted")

    # 2. Selector drift check.
    if expected_selector:
        observed_selectors = runtime_state.get("selectors")
        if isinstance(observed_selectors, Mapping) and node_id in observed_selectors:
            obs = str(observed_selectors[node_id] or "")
            if obs != expected_selector:
                return ("selector_drift", expected_selector, obs)
        elif (
            isinstance(observed_selectors, (set, frozenset, list, tuple))
            and expected_selector not in observed_selectors
        ):
            return (
                "selector_missing",
                expected_selector,
                list(observed_selectors),
            )

    # 3. Visual checksum drift check.
    expected_post = (
        spec.get("expected_post_state")
        if isinstance(spec.get("expected_post_state"), Mapping)
        else {}
    )
    expected_visual = expected_post.get("visual_checksum") or spec.get("visual_checksum")
    observed_visuals = runtime_state.get("visual_checksums")
    if (
        expected_visual is not None
        and isinstance(observed_visuals, Mapping)
        and node_id in observed_visuals
        and observed_visuals[node_id] != expected_visual
    ):
        return (
            "visual_checksum_drift",
            expected_visual,
            observed_visuals[node_id],
        )

    return None


class GhostHandsSmartScriptCompiler:
    """End-to-end compiler and deterministic replay engine for Ghost Hands SmartScripts."""

    def __init__(self, *, compiler_v2: TrajectoryCompilerV2 | None = None) -> None:
        self._compiler_v2 = compiler_v2 if compiler_v2 is not None else TrajectoryCompilerV2()

    def compile_workflow(
        self,
        trajectory: TrajectoryRecord | Mapping[str, Any],
        *,
        av_evidence: TemporalAVEvidence | None = None,
        av_ring: TemporalAVRingBuffer | None = None,
        intent: str = "",
        capability_id: str | None = None,
        s2_provider: MultimodalS2Provider | None = None,
        jev_feedback: Mapping[str, Any] | None = None,
        output_dir: Path | str | None = None,
        index_path: Path | str | None = None,
        tags: Sequence[str] = (),
    ) -> CompilationResult:
        """Compile a Ghost Hands trajectory + temporal A/V evidence into ``smartscript.v2``."""
        redacted = redact_trajectory_record(trajectory)
        resolved_av = (
            av_evidence
            if av_evidence is not None
            else extract_temporal_av_evidence(av_ring)
        )
        resolved_jev = copy.deepcopy(dict(jev_feedback)) if isinstance(jev_feedback, Mapping) else {}

        pack_name = (
            capability_id.strip()
            if isinstance(capability_id, str) and capability_id.strip()
            else (
                redacted.name.strip()
                or intent.strip()
                or redacted.trajectory_id.strip()
                or "smartscript_pack"
            )
        )
        compiled = self._compiler_v2.compile(
            redacted,
            pack_name=pack_name,
            emit_ghost_hands_act=True,
            deopt_policy=build_default_deopt_policy(),
        )
        pack = copy.deepcopy(compiled.pack)

        compiler_mode = "deterministic_offline_fallback"
        s2_receipt: dict[str, Any] = {
            "mode": compiler_mode,
            "provider_id": None,
            "reason": "no_s2_provider_configured",
        }

        if s2_provider is not None:
            provider_id = getattr(s2_provider, "provider_id", type(s2_provider).__name__)
            try:
                if s2_provider.is_available():
                    request = MultimodalS2Request(
                        prompt=(
                            f"Verify compiled smartscript.v2 plan '{pack['plan_id']}' "
                            f"for intent '{intent or pack_name}' "
                            f"({len(pack['nodes'])} nodes, av_sha256={resolved_av.sha256})."
                        ),
                        metadata={
                            "plan_id": pack["plan_id"],
                            "av_evidence_sha256": resolved_av.sha256,
                            "step_count": len(pack["nodes"]),
                        },
                    )
                    response = s2_provider.invoke(request)
                    if response.status == "ok":
                        compiler_mode = "s2_live"
                        s2_receipt = response.to_dict()
                    else:
                        s2_receipt = {
                            "mode": compiler_mode,
                            "provider_id": provider_id,
                            "reason": f"s2_non_ok_status:{response.status}",
                            "error": response.error,
                        }
                else:
                    s2_receipt = {
                        "mode": compiler_mode,
                        "provider_id": provider_id,
                        "reason": "s2_provider_unavailable",
                    }
            except (S2ProviderError, OSError, RuntimeError, ValueError) as exc:
                s2_receipt = {
                    "mode": compiler_mode,
                    "provider_id": provider_id,
                    "reason": f"s2_fallback_on_error:{type(exc).__name__}",
                    "error": str(exc),
                }

        metadata = pack.setdefault("metadata", {})
        metadata["compiler_mode"] = compiler_mode
        metadata["intent"] = str(intent or "")
        metadata["av_evidence"] = resolved_av.to_dict()
        if resolved_jev:
            metadata["jev_feedback"] = resolved_jev

        is_valid, reason = validate_smartscript_v2_pack(pack)
        if not is_valid or pack.get("schema_version") != SMARTSCRIPT_SCHEMA_VERSION:
            raise ValueError(f"Compiled smartscript.v2 pack failed validation: {reason}")

        sha256 = compute_artifact_sha256(pack)

        artifact_path: Path | None = None
        if output_dir is not None:
            resolved_slug = _slugify(capability_id or pack["plan_id"], fallback="smartscript_pack")
            artifact_path = _atomic_write_json(
                Path(output_dir) / f"{resolved_slug}.smartscript.v2.json",
                pack,
            )

        promoted_entry: CapabilityEntry | None = None
        if index_path is not None:
            index = CapabilityIndex(Path(index_path))
            index.load()
            promoted_entry = index.promote(
                pack,
                capability_id=capability_id,
                intent=intent,
                artifact_path=artifact_path,
                tags=tags,
                metadata={
                    "compiler_mode": compiler_mode,
                    "av_evidence_sha256": resolved_av.sha256,
                },
            )

        return CompilationResult(
            pack=pack,
            sha256=sha256,
            compiler_mode=compiler_mode,
            av_evidence=resolved_av,
            s2_receipt=s2_receipt,
            jev_feedback=resolved_jev,
            artifact_path=artifact_path,
            promoted_entry=promoted_entry,
        )

    def replay_smartscript(
        self,
        pack: Mapping[str, Any],
        *,
        runtime_state: Mapping[str, Any] | None = None,
        step_executor: Callable[[dict[str, Any], Mapping[str, Any]], Mapping[str, Any]] | None = None,
        step_budget_ms: float = DEFAULT_STEP_BUDGET_MS,
    ) -> ReplayResult:
        """Deterministically replay a ``smartscript.v2`` pack with drift bailout."""
        is_valid, reason = validate_smartscript_v2_pack(pack)
        if not is_valid or pack.get("schema_version") != SMARTSCRIPT_SCHEMA_VERSION:
            raise ValueError(f"Invalid smartscript.v2 pack for replay: {reason}")

        nodes_list = pack.get("nodes") or []
        node_by_id: dict[str, dict[str, Any]] = {
            str(n["id"]): copy.deepcopy(dict(n))
            for n in nodes_list
            if isinstance(n, Mapping) and "id" in n
        }
        topo_order = [str(nid) for nid in (pack.get("topo_order") or [])]

        step_receipts: list[ReplayStepReceipt] = []
        step_latencies_ms: list[float] = []
        replay_start = time.perf_counter()

        for node_id in topo_order:
            node = node_by_id[node_id]
            spec = node.get("spec") if isinstance(node.get("spec"), Mapping) else {}
            action = str(spec.get("action") or node.get("action") or node.get("kind") or "step")
            selector = str(spec.get("selector") or node.get("selector") or "")
            deopt_policy = (
                dict(spec["deopt_policy"])
                if isinstance(spec.get("deopt_policy"), Mapping)
                else (
                    dict(node["deopt_policy"])
                    if isinstance(node.get("deopt_policy"), Mapping)
                    else build_default_deopt_policy()
                )
            )
            escalated_to = str(deopt_policy.get("on_selector_drift") or "escalate_jev_s1")

            step_start = time.perf_counter()
            drift = _check_runtime_drift(node_id, node, runtime_state)
            if drift is not None:
                drift_reason, expected_val, observed_val = drift
                elapsed_ms = (time.perf_counter() - step_start) * 1000.0
                step_latencies_ms.append(elapsed_ms)
                step_receipts.append(
                    ReplayStepReceipt(
                        node_id=node_id,
                        action=action,
                        status="deopt_bailout",
                        latency_ms=elapsed_ms,
                        selector=selector,
                        detail={
                            "reason": drift_reason,
                            "expected": expected_val,
                            "observed": observed_val,
                        },
                    )
                )
                total_ms = (time.perf_counter() - replay_start) * 1000.0
                max_step_ms = max(step_latencies_ms) if step_latencies_ms else 0.0
                return ReplayResult(
                    status="deopt_bailout",
                    steps_executed=len(step_receipts),
                    step_receipts=step_receipts,
                    step_latencies_ms=step_latencies_ms,
                    max_step_ms=max_step_ms,
                    total_ms=total_ms,
                    step_budget_ms=float(step_budget_ms),
                    within_budget=all(ms < step_budget_ms for ms in step_latencies_ms),
                    deopt_bailout={
                        "drifted_node_id": node_id,
                        "reason": drift_reason,
                        "expected": expected_val,
                        "observed": observed_val,
                        "escalated_to": escalated_to,
                        "fail_closed": True,
                        "deopt_policy": deopt_policy,
                    },
                )

            exec_detail: dict[str, Any] = {"ok": True}
            if step_executor is not None:
                raw_out = step_executor(node, runtime_state or {})
                exec_detail = dict(raw_out) if isinstance(raw_out, Mapping) else {"ok": bool(raw_out)}
                if exec_detail.get("drift_detected") or exec_detail.get("ok") is False:
                    elapsed_ms = (time.perf_counter() - step_start) * 1000.0
                    step_latencies_ms.append(elapsed_ms)
                    step_receipts.append(
                        ReplayStepReceipt(
                            node_id=node_id,
                            action=action,
                            status="deopt_bailout",
                            latency_ms=elapsed_ms,
                            selector=selector,
                            detail=exec_detail,
                        )
                    )
                    total_ms = (time.perf_counter() - replay_start) * 1000.0
                    max_step_ms = max(step_latencies_ms) if step_latencies_ms else 0.0
                    return ReplayResult(
                        status="deopt_bailout",
                        steps_executed=len(step_receipts),
                        step_receipts=step_receipts,
                        step_latencies_ms=step_latencies_ms,
                        max_step_ms=max_step_ms,
                        total_ms=total_ms,
                        step_budget_ms=float(step_budget_ms),
                        within_budget=all(ms < step_budget_ms for ms in step_latencies_ms),
                        deopt_bailout={
                            "drifted_node_id": node_id,
                            "reason": str(exec_detail.get("reason") or "executor_drift"),
                            "expected": exec_detail.get("expected", selector),
                            "observed": exec_detail.get("observed"),
                            "escalated_to": escalated_to,
                            "fail_closed": True,
                            "deopt_policy": deopt_policy,
                        },
                    )

            elapsed_ms = (time.perf_counter() - step_start) * 1000.0
            step_latencies_ms.append(elapsed_ms)
            step_receipts.append(
                ReplayStepReceipt(
                    node_id=node_id,
                    action=action,
                    status="ok",
                    latency_ms=elapsed_ms,
                    selector=selector,
                    detail=exec_detail,
                )
            )

        total_ms = (time.perf_counter() - replay_start) * 1000.0
        max_step_ms = max(step_latencies_ms) if step_latencies_ms else 0.0
        return ReplayResult(
            status="ok",
            steps_executed=len(step_receipts),
            step_receipts=step_receipts,
            step_latencies_ms=step_latencies_ms,
            max_step_ms=max_step_ms,
            total_ms=total_ms,
            step_budget_ms=float(step_budget_ms),
            within_budget=all(ms < step_budget_ms for ms in step_latencies_ms),
            deopt_bailout=None,
        )


__all__ = [
    "DEFAULT_STEP_BUDGET_MS",
    "CompilationResult",
    "GhostHandsSmartScriptCompiler",
    "ReplayResult",
    "ReplayStepReceipt",
    "TemporalAVEvidence",
    "extract_temporal_av_evidence",
]
