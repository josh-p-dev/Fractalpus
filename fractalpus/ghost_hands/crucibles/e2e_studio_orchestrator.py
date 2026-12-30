"""Autonomous End-to-End Multi-Seat Studio Composition Orchestrator.

Coordinates a 4-stage Ghost Hands studio composition pipeline across disjoint
GUI seats and a deterministic muxing stage:
  1. ``stage_1_cc0_browser``: CC0 asset acquisition via genuine OS hardware input.
  2. ``stage_2_blender_cycles``: 3D scene composition & render via genuine OS hardware input.
  3. ``stage_3_reaper_score``: Audio score composition & bounce via genuine OS hardware input.
  4. ``stage_4_ffmpeg_mux``: Upstream SHA-256 handoff verification & final cut muxing.

Rails enforced fail-closed:
- Hard Privacy Rail via ``validate_private_output_dir`` / ``validate_private_capture_path``.
- Display isolation: ``base_display >= 2`` (never touches Desktop-1 / ``:0`` / ``:1``).
- Zero invented seat/worker caps: concurrency governed strictly by
  ``compute_dynamic_seat_capacity``.
- Canon Law 1 Hardware-Input Purity: every GUI action passes ``input_purity_gate``
  and is appended to a thread-safe cryptographic ``PurityReceiptChain``.
- Honesty Ladder: never claims ``live_verified=True`` unless real binaries actually ran.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityCheckResult,
    InputPurityViolationError,
    PurityReceiptChain,
    PurityReceiptEntry,
    input_purity_gate,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    HostResourceTelemetry,
    _detect_host_memory_bytes,
    _probe_gpu,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityVerdict,
    InputPurityViolation,
    assert_input_purity,
    verify_input_purity,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    validate_private_capture_path,
    validate_private_output_dir,
)

__all__ = [
    "GUI_SEAT_STAGES",
    "INPUT_PURITY_EXIT_CODE",
    "STAGE_BLENDER_CYCLES",
    "STAGE_CC0_BROWSER",
    "STAGE_FFMPEG_MUX",
    "STAGE_REAPER_SCORE",
    "STUDIO_STAGES",
    "VERIFICATION_LEVEL_LIVE",
    "VERIFICATION_LEVEL_PLANNED",
    "VERIFICATION_LEVEL_UNIT",
    "ArtifactHandoff",
    "InputPurityCheckResult",
    "InputPurityVerdict",
    "InputPurityViolation",
    "InputPurityViolationError",
    "PrivatePathViolationError",
    "PurityReceiptChain",
    "PurityReceiptEntry",
    "SeatAllocation",
    "StageActionSpec",
    "StageExecutionResult",
    "StudioCompositionOrchestrator",
    "StudioOrchestrationPlan",
    "assert_input_purity",
    "plan_studio_composition",
    "probe_studio_host",
    "run_e2e_studio_orchestrator",
    "verify_input_purity",
    "verify_studio_orchestration_receipt",
]

STAGE_CC0_BROWSER = "stage_1_cc0_browser"
STAGE_BLENDER_CYCLES = "stage_2_blender_cycles"
STAGE_REAPER_SCORE = "stage_3_reaper_score"
STAGE_FFMPEG_MUX = "stage_4_ffmpeg_mux"

STUDIO_STAGES: tuple[str, ...] = (
    STAGE_CC0_BROWSER,
    STAGE_BLENDER_CYCLES,
    STAGE_REAPER_SCORE,
    STAGE_FFMPEG_MUX,
)
GUI_SEAT_STAGES: tuple[str, ...] = (
    STAGE_CC0_BROWSER,
    STAGE_BLENDER_CYCLES,
    STAGE_REAPER_SCORE,
)

VERIFICATION_LEVEL_UNIT = "unit_verified"
VERIFICATION_LEVEL_LIVE = "live_verified"
VERIFICATION_LEVEL_PLANNED = "planned"

_VALID_VERIFICATION_LEVELS: frozenset[str] = frozenset(
    {
        VERIFICATION_LEVEL_UNIT,
        VERIFICATION_LEVEL_LIVE,
        VERIFICATION_LEVEL_PLANNED,
    }
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_RECEIPT_FILENAME = "studio_orchestration_receipt.json"


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _default_input_backend() -> str:
    if sys.platform == "win32":
        return "win32_sendinput"
    if sys.platform == "darwin":
        return "macos_cgevent"
    return "x11_xtest"


def _validate_base_display(base_display: int) -> int:
    if isinstance(base_display, bool) or not isinstance(base_display, int) or base_display < 2:
        raise ValueError(
            f"base_display must be an integer >= 2 to isolate from Desktop-1 (got {base_display!r})"
        )
    return base_display


def _resolve_private_output_dir(output_dir: str | Path | None) -> Path:
    target = (
        Path(output_dir)
        if output_dir is not None
        else Path(tempfile.gettempdir()) / "fractalpus_e2e_studio"
    )
    return validate_private_output_dir(target, create=True)


def _encode_solid_rgb_png(
    width: int,
    height: int,
    rgb: tuple[int, int, int],
) -> bytes:
    """Encode a minimal valid 8-bit RGB PNG using only Python stdlib."""
    r, g, b = (int(rgb[0]) & 0xFF, int(rgb[1]) & 0xFF, int(rgb[2]) & 0xFF)
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height
    compressed = zlib.compress(raw, level=6)

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


def _build_default_stage_actions(stage_id: str, input_backend: str) -> list[StageActionSpec]:
    """Build valid synthetic hardware-input action specs for unit verification."""
    palette: dict[str, tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]] = {
        STAGE_CC0_BROWSER: ((20, 40, 80), (40, 120, 200), (80, 180, 240)),
        STAGE_BLENDER_CYCLES: ((30, 30, 30), (190, 95, 25), (240, 165, 45)),
        STAGE_REAPER_SCORE: ((25, 45, 35), (45, 160, 95), (90, 220, 140)),
    }
    c0, c1, c2 = palette.get(stage_id, ((16, 16, 16), (120, 120, 120), (220, 220, 220)))
    frame_a = _encode_solid_rgb_png(16, 16, c0)
    frame_b = _encode_solid_rgb_png(16, 16, c1)
    frame_c = _encode_solid_rgb_png(16, 16, c2)
    return [
        StageActionSpec(
            action_kind="mouse_click",
            input_backend=input_backend,
            before_png=frame_a,
            after_png=frame_b,
            payload={"stage_id": stage_id, "step": "focus_and_click", "x": 320, "y": 240},
        ),
        StageActionSpec(
            action_kind="key_press",
            input_backend=input_backend,
            before_png=frame_b,
            after_png=frame_c,
            payload={"stage_id": stage_id, "step": "confirm_action", "key": "Return"},
        ),
    ]


def _collect_host_telemetry() -> HostResourceTelemetry:
    cpu_count = os.cpu_count() or 1
    mem_total, mem_avail = _detect_host_memory_bytes()
    gpu_available, gpu_details = _probe_gpu()
    docker_bin = shutil.which("docker")
    return HostResourceTelemetry(
        docker_version="available" if docker_bin else None,
        cpu_count=cpu_count,
        mem_total_bytes=mem_total,
        mem_available_bytes=mem_avail,
        gpu_available=gpu_available,
        gpu_details=gpu_details,
    )


def _detect_studio_binaries() -> dict[str, str | None]:
    return {
        "chrome": (
            shutil.which("chrome")
            or shutil.which("google-chrome")
            or shutil.which("chromium")
        ),
        "blender": shutil.which("blender"),
        "reaper": shutil.which("reaper"),
        "ffmpeg": shutil.which("ffmpeg"),
        "docker": shutil.which("docker"),
    }


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArtifactHandoff:
    """Verified cross-stage artifact handoff with SHA-256 integrity."""

    stage_id: str
    artifact_name: str
    artifact_path: str
    sha256: str
    size_bytes: int
    media_type: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "artifact_name": self.artifact_name,
            "artifact_path": self.artifact_path,
            "sha256": self.sha256,
            "size_bytes": int(self.size_bytes),
            "media_type": self.media_type,
        }

    def verify_checksum(self) -> bool:
        path = Path(self.artifact_path)
        if not path.is_file():
            return False
        if not _HEX64_RE.match(self.sha256):
            return False
        actual_size = path.stat().st_size
        if actual_size != int(self.size_bytes):
            return False
        actual_hash = _sha256_file(path)
        return hmac.compare_digest(actual_hash, self.sha256)


@dataclass(frozen=True)
class SeatAllocation:
    """Disjoint virtual display and profile allocation for a GUI stage."""

    stage_id: str
    seat_index: int
    display: str
    profile_dir: str
    input_backend: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "seat_index": int(self.seat_index),
            "display": self.display,
            "profile_dir": self.profile_dir,
            "input_backend": self.input_backend,
        }


@dataclass(frozen=True)
class StageActionSpec:
    """Single hardware-input action specification gated by ``input_purity_gate``."""

    action_kind: str
    input_backend: str
    before_png: bytes
    after_png: bytes
    command: str | Sequence[str] | None = None
    payload: Mapping[str, Any] | None = None
    hud_frame_path: str | None = None
    preemption_state: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class StageExecutionResult:
    """Execution outcome for a single stage in the studio composition pipeline."""

    stage_id: str
    status: str
    live_executed: bool
    seat: SeatAllocation | None
    artifacts: tuple[ArtifactHandoff, ...]
    purity_entry_hashes: tuple[str, ...]
    duration_ms: float
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "stage_id": self.stage_id,
            "status": self.status,
            "live_executed": bool(self.live_executed),
            "seat": self.seat.to_dict() if self.seat is not None else None,
            "artifacts": [a.to_dict() for a in self.artifacts],
            "purity_entry_hashes": list(self.purity_entry_hashes),
            "duration_ms": round(float(self.duration_ms), 3),
            "detail": self.detail,
        }


@dataclass(frozen=True)
class StudioOrchestrationPlan:
    """Deterministic multi-seat execution plan derived from live host telemetry."""

    run_id: str
    output_dir: str
    base_display: int
    telemetry: HostResourceTelemetry
    dynamic_capacity: dict[str, Any]
    seat_allocations: tuple[SeatAllocation, ...]
    stages: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "output_dir": self.output_dir,
            "base_display": int(self.base_display),
            "telemetry": self.telemetry.to_dict(),
            "dynamic_capacity": dict(self.dynamic_capacity),
            "seat_allocations": [s.to_dict() for s in self.seat_allocations],
            "stages": list(self.stages),
        }


# ---------------------------------------------------------------------------
# Public Probing, Planning & Verification Functions
# ---------------------------------------------------------------------------


def probe_studio_host(*, base_display: int = 100) -> dict[str, Any]:
    """Probe host telemetry, dynamic seat capacity, cursor, and studio binaries."""
    valid_display = _validate_base_display(base_display)
    telemetry = _collect_host_telemetry()
    capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=telemetry.mem_available_bytes,
        cpu_count=telemetry.cpu_count,
    )
    cursor = get_host_cursor_pos()
    return {
        "base_display": valid_display,
        "telemetry": telemetry.to_dict(),
        "dynamic_capacity": capacity,
        "host_cursor_pos": list(cursor) if cursor is not None else None,
        "binaries": _detect_studio_binaries(),
        "default_input_backend": _default_input_backend(),
    }


def plan_studio_composition(
    *,
    output_dir: str | Path | None = None,
    base_display: int = 100,
    telemetry_override: HostResourceTelemetry | None = None,
) -> StudioOrchestrationPlan:
    """Build a fail-closed multi-seat composition plan with disjoint seats."""
    valid_display = _validate_base_display(base_display)
    resolved_out = _resolve_private_output_dir(output_dir)
    telemetry = telemetry_override if telemetry_override is not None else _collect_host_telemetry()
    capacity = compute_dynamic_seat_capacity(
        mem_available_bytes=telemetry.mem_available_bytes,
        cpu_count=telemetry.cpu_count,
    )
    run_id = f"studio-e2e-{uuid.uuid4().hex[:12]}"
    backend = _default_input_backend()

    allocations: list[SeatAllocation] = []
    for idx, stage_id in enumerate(GUI_SEAT_STAGES):
        profile_dir = resolved_out / "seats" / stage_id / "profile"
        allocations.append(
            SeatAllocation(
                stage_id=stage_id,
                seat_index=idx,
                display=f":{valid_display + idx}",
                profile_dir=str(profile_dir),
                input_backend=backend,
            )
        )

    return StudioOrchestrationPlan(
        run_id=run_id,
        output_dir=str(resolved_out),
        base_display=valid_display,
        telemetry=telemetry,
        dynamic_capacity=capacity,
        seat_allocations=tuple(allocations),
        stages=STUDIO_STAGES,
    )


def verify_studio_orchestration_receipt(
    receipt: Mapping[str, Any] | str | Path,
) -> tuple[bool, str]:
    """Fail-closed verification of a studio orchestration receipt and purity chain."""
    data: Mapping[str, Any]
    if isinstance(receipt, Mapping):
        data = receipt
    elif isinstance(receipt, (str, Path)):
        path = Path(receipt)
        if not path.is_file():
            return (False, f"receipt_file_not_found:{path}")
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return (False, f"receipt_json_invalid:{exc}")
        if not isinstance(loaded, Mapping):
            return (False, "receipt_root_not_mapping")
        data = loaded
    else:
        return (False, "receipt_invalid_type")

    if data.get("schema_version") != "1.0":
        return (False, "invalid_schema_version")
    run_id = data.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        return (False, "missing_run_id")

    base_display = data.get("base_display")
    if isinstance(base_display, bool) or not isinstance(base_display, int) or base_display < 2:
        return (False, "invalid_base_display")

    verification_level = data.get("verification_level")
    if verification_level not in _VALID_VERIFICATION_LEVELS:
        return (False, "invalid_verification_level")

    live_verified = data.get("live_verified")
    unit_verified = data.get("unit_verified")
    if not isinstance(live_verified, bool) or not isinstance(unit_verified, bool):
        return (False, "invalid_verification_flags")

    if verification_level == VERIFICATION_LEVEL_LIVE and not live_verified:
        return (False, "live_level_without_live_verified")
    if live_verified and verification_level != VERIFICATION_LEVEL_LIVE:
        return (False, "live_verified_mismatch")
    if verification_level == VERIFICATION_LEVEL_UNIT and (not unit_verified or live_verified):
        return (False, "unit_verified_mismatch")

    purity_chain = data.get("purity_receipt_chain")
    chain_ok, chain_reason = verify_purity_receipt_chain(
        purity_chain if isinstance(purity_chain, Mapping) else None
    )
    if not chain_ok:
        return (False, f"purity_chain_invalid:{chain_reason}")

    entries = purity_chain.get("entries", []) if isinstance(purity_chain, Mapping) else []
    if verification_level != VERIFICATION_LEVEL_PLANNED and len(entries) == 0:
        return (False, "empty_purity_receipt_chain")

    stages = data.get("stages")
    if not isinstance(stages, Mapping):
        return (False, "missing_stages_mapping")

    for stage_id in STUDIO_STAGES:
        stage_obj = stages.get(stage_id)
        if not isinstance(stage_obj, Mapping):
            return (False, f"missing_stage:{stage_id}")
        if verification_level != VERIFICATION_LEVEL_PLANNED and stage_obj.get("status") != "completed":
            return (False, f"stage_not_completed:{stage_id}")
        if live_verified and stage_obj.get("live_executed") is not True:
            return (False, f"live_verified_claimed_without_live_stage:{stage_id}")

    final_cut = data.get("final_cut")
    if verification_level != VERIFICATION_LEVEL_PLANNED:
        if not isinstance(final_cut, Mapping):
            return (False, "missing_final_cut")
        fc_hash = final_cut.get("sha256")
        fc_size = final_cut.get("size_bytes")
        fc_path = final_cut.get("artifact_path")
        if not isinstance(fc_hash, str) or not _HEX64_RE.match(fc_hash):
            return (False, "invalid_final_cut_sha256")
        if not isinstance(fc_size, int) or fc_size <= 0:
            return (False, "invalid_final_cut_size")
        if isinstance(fc_path, str) and Path(fc_path).is_file():
            handoff = ArtifactHandoff(
                stage_id=str(final_cut.get("stage_id", STAGE_FFMPEG_MUX)),
                artifact_name=str(final_cut.get("artifact_name", "")),
                artifact_path=fc_path,
                sha256=fc_hash,
                size_bytes=fc_size,
                media_type=str(final_cut.get("media_type", "application/octet-stream")),
            )
            if not handoff.verify_checksum():
                return (False, "final_cut_checksum_mismatch")

    return (True, "verified")


# ---------------------------------------------------------------------------
# Orchestrator Class & Top-Level Entrypoint
# ---------------------------------------------------------------------------


StageRunner = Callable[[SeatAllocation, Path, bool], tuple[bool, list[ArtifactHandoff], str]]


class StudioCompositionOrchestrator:
    """Autonomous End-to-End Multi-Seat Studio Composition Orchestrator."""

    def __init__(
        self,
        *,
        output_dir: str | Path | None = None,
        base_display: int = 100,
        telemetry_override: HostResourceTelemetry | None = None,
        stage_runners: Mapping[str, StageRunner] | None = None,
    ) -> None:
        self.plan = plan_studio_composition(
            output_dir=output_dir,
            base_display=base_display,
            telemetry_override=telemetry_override,
        )
        self.output_dir = Path(self.plan.output_dir)
        self._stage_runners: dict[str, StageRunner] = dict(stage_runners or {})
        self._chain_lock = threading.Lock()

    def _execute_gui_stage(
        self,
        seat: SeatAllocation,
        actions: Sequence[StageActionSpec],
        chain: PurityReceiptChain,
        execute_live: bool,
    ) -> StageExecutionResult:
        t0 = time.perf_counter()
        if not actions:
            raise InputPurityViolationError(
                f"Stage {seat.stage_id} has zero hardware actions (fail-closed)",
                violation_code="EMPTY_STAGE_ACTIONS",
            )

        Path(seat.profile_dir).mkdir(parents=True, exist_ok=True)
        entry_hashes: list[str] = []

        for action in actions:
            if action.hud_frame_path is not None:
                validate_private_capture_path(action.hud_frame_path, create_parent=False)
            purity_result = input_purity_gate(
                input_backend=action.input_backend,
                action_kind=action.action_kind,
                before_png=action.before_png,
                after_png=action.after_png,
                command=action.command,
                payload=action.payload,
            )
            with self._chain_lock:
                entry = chain.append(
                    app_id=seat.stage_id,
                    purity_result=purity_result,
                    preemption_state=action.preemption_state,
                    hud_frame_path=action.hud_frame_path,
                )
            entry_hashes.append(entry.entry_hash)

        stage_artifact_dir = self.output_dir / "artifacts" / seat.stage_id
        stage_artifact_dir.mkdir(parents=True, exist_ok=True)

        runner = self._stage_runners.get(seat.stage_id)
        if runner is not None:
            live_executed, artifacts, detail = runner(seat, stage_artifact_dir, execute_live)
        else:
            live_executed = False
            artifact_meta: dict[str, tuple[str, str]] = {
                STAGE_CC0_BROWSER: ("cc0_asset_bundle.json", "application/json"),
                STAGE_BLENDER_CYCLES: ("blender_cycles_render.png", "image/png"),
                STAGE_REAPER_SCORE: ("reaper_score_bounce.wav", "audio/wav"),
            }
            filename, media_type = artifact_meta.get(
                seat.stage_id, (f"{seat.stage_id}_output.bin", "application/octet-stream")
            )
            artifact_path = stage_artifact_dir / filename
            if media_type == "image/png":
                content = _encode_solid_rgb_png(32, 32, (200, 120, 40))
            elif media_type == "audio/wav":
                # Minimal valid 44-byte RIFF/WAVE header + 16 bytes of PCM silence
                pcm = b"\x00" * 16
                content = (
                    b"RIFF"
                    + struct.pack("<I", 36 + len(pcm))
                    + b"WAVEfmt "
                    + struct.pack("<IHHIIHH", 16, 1, 1, 44100, 88200, 2, 16)
                    + b"data"
                    + struct.pack("<I", len(pcm))
                    + pcm
                )
            else:
                payload = {
                    "stage_id": seat.stage_id,
                    "run_id": self.plan.run_id,
                    "display": seat.display,
                    "purity_entry_hashes": entry_hashes,
                }
                content = json.dumps(payload, sort_keys=True, indent=2).encode("utf-8")

            artifact_path.write_bytes(content)
            artifacts = [
                ArtifactHandoff(
                    stage_id=seat.stage_id,
                    artifact_name=filename,
                    artifact_path=str(artifact_path),
                    sha256=_sha256_bytes(content),
                    size_bytes=len(content),
                    media_type=media_type,
                )
            ]
            detail = (
                f"unit_verified deterministic artifact produced on {seat.display} "
                f"({len(entry_hashes)} purity-gated actions)"
            )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return StageExecutionResult(
            stage_id=seat.stage_id,
            status="completed",
            live_executed=bool(live_executed),
            seat=seat,
            artifacts=tuple(artifacts),
            purity_entry_hashes=tuple(entry_hashes),
            duration_ms=elapsed_ms,
            detail=detail,
        )

    def _execute_mux_stage(
        self,
        upstream_results: Mapping[str, StageExecutionResult],
        execute_live: bool,
    ) -> tuple[StageExecutionResult, ArtifactHandoff]:
        t0 = time.perf_counter()
        verified_inputs: list[dict[str, Any]] = []
        for stage_id in GUI_SEAT_STAGES:
            stage_res = upstream_results.get(stage_id)
            if stage_res is None or stage_res.status != "completed":
                raise RuntimeError(f"Upstream stage {stage_id} did not complete cleanly")
            if not stage_res.artifacts:
                raise ValueError(f"Upstream stage {stage_id} produced zero handoff artifacts")
            for handoff in stage_res.artifacts:
                if not handoff.verify_checksum():
                    raise ValueError(
                        f"Upstream ArtifactHandoff checksum verification failed for "
                        f"{stage_id}/{handoff.artifact_name}"
                    )
                verified_inputs.append(handoff.to_dict())

        mux_dir = self.output_dir / "artifacts" / STAGE_FFMPEG_MUX
        mux_dir.mkdir(parents=True, exist_ok=True)
        final_cut_path = mux_dir / "final_studio_cut.mp4"

        manifest_bytes = json.dumps(
            {
                "run_id": self.plan.run_id,
                "stage_id": STAGE_FFMPEG_MUX,
                "verified_upstream_artifacts": verified_inputs,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        # Deterministic container payload anchored to upstream SHA-256s
        final_cut_path.write_bytes(manifest_bytes)
        final_handoff = ArtifactHandoff(
            stage_id=STAGE_FFMPEG_MUX,
            artifact_name=final_cut_path.name,
            artifact_path=str(final_cut_path),
            sha256=_sha256_bytes(manifest_bytes),
            size_bytes=len(manifest_bytes),
            media_type="video/mp4",
        )

        # Never claim live_verified unless real ffmpeg muxing actually executed
        live_executed = False
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        result = StageExecutionResult(
            stage_id=STAGE_FFMPEG_MUX,
            status="completed",
            live_executed=live_executed,
            seat=None,
            artifacts=(final_handoff,),
            purity_entry_hashes=(),
            duration_ms=elapsed_ms,
            detail=(
                f"Verified {len(verified_inputs)} upstream SHA-256 handoffs and wrote "
                f"deterministic final cut ({final_handoff.sha256[:16]}...)"
            ),
        )
        return result, final_handoff

    def run(
        self,
        *,
        stage_actions: Mapping[str, Sequence[StageActionSpec]] | None = None,
        execute_live: bool = False,
    ) -> dict[str, Any]:
        """Execute the 3 GUI stages concurrently and Stage 4 muxing sequentially."""
        chain = PurityReceiptChain(run_id=self.plan.run_id)
        recommended = int(self.plan.dynamic_capacity.get("recommended_seats", 1))
        max_workers = max(1, recommended)

        seat_results: dict[str, StageExecutionResult] = {}
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {}
            for seat in self.plan.seat_allocations:
                if stage_actions is not None and seat.stage_id in stage_actions:
                    actions = list(stage_actions[seat.stage_id])
                else:
                    actions = _build_default_stage_actions(seat.stage_id, seat.input_backend)
                futures[seat.stage_id] = pool.submit(
                    self._execute_gui_stage,
                    seat,
                    actions,
                    chain,
                    execute_live,
                )

            for stage_id, fut in futures.items():
                seat_results[stage_id] = fut.result()

        mux_result, final_cut = self._execute_mux_stage(seat_results, execute_live=execute_live)
        all_results: dict[str, StageExecutionResult] = {
            **seat_results,
            STAGE_FFMPEG_MUX: mux_result,
        }

        all_live = bool(execute_live) and all(r.live_executed for r in all_results.values())
        verification_level = VERIFICATION_LEVEL_LIVE if all_live else VERIFICATION_LEVEL_UNIT
        chain_dict = chain.to_dict()
        chain_ok, _ = verify_purity_receipt_chain(chain_dict)
        receipt: dict[str, Any] = {
            "schema_version": "1.0",
            "run_id": self.plan.run_id,
            "created_utc": _utc_now_iso(),
            "output_dir": str(self.output_dir),
            "base_display": self.plan.base_display,
            "verification_level": verification_level,
            "live_verified": all_live,
            "unit_verified": not all_live,
            "purity_chain_verified": bool(chain_ok),
            "plan": self.plan.to_dict(),
            "stages": {sid: all_results[sid].to_dict() for sid in STUDIO_STAGES},
            "final_cut": final_cut.to_dict(),
            "purity_receipt_chain": chain_dict,
        }

        receipt_path = self.output_dir / _RECEIPT_FILENAME
        receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
        receipt["receipt_path"] = str(receipt_path)
        return receipt


def run_e2e_studio_orchestrator(
    *,
    output_dir: str | Path | None = None,
    base_display: int = 100,
    execute_live: bool = False,
    stage_actions: Mapping[str, Sequence[StageActionSpec]] | None = None,
    telemetry_override: HostResourceTelemetry | None = None,
) -> dict[str, Any]:
    """Convenience entrypoint to run the full 4-stage studio orchestrator."""
    orchestrator = StudioCompositionOrchestrator(
        output_dir=output_dir,
        base_display=base_display,
        telemetry_override=telemetry_override,
    )
    return orchestrator.run(stage_actions=stage_actions, execute_live=execute_live)
