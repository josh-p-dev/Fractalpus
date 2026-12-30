"""Multi-shot Blender Cycles fight-choreography crucible driven by OS hardware input.

Canon Law 1 & Hard Privacy Rail:
- 100% OS hardware mouse/keyboard/hotkey primitives (``win32_sendinput``,
  ``ghost_hands_cli_sendinput``, ``x11_xtest``, ``wayland_uinput``,
  ``macos_cgevent``) + read-only UIA/window-bounds metadata + packed
  ``jev-1.16.0`` visual grounding.
- Zero banned shortcuts (``blender --background``, ``--python``, ``bpy``,
  ``WM_SETTEXT``, non-hardware backends/actions, or zero pixel delta).
- All captures and renders stay strictly inside local gitignored
  ``.ops/captures/``.
- Zero invented concurrency caps: concurrency is governed strictly by real OS
  headroom (available RAM, GPU VRAM, CPU load, and rate-limit backpressure).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import json
import math
import os
import struct
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.app_crucible import resolve_crucible_capture_dir
from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    BANNED_SHORTCUT_PATTERNS,
    VALID_HARDWARE_ACTIONS,
    VALID_OS_HARDWARE_BACKENDS,
    InputPurityCheckResult,
    InputPurityViolationError,
    PurityReceiptChain,
    input_purity_gate,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.privacy_rail import PrivatePathViolationError

__all__ = [
    "BANNED_SHORTCUT_PATTERNS",
    "VALID_HARDWARE_ACTIONS",
    "VALID_OS_HARDWARE_BACKENDS",
    "BlenderChoreographyReceipt",
    "ChoreographyShot",
    "HardwareActionStep",
    "InputPurityCheckResult",
    "InputPurityViolationError",
    "OSHeadroomBudget",
    "PrivatePathViolationError",
    "ShotCoherenceReceipt",
    "build_hardware_action_plan",
    "compute_os_headroom_concurrency",
    "default_fight_choreography_shots",
    "enforce_canon_law_1_blender_gate",
    "resolve_blender_capture_dir",
    "run_blender_cycles_choreography",
    "verify_shot_coherence",
]

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_DEFAULT_FRAME_SIZE = (64, 36)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_valid_png(data: bytes | None) -> bool:
    return (
        isinstance(data, (bytes, bytearray))
        and len(data) >= 24
        and bytes(data[:8]) == _PNG_SIGNATURE
    )


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _synthesize_png(
    seed: int,
    *,
    width: int = _DEFAULT_FRAME_SIZE[0],
    height: int = _DEFAULT_FRAME_SIZE[1],
) -> bytes:
    """Create a small deterministic RGB PNG frame with distinct visual content per seed."""
    r_base = (37 * seed + 29) & 0xFF
    g_base = (73 * seed + 61) & 0xFF
    b_base = (109 * seed + 97) & 0xFF
    bar_x = (seed * 7) % max(1, width - 8)
    raw_rows = bytearray()
    for y in range(height):
        raw_rows.append(0)  # filter byte: None
        for x in range(width):
            if bar_x <= x < bar_x + 8 and 4 <= y < height - 4:
                raw_rows.extend((255 - r_base, (g_base + 120) & 0xFF, 255 - b_base))
            else:
                r = (r_base + (x * 3) + y) & 0xFF
                g = (g_base + x + (y * 2)) & 0xFF
                b = (b_base + ((x ^ y) * 5)) & 0xFF
                raw_rows.extend((r, g, b))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw_rows), level=6)
    return _PNG_SIGNATURE + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _probe_available_ram_mb() -> float | None:
    """Best-effort OS probe for available system RAM in MiB."""
    try:
        if os.name == "nt":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return float(stat.ullAvailPhys) / (1024.0 * 1024.0)
            return None
        if hasattr(os, "sysconf"):
            pages = os.sysconf("SC_AVPHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            if pages > 0 and page_size > 0:
                return (float(pages) * float(page_size)) / (1024.0 * 1024.0)
    except (OSError, AttributeError, ValueError):
        return None
    return None


@dataclass(frozen=True)
class ChoreographyShot:
    """Specification of a single Blender Cycles fight-choreography shot."""

    shot_id: str
    title: str
    camera_rig: str
    focal_length_mm: float
    frame_start: int
    frame_end: int
    keyframe_notes: str
    lighting_preset: str
    render_samples: int = 64

    def to_dict(self) -> dict[str, Any]:
        return {
            "shot_id": self.shot_id,
            "title": self.title,
            "camera_rig": self.camera_rig,
            "focal_length_mm": float(self.focal_length_mm),
            "frame_start": int(self.frame_start),
            "frame_end": int(self.frame_end),
            "keyframe_notes": self.keyframe_notes,
            "lighting_preset": self.lighting_preset,
            "render_samples": int(self.render_samples),
        }


@dataclass(frozen=True)
class HardwareActionStep:
    """A single genuine OS hardware input step for driving Blender GUI."""

    step_index: int
    shot_id: str
    phase: str
    input_backend: str
    action_kind: str
    description: str
    parameters: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": int(self.step_index),
            "shot_id": self.shot_id,
            "phase": self.phase,
            "input_backend": self.input_backend,
            "action_kind": self.action_kind,
            "description": self.description,
            "parameters": dict(self.parameters),
        }


@dataclass(frozen=True)
class OSHeadroomBudget:
    """OS headroom-governed concurrency budget with zero invented static caps."""

    requested: int
    effective_concurrency: int
    ram_available_mb: float | None
    cpu_load_pct: float | None
    gpu_vram_available_mb: float | None
    retry_after_s: float
    rate_limited: bool
    governor_reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested": int(self.requested),
            "effective_concurrency": int(self.effective_concurrency),
            "ram_available_mb": (
                None if self.ram_available_mb is None else round(float(self.ram_available_mb), 2)
            ),
            "cpu_load_pct": (
                None if self.cpu_load_pct is None else round(float(self.cpu_load_pct), 2)
            ),
            "gpu_vram_available_mb": (
                None
                if self.gpu_vram_available_mb is None
                else round(float(self.gpu_vram_available_mb), 2)
            ),
            "retry_after_s": round(float(self.retry_after_s), 3),
            "rate_limited": bool(self.rate_limited),
            "governor_reason": self.governor_reason,
        }


@dataclass(frozen=True)
class ShotCoherenceReceipt:
    """Per-shot visual coherence and render artifact verification receipt."""

    shot_id: str
    prev_shot_id: str | None
    render_path: str
    render_exists: bool
    render_sha256: str
    prev_sha256: str | None
    curr_sha256: str
    coherent: bool
    pixel_distinct: bool
    jev_model_id: str
    jev_grounding: dict[str, Any]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "shot_id": self.shot_id,
            "prev_shot_id": self.prev_shot_id,
            "render_path": self.render_path,
            "render_exists": bool(self.render_exists),
            "render_sha256": self.render_sha256,
            "prev_sha256": self.prev_sha256,
            "curr_sha256": self.curr_sha256,
            "coherent": bool(self.coherent),
            "pixel_distinct": bool(self.pixel_distinct),
            "jev_model_id": self.jev_model_id,
            "jev_grounding": dict(self.jev_grounding),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class BlenderChoreographyReceipt:
    """Full receipt returned by :func:`run_blender_cycles_choreography`."""

    run_id: str
    created_utc: str
    dry_run: bool
    live_verified: bool
    input_backend: str
    capture_dir: str
    shots: tuple[ChoreographyShot, ...]
    action_plan: tuple[HardwareActionStep, ...]
    headroom_budget: OSHeadroomBudget
    coherence_receipts: tuple[ShotCoherenceReceipt, ...]
    purity_chain: dict[str, Any]
    purity_chain_verified: bool
    purity_chain_reason: str
    jev_model_id: str
    ok: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "created_utc": self.created_utc,
            "dry_run": bool(self.dry_run),
            "live_verified": bool(self.live_verified),
            "input_backend": self.input_backend,
            "capture_dir": self.capture_dir,
            "shots": [s.to_dict() for s in self.shots],
            "action_plan": [a.to_dict() for a in self.action_plan],
            "headroom_budget": self.headroom_budget.to_dict(),
            "coherence_receipts": [c.to_dict() for c in self.coherence_receipts],
            "purity_chain": dict(self.purity_chain),
            "purity_chain_verified": bool(self.purity_chain_verified),
            "purity_chain_reason": self.purity_chain_reason,
            "jev_model_id": self.jev_model_id,
            "ok": bool(self.ok),
        }


def default_fight_choreography_shots() -> tuple[ChoreographyShot, ...]:
    """Return 3 photorealistic Blender Cycles fight-choreography shots."""
    return (
        ChoreographyShot(
            shot_id="shot_01_establishing_clash",
            title="Establishing Courtyard Standoff",
            camera_rig="crane_dolly_wide",
            focal_length_mm=35.0,
            frame_start=1,
            frame_end=48,
            keyframe_notes="Guard raises blade; opponent steps into rim-lit frame center.",
            lighting_preset="cycles_rain_key_rim",
            render_samples=64,
        ),
        ChoreographyShot(
            shot_id="shot_02_parry_whip_pan",
            title="Mid-Range Parry Whip Pan",
            camera_rig="handheld_orbit_rig",
            focal_length_mm=50.0,
            frame_start=49,
            frame_end=96,
            keyframe_notes="High-speed sword parry spark burst with 180-degree whip pan follow.",
            lighting_preset="cycles_spark_high_contrast",
            render_samples=96,
        ),
        ChoreographyShot(
            shot_id="shot_03_finishing_low_angle",
            title="Low-Angle Impact Hold",
            camera_rig="low_track_hero_cam",
            focal_length_mm=85.0,
            frame_start=97,
            frame_end=144,
            keyframe_notes="Low-angle recoil settle, cape follow-through, volumetric dust drift.",
            lighting_preset="cycles_backlit_volumetric",
            render_samples=128,
        ),
    )


def build_hardware_action_plan(
    shots: Sequence[ChoreographyShot],
    *,
    input_backend: str = "win32_sendinput",
) -> list[HardwareActionStep]:
    """Build a pure OS hardware mouse/keyboard/hotkey action plan for Blender Cycles."""
    if input_backend not in VALID_OS_HARDWARE_BACKENDS:
        raise InputPurityViolationError(
            f"Non-hardware input backend rejected fail-closed: {input_backend!r}. "
            f"Allowed: {sorted(VALID_OS_HARDWARE_BACKENDS)}",
            violation_code="NON_HARDWARE_BACKEND",
        )

    plan: list[HardwareActionStep] = []
    idx = 0
    for shot in shots:
        steps = [
            (
                "scene_assembly",
                "key_chord",
                f"Focus Blender 3D viewport and switch to Cycles camera rig for {shot.shot_id}",
                {"keys": ["ctrl", "alt", "numpad_0"], "camera_rig": shot.camera_rig},
            ),
            (
                "camera_rig",
                "mouse_drag",
                f"Orbit/frame {shot.focal_length_mm}mm camera rig for {shot.shot_id}",
                {
                    "button": "middle",
                    "focal_length_mm": float(shot.focal_length_mm),
                    "lighting_preset": shot.lighting_preset,
                },
            ),
            (
                "keyframe_execution",
                "key_press",
                f"Insert pose & camera keyframes for frames {shot.frame_start}-{shot.frame_end}",
                {"key": "i", "frame_start": shot.frame_start, "frame_end": shot.frame_end},
            ),
            (
                "cycles_render",
                "key_chord",
                f"Trigger Cycles render preview for {shot.shot_id} ({shot.render_samples} samples)",
                {"keys": ["ctrl", "f12"], "render_samples": shot.render_samples},
            ),
        ]
        for phase, action_kind, description, params in steps:
            plan.append(
                HardwareActionStep(
                    step_index=idx,
                    shot_id=shot.shot_id,
                    phase=phase,
                    input_backend=input_backend,
                    action_kind=action_kind,
                    description=description,
                    parameters=params,
                )
            )
            idx += 1
    return plan


def enforce_canon_law_1_blender_gate(
    *,
    input_backend: str,
    action_kind: str,
    before_png: bytes | None,
    after_png: bytes | None,
    command: str | Sequence[str] | None = None,
    payload: Mapping[str, Any] | None = None,
    min_changed_ratio: float = 0.0001,
) -> InputPurityCheckResult:
    """Fail-closed Canon Law 1 gate specialized for Blender Cycles GUI choreography."""
    return input_purity_gate(
        input_backend=input_backend,
        action_kind=action_kind,
        before_png=before_png,
        after_png=after_png,
        command=command,
        payload=payload,
        min_changed_ratio=min_changed_ratio,
    )


def compute_os_headroom_concurrency(
    requested: int,
    *,
    ram_available_mb: float | None = None,
    cpu_load_pct: float | None = None,
    gpu_vram_available_mb: float | None = None,
    retry_after_s: float = 0.0,
    rate_limited: bool = False,
    mb_per_shot_ram: float = 512.0,
    mb_per_shot_vram: float = 256.0,
) -> OSHeadroomBudget:
    """Compute effective shot concurrency from live OS headroom with zero static caps."""
    req = max(1, int(requested))
    reasons: list[str] = []
    candidates: list[int] = [req]

    if rate_limited or float(retry_after_s) > 0.0:
        candidates.append(1)
        reasons.append(f"rate_limited_backoff({float(retry_after_s):.2f}s)")

    if ram_available_mb is not None:
        ram_val = max(0.0, float(ram_available_mb))
        per_shot = max(1.0, float(mb_per_shot_ram))
        ram_slots = max(1, math.floor(ram_val / per_shot))
        candidates.append(ram_slots)
        if ram_slots < req:
            reasons.append(f"ram_headroom({ram_val:.0f}MB/{per_shot:.0f}MB->{ram_slots})")

    if gpu_vram_available_mb is not None:
        vram_val = max(0.0, float(gpu_vram_available_mb))
        per_vram = max(1.0, float(mb_per_shot_vram))
        vram_slots = max(1, math.floor(vram_val / per_vram))
        candidates.append(vram_slots)
        if vram_slots < req:
            reasons.append(f"vram_headroom({vram_val:.0f}MB/{per_vram:.0f}MB->{vram_slots})")

    if cpu_load_pct is not None:
        cpu_val = max(0.0, min(100.0, float(cpu_load_pct)))
        if cpu_val >= 90.0:
            cpu_slots = 1
        else:
            free_fraction = max(0.05, (100.0 - cpu_val) / 100.0)
            cpu_slots = max(1, math.ceil(req * free_fraction))
        candidates.append(cpu_slots)
        if cpu_slots < req:
            reasons.append(f"cpu_load({cpu_val:.1f}%->{cpu_slots})")

    effective = max(1, min(candidates))
    reason = ", ".join(reasons) if reasons else "unconstrained_by_headroom"
    return OSHeadroomBudget(
        requested=req,
        effective_concurrency=effective,
        ram_available_mb=ram_available_mb,
        cpu_load_pct=cpu_load_pct,
        gpu_vram_available_mb=gpu_vram_available_mb,
        retry_after_s=float(retry_after_s),
        rate_limited=bool(rate_limited),
        governor_reason=reason,
    )


def resolve_blender_capture_dir(
    repo_root: str | Path | None = None,
    run_id: str | None = None,
) -> Path:
    """Resolve and validate the private capture directory inside ``.ops/captures/``."""
    base = resolve_crucible_capture_dir(repo_root=repo_root)
    if run_id is not None:
        raw_id = str(run_id)
        if not raw_id.strip() or ".." in raw_id or "/" in raw_id or "\\" in raw_id:
            raise PrivatePathViolationError(
                f"Path traversal or invalid run_id rejected fail-closed: {run_id!r}"
            )
        safe_id = "".join(ch for ch in raw_id if ch.isalnum() or ch in ("-", "_"))
        if not safe_id:
            raise PrivatePathViolationError(f"Invalid run_id for capture directory: {run_id!r}")
        target = (base / "blender_choreography" / safe_id).resolve()
        try:
            target.relative_to(base.resolve())
        except ValueError as exc:
            raise PrivatePathViolationError(
                f"Resolved Blender capture dir escapes .ops/captures/: {target}"
            ) from exc
        target.mkdir(parents=True, exist_ok=True)
        return target
    target = (base / "blender_choreography").resolve()
    target.mkdir(parents=True, exist_ok=True)
    return target


def verify_shot_coherence(
    prev_png: bytes | None,
    curr_png: bytes,
    *,
    shot_id: str,
    prev_shot_id: str | None,
    render_path: str | Path,
    jev_verifier: Callable[..., Mapping[str, Any]] | None = None,
    jev_grounding_fn: Callable[..., Mapping[str, Any]] | None = None,
) -> ShotCoherenceReceipt:
    """Verify render existence, PNG validity, inter-shot distinctness, and Jev grounding."""
    rpath = Path(render_path)
    render_exists = rpath.is_file() and rpath.stat().st_size > 0
    render_sha256 = _sha256_bytes(rpath.read_bytes()) if render_exists else ""

    curr_valid = _is_valid_png(curr_png)
    curr_sha256 = _sha256_bytes(bytes(curr_png)) if curr_png else ""

    if prev_png is None:
        prev_sha256 = None
        pixel_distinct = True
    else:
        prev_sha256 = _sha256_bytes(bytes(prev_png))
        pixel_distinct = not hmac.compare_digest(prev_sha256, curr_sha256)

    grounding_cb = jev_grounding_fn or jev_verifier
    if grounding_cb is not None:
        raw_grounding = grounding_cb(
            shot_id=shot_id,
            prev_shot_id=prev_shot_id,
            curr_png=curr_png,
            prev_png=prev_png,
            render_path=str(rpath),
            model_id=HOSTED_JEV_MODEL_ID,
        )
        jev_grounding = dict(raw_grounding) if isinstance(raw_grounding, Mapping) else {}
        jev_ok = bool(jev_grounding.get("coherent", True))
    else:
        jev_grounding = {
            "model_id": HOSTED_JEV_MODEL_ID,
            "mode": "local_hash_check_only",
            "live_jev_called": False,
            "coherent": curr_valid and render_exists and pixel_distinct,
        }
        jev_ok = True

    coherent = curr_valid and render_exists and pixel_distinct and jev_ok
    if not curr_valid:
        reason = "invalid_current_png"
    elif not render_exists:
        reason = "missing_render_artifact"
    elif not pixel_distinct:
        reason = "duplicate_frame_zero_inter_shot_delta"
    elif not jev_ok:
        reason = str(jev_grounding.get("reason", "jev_grounding_rejected"))
    else:
        reason = "verified_coherent"

    return ShotCoherenceReceipt(
        shot_id=shot_id,
        prev_shot_id=prev_shot_id,
        render_path=str(rpath),
        render_exists=render_exists,
        render_sha256=render_sha256,
        prev_sha256=prev_sha256,
        curr_sha256=curr_sha256,
        coherent=coherent,
        pixel_distinct=pixel_distinct,
        jev_model_id=HOSTED_JEV_MODEL_ID,
        jev_grounding=jev_grounding,
        reason=reason,
    )


def run_blender_cycles_choreography(
    *,
    shots: Sequence[ChoreographyShot] | None = None,
    input_backend: str = "win32_sendinput",
    repo_root: str | Path | None = None,
    run_id: str | None = None,
    dry_run: bool = False,
    frame_provider: Callable[[HardwareActionStep], tuple[bytes, bytes]] | None = None,
    render_provider: Callable[[ChoreographyShot, Path], Path] | None = None,
    jev_grounding_fn: Callable[..., Mapping[str, Any]] | None = None,
    ram_available_mb: float | None = None,
    cpu_load_pct: float | None = None,
    gpu_vram_available_mb: float | None = None,
) -> BlenderChoreographyReceipt:
    """Execute the multi-shot Blender Cycles choreography crucible end-to-end."""
    effective_run_id = run_id or f"blender-choreo-{uuid.uuid4().hex[:12]}"
    selected_shots = tuple(shots) if shots is not None else default_fight_choreography_shots()
    if not selected_shots:
        raise ValueError("At least one ChoreographyShot is required")

    capture_dir = resolve_blender_capture_dir(repo_root=repo_root, run_id=effective_run_id)
    probed_ram = _probe_available_ram_mb() if ram_available_mb is None else ram_available_mb
    headroom_budget = compute_os_headroom_concurrency(
        len(selected_shots),
        ram_available_mb=probed_ram,
        cpu_load_pct=cpu_load_pct,
        gpu_vram_available_mb=gpu_vram_available_mb,
    )

    action_plan = build_hardware_action_plan(selected_shots, input_backend=input_backend)
    chain = PurityReceiptChain(run_id=effective_run_id)

    shot_last_frame: dict[str, bytes] = {}
    for step in action_plan:
        if frame_provider is not None:
            before_png, after_png = frame_provider(step)
        elif dry_run:
            before_png = _synthesize_png(step.step_index * 2 + 1)
            after_png = _synthesize_png(step.step_index * 2 + 2)
        else:
            raise InputPurityViolationError(
                "Live mode requires a frame_provider capturing real OS desktop frames",
                violation_code="MISSING_PIXEL_FRAMES",
            )

        purity_result = enforce_canon_law_1_blender_gate(
            input_backend=step.input_backend,
            action_kind=step.action_kind,
            before_png=before_png,
            after_png=after_png,
            payload=step.parameters,
        )

        hud_path = capture_dir / f"{step.step_index:03d}_{step.shot_id}_{step.phase}.png"
        hud_path.write_bytes(after_png)
        chain.append(
            app_id="blender",
            purity_result=purity_result,
            hud_frame_path=str(hud_path),
        )
        shot_last_frame[step.shot_id] = after_png

    coherence_receipts: list[ShotCoherenceReceipt] = []
    prev_shot_id: str | None = None
    prev_png: bytes | None = None
    for idx, shot in enumerate(selected_shots):
        if render_provider is not None:
            render_path = Path(render_provider(shot, capture_dir))
        elif dry_run:
            render_path = capture_dir / f"{shot.shot_id}.cycles.png"
            render_png = _synthesize_png(1000 + idx * 17, width=128, height=72)
            render_path.write_bytes(render_png)
        else:
            render_path = capture_dir / f"{shot.shot_id}.cycles.png"

        curr_png = shot_last_frame[shot.shot_id]
        coherence = verify_shot_coherence(
            prev_png,
            curr_png,
            shot_id=shot.shot_id,
            prev_shot_id=prev_shot_id,
            render_path=render_path,
            jev_grounding_fn=jev_grounding_fn,
        )
        coherence_receipts.append(coherence)
        prev_shot_id = shot.shot_id
        prev_png = curr_png

    chain_dict = chain.to_dict()
    chain_ok, chain_reason = verify_purity_receipt_chain(chain_dict)
    all_coherent = all(r.coherent for r in coherence_receipts)
    ok = chain_ok and all_coherent
    live_verified = bool(not dry_run and frame_provider is not None and ok)

    receipt = BlenderChoreographyReceipt(
        run_id=effective_run_id,
        created_utc=_utc_now_iso(),
        dry_run=bool(dry_run),
        live_verified=live_verified,
        input_backend=input_backend,
        capture_dir=str(capture_dir),
        shots=selected_shots,
        action_plan=tuple(action_plan),
        headroom_budget=headroom_budget,
        coherence_receipts=tuple(coherence_receipts),
        purity_chain=chain_dict,
        purity_chain_verified=chain_ok,
        purity_chain_reason=chain_reason,
        jev_model_id=HOSTED_JEV_MODEL_ID,
        ok=ok,
    )
    receipt_path = capture_dir / "receipt.json"
    receipt_path.write_text(json.dumps(receipt.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    return receipt
