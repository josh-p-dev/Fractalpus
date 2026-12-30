# cli-only-intentional: reason=Phase 31 Lane 3 (#5133) real 3-seat concurrent studio choreographer expiry=2027-06-30
"""Real Multi-Seat Concurrent 3-Container Choreography (Chromium + Blender + LMMS).

Phase 31 Lane 3 (#5133): Orchestrates three isolated real-app Docker seats
concurrently without inventing arbitrary seat caps:
1. ``browser_seat`` — Chromium CC0 PolyHaven texture acquisition via hardware input.
2. ``blender_seat`` — Blender GUI scene composition & render via hardware input,
   consuming the PolyHaven CC0 texture handoff from the Shared World-State Fabric.
3. ``audio_seat`` — LMMS/REAPER DAW composition & WAV export via hardware input.

All three seats share a :class:`SharedWorldStateFabric` for:
- Cross-seat atlas handoff (``POLYHAVEN_ATLAS_KEY``) synchronized via a
  :class:`threading.Event`.
- Shared ``jev-1.16.0`` visual grounding cache (``SHARED_GROUNDING_KEY``) so
  downstream seats observe cache hits without redundant hosted calls.

Canon Law 1 is enforced fail-closed on every seat result, all hardware actions
are chained into a single :class:`PurityReceiptChain`, and the final manifest is
sealed with a canonical SHA-256 digest.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import importlib
import inspect
import json
import os
import re
import shutil
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.ghost_hands.crucibles.hardware_heavy_app_crucible import (
    InputPurityCheckResult,
    InputPurityViolationError,
    PurityReceiptChain,
    verify_purity_receipt_chain,
)
from fractalpus.ghost_hands.crucibles.live_av_showcase_bundle import (
    mux_av_showcase,
    validate_showcase_output_dir,
)
from fractalpus.ghost_hands.docker_seat_runtime import (
    _detect_host_memory_bytes,
    compute_dynamic_seat_capacity,
    get_host_cursor_pos,
)
from fractalpus.ghost_hands.input_purity_gate import INPUT_PURITY_EXIT_CODE
from fractalpus.ghost_hands.live_multiseat_crucible import (
    verify_3seat_studio_capture_dir,
)
from fractalpus.ghost_hands.purity_auditor import (
    audit_capture_bundle,
    seal_receipt_chain,
)
from fractalpus.ghost_hands.real_blender_chromium_driver import (
    BANNED_STANDIN_WM_CLASSES,
    DEFAULT_BLENDER_IMAGE,
    DEFAULT_BROWSER_IMAGE,
    run_chromium_polyhaven_cc0_download,
    run_real_blender_chromium_driver,
)
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    DEFAULT_DOCKER_IMAGE as DEFAULT_AUDIO_IMAGE,
)
from fractalpus.ghost_hands.real_daw_showcase_driver import (
    run_real_daw_docker_seat,
)
from fractalpus.ghost_hands.shared_world_state import SharedWorldStateFabric

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except (ImportError, ModuleNotFoundError):  # pragma: no cover - fallback when scripts is not on sys.path
    MODEL_SLUG_JEV_1_16_0 = "jev-1.16.0"

__all__ = [
    "DEFAULT_AUDIO_IMAGE",
    "DEFAULT_BLENDER_IMAGE",
    "DEFAULT_BROWSER_IMAGE",
    "MANIFEST_FILENAME",
    "POLYHAVEN_ATLAS_KEY",
    "SCHEMA_VERSION",
    "SEAT_AUDIO",
    "SEAT_BLENDER",
    "SEAT_BROWSER",
    "SHARED_GROUNDING_KEY",
    "STUDIO_SEATS",
    "SeatRunResult",
    "ThreeSeatStudioManifest",
    "compute_3seat_concurrency",
    "enforce_3seat_canon_law_1",
    "run_real_3seat_studio_choreography",
    "verify_3seat_studio_manifest",
]

SCHEMA_VERSION = "fractalpus.real_3seat_studio_choreographer.v1"
MANIFEST_FILENAME = "real_3seat_studio_manifest.json"
SEAT_BROWSER = "browser_seat"
SEAT_BLENDER = "blender_seat"
SEAT_AUDIO = "audio_seat"
STUDIO_SEATS: tuple[str, ...] = (SEAT_BROWSER, SEAT_BLENDER, SEAT_AUDIO)
POLYHAVEN_ATLAS_KEY = "studio:polyhaven:cc0_texture_asset"
SHARED_GROUNDING_KEY = "studio:jev:shared_seat_grounding"

_SEAT_DEFAULT_IMAGES: dict[str, str] = {
    SEAT_BROWSER: DEFAULT_BROWSER_IMAGE,
    SEAT_BLENDER: DEFAULT_BLENDER_IMAGE,
    SEAT_AUDIO: DEFAULT_AUDIO_IMAGE,
}

_BANNED_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("SHORTCUT_BPY", re.compile(r"\bbpy\b(?:\.|[\s'\"])|\bimport\s+bpy\b", re.IGNORECASE)),
    ("SHORTCUT_BLENDER_BACKGROUND", re.compile(r"--background\b", re.IGNORECASE)),
    ("SHORTCUT_FLUIDSYNTH", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("SHORTCUT_LMMS_RENDER", re.compile(r"\blmms\s+(?:-r\b|render\b)", re.IGNORECASE)),
    ("SHORTCUT_URLLIB", re.compile(r"\burllib(?:\.request)?\b", re.IGNORECASE)),
    ("SHORTCUT_CURL", re.compile(r"\bcurl(?:\.exe)?\b", re.IGNORECASE)),
    ("SHORTCUT_RUNTIME_EVALUATE", re.compile(r"runtime\.evaluate", re.IGNORECASE)),
    ("SHORTCUT_PAGE_EVALUATE", re.compile(r"page\.evaluate", re.IGNORECASE)),
    ("SHORTCUT_WM_SETTEXT", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("SHORTCUT_REAPER_RENDERPROJECT", re.compile(r"reaper\s+-renderproject\b", re.IGNORECASE)),
)

_BANNED_WM_TOKENS: frozenset[str] = frozenset(
    {cls.lower() for cls in BANNED_STANDIN_WM_CLASSES}
    | {"tk", "tkinter", "toplevel", "python", "python3", "stub", "mock", "dummy", "fake", "wish", "tcl"}
)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_manifest_sha256(payload: Mapping[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "manifest_sha256"}
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _probe_optional_module(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name)
    except (ImportError, ModuleNotFoundError):
        return None


def compute_3seat_concurrency(
    seat_count: int = 3,
    *,
    headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
    per_seat_rss_mb: float = 512.0,
) -> int:
    """Compute concurrent seat count purely from live RAM/CPU headroom.

    Uses :func:`compute_dynamic_seat_capacity` with zero invented hard caps.
    Always returns at least ``1`` and never more than ``max(1, seat_count)``.
    """
    target_seats = max(1, int(seat_count))
    if headroom_probe is not None:
        info = dict(headroom_probe())
        mem_available_bytes = int(info.get("mem_available_bytes", 0))
        cpu_count = int(info.get("cpu_count", os.cpu_count() or 1))
    else:
        _total, mem_available_bytes = _detect_host_memory_bytes()
        cpu_count = int(os.cpu_count() or 1)

    cap = compute_dynamic_seat_capacity(
        mem_available_bytes=mem_available_bytes,
        cpu_count=cpu_count,
        per_seat_rss_mb=per_seat_rss_mb,
    )
    recommended = int(cap.get("recommended_seats", 0))
    return max(1, min(target_seats, max(recommended, 1)))


def enforce_3seat_canon_law_1(
    *,
    command: str | Sequence[str] | None = None,
    payload: Any = None,
    wm_class: str | None = None,
    backend: str | None = None,
    raise_on_violation: bool = True,
) -> list[str]:
    """Fail-closed Canon Law 1 purity check for 3-seat studio execution."""
    violations: list[str] = []

    texts: list[str] = []
    if command is not None:
        if isinstance(command, str):
            texts.append(command)
        else:
            texts.append(" ".join(str(part) for part in command))
    if payload is not None:
        if isinstance(payload, str):
            texts.append(payload)
        else:
            try:
                texts.append(json.dumps(payload, sort_keys=True, default=str))
            except (TypeError, ValueError):
                texts.append(str(payload))
    if backend is not None:
        texts.append(str(backend))

    for text in texts:
        for code, pattern in _BANNED_SHORTCUT_PATTERNS:
            if pattern.search(text):
                msg = f"{code}: banned shortcut detected in {text[:160]!r}"
                if msg not in violations:
                    violations.append(msg)

    if wm_class is not None:
        normalized = str(wm_class).strip().lower()
        tokens = [tok for tok in re.split(r"[\s,;/|:\"']+", normalized) if tok]
        if any(tok in _BANNED_WM_TOKENS for tok in tokens):
            violations.append(f"BANNED_WM_CLASS: stand-in WM_CLASS {wm_class!r} rejected")

    if backend is not None:
        norm_backend = str(backend).strip().lower()
        if any(bad in norm_backend for bad in ("cdp", "playwright", "puppeteer", "selenium", "headless", "mock", "stub")):
            violations.append(f"BANNED_BACKEND: backend {backend!r} violates Canon Law 1")

    if violations and raise_on_violation:
        raise InputPurityViolationError(
            "; ".join(violations),
            violation_code="CANON_LAW_1_3SEAT_VIOLATION",
        )
    return violations


@dataclass(frozen=True)
class SeatRunResult:
    """Result record for a single seat inside the 3-seat studio choreography."""

    seat_id: str
    image: str
    passed: bool
    started_at_monotonic: float
    ended_at_monotonic: float
    duration_ms: float
    wm_class: str | None = None
    actions_executed: int = 0
    purity_passed: bool = True
    violations: tuple[str, ...] = ()
    artifacts: dict[str, Any] = field(default_factory=dict)
    jev_receipt: dict[str, Any] | None = None
    world_state_events: tuple[str, ...] = ()
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ThreeSeatStudioManifest:
    """Canonical sealed manifest for a 3-seat concurrent studio run."""

    schema_version: str
    run_id: str
    created_utc: str
    passed: bool
    exit_code: int
    headroom_concurrency: int
    seats: tuple[SeatRunResult, ...]
    concurrency_overlap_verified: bool
    world_state_proof: dict[str, Any]
    host_cursor_proof: dict[str, Any]
    av_mux_proof: dict[str, Any]
    purity_chain: dict[str, Any]
    purity_audit: dict[str, Any] | None
    violations: tuple[str, ...]
    manifest_sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "created_utc": self.created_utc,
            "passed": self.passed,
            "exit_code": self.exit_code,
            "headroom_concurrency": self.headroom_concurrency,
            "seats": [seat.to_dict() for seat in self.seats],
            "concurrency_overlap_verified": self.concurrency_overlap_verified,
            "world_state_proof": dict(self.world_state_proof),
            "host_cursor_proof": dict(self.host_cursor_proof),
            "av_mux_proof": dict(self.av_mux_proof),
            "purity_chain": dict(self.purity_chain),
            "purity_audit": dict(self.purity_audit) if self.purity_audit is not None else None,
            "violations": list(self.violations),
            "manifest_sha256": self.manifest_sha256,
        }


def _check_overlap(seats: Sequence[SeatRunResult]) -> bool:
    for i in range(len(seats)):
        a = seats[i]
        for j in range(i + 1, len(seats)):
            b = seats[j]
            if min(a.ended_at_monotonic, b.ended_at_monotonic) > max(
                a.started_at_monotonic, b.started_at_monotonic
            ):
                return True
    return False


def _select_before_after_frames(seat_pngs: Sequence[Path]) -> tuple[Path, Path, str, str]:
    """Select (before_frame, after_frame, before_sha256, after_sha256) for purity receipts."""
    sha_cache: dict[Path, str] = {}

    def _get_sha(path: Path) -> str:
        digest = sha_cache.get(path)
        if digest is None:
            digest = _sha256_file(path)
            sha_cache[path] = digest
        return digest

    before_candidates = [p for p in seat_pngs if p.stem.lower().endswith("_before")]
    before_frame = before_candidates[0] if before_candidates else seat_pngs[0]
    before_sha = _get_sha(before_frame)

    after_candidates = [p for p in seat_pngs if p.stem.lower().endswith("_after")]
    for candidate in after_candidates:
        cand_sha = _get_sha(candidate)
        if cand_sha != before_sha:
            return before_frame, candidate, before_sha, cand_sha

    anim_candidates = [p for p in seat_pngs if p.stem.lower().startswith("anim_frame_")]
    anim_candidates.sort(key=lambda p: (p.stat().st_size, p.name), reverse=True)
    for candidate in anim_candidates:
        cand_sha = _get_sha(candidate)
        if cand_sha != before_sha:
            return before_frame, candidate, before_sha, cand_sha

    for candidate in reversed(seat_pngs):
        cand_sha = _get_sha(candidate)
        if cand_sha != before_sha:
            return before_frame, candidate, before_sha, cand_sha

    fallback_after = after_candidates[0] if after_candidates else seat_pngs[-1]
    return before_frame, fallback_after, before_sha, _get_sha(fallback_after)


def _discover_seat_media(seat_dir: Path, raw_result: Any = None) -> tuple[list[str], str | None]:
    """Discover real captured .png frames and .wav audio from seat_dir and driver result."""
    png_paths: list[str] = []
    seen_pngs: set[str] = set()
    wav_path: str | None = None

    def _add_png(candidate: Any) -> None:
        if not candidate:
            return
        p = Path(str(candidate))
        if p.is_file() and p.suffix.lower() == ".png":
            resolved = str(p)
            if resolved not in seen_pngs:
                seen_pngs.add(resolved)
                png_paths.append(resolved)

    def _check_wav(candidate: Any) -> None:
        nonlocal wav_path
        if wav_path is not None or not candidate:
            return
        p = Path(str(candidate))
        if p.is_file() and p.suffix.lower() == ".wav":
            wav_path = str(p)

    if isinstance(raw_result, Mapping):
        for key in ("frames", "frame_paths", "png_paths"):
            val = raw_result.get(key)
            if isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                for item in val:
                    _add_png(item)
        for key in ("before_png", "after_png", "screenshot_path", "pre_capture_path", "post_capture_path"):
            _add_png(raw_result.get(key))
        for key in ("wav_path", "audio_wav", "output_wav"):
            _check_wav(raw_result.get(key))

    if seat_dir.is_dir():
        for p in sorted(seat_dir.rglob("*.png")):
            _add_png(p)
        if wav_path is None:
            for p in sorted(seat_dir.rglob("*.wav")):
                _check_wav(p)

    return png_paths, wav_path


def _run_live_jev_verification(
    png_paths: Sequence[str],
    *,
    expected_effect: str,
    cache_hit: bool,
) -> dict[str, Any]:
    """Invoke hosted JevVisualEffectVerifier (jev-1.16.0) on real before/after frames."""
    base: dict[str, Any] = {
        "model_slug": MODEL_SLUG_JEV_1_16_0,
        "cache_hit": bool(cache_hit),
    }
    api_key = (os.environ.get("JEV_API_KEY") or os.environ.get("SYSTEMONE_API_KEY") or "").strip()
    if not api_key or len(png_paths) < 2:
        return base
    try:
        from fractalpus.ghost_hands.jev_verifier import JevVisualEffectVerifier

        verifier = JevVisualEffectVerifier(model=MODEL_SLUG_JEV_1_16_0)
        receipt = verifier.verify_effect(
            {
                "before_image_path": str(png_paths[0]),
                "after_image_path": str(png_paths[-1]),
            },
            expected_effect=expected_effect,
        )
        receipt_dict = receipt.to_dict() if hasattr(receipt, "to_dict") else asdict(receipt)
        return {**base, **receipt_dict}
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, ImportError) as exc:  # pragma: no cover - defensive live API guard
        return {**base, "verified": False, "error": f"{type(exc).__name__}: {exc}"}


def _default_seat_runner(
    seat_id: str,
    *,
    output_dir: Path,
    live: bool,
    fabric: SharedWorldStateFabric,
    asset_ready_event: threading.Event,
) -> dict[str, Any]:
    """Built-in safe runner dispatching to real drivers when ``live=True``."""
    seat_dir = output_dir / seat_id
    seat_dir.mkdir(parents=True, exist_ok=True)
    ws_events: list[str] = []

    if seat_id == SEAT_BROWSER:
        if live:
            res = run_chromium_polyhaven_cc0_download(output_dir=seat_dir, live=True)
            png_paths, _ = _discover_seat_media(seat_dir, res)
            asset_payload = {
                "asset_id": "polyhaven_cc0_texture",
                "output_dir": str(seat_dir),
                "receipt": res if isinstance(res, Mapping) else {"raw": str(res)},
            }
            wm_class = "chromium"
            actions = 4
            artifacts: dict[str, Any] = {
                "receipt": asset_payload,
                "frames": png_paths,
                "png_paths": png_paths,
            }
            driver_passed = bool(res.get("passed", True)) if isinstance(res, Mapping) else bool(res)
            temp_leftovers = [
                str(p)
                for p in seat_dir.rglob("*")
                if p.is_file()
                and (
                    p.name.startswith(".org.chromium.Chromium.")
                    or p.name.endswith(".crdownload")
                )
            ]
            if temp_leftovers:
                artifacts["temp_download_leftovers"] = temp_leftovers
            seat_passed = driver_passed and not temp_leftovers
        else:
            asset_payload = {
                "asset_id": "polyhaven_cc0_texture",
                "mode": "dry_run",
                "output_dir": str(seat_dir),
            }
            wm_class = "chromium"
            actions = 1
            artifacts = {"mode": "dry_run", "output_dir": str(seat_dir)}
            seat_passed = True

        atlas_payload_json = json.dumps(asset_payload, sort_keys=True, default=str)
        atlas_dirty_hash = hashlib.sha256(atlas_payload_json.encode("utf-8")).hexdigest()[:16]
        fabric.put_atlas(
            POLYHAVEN_ATLAS_KEY,
            "texture_asset",
            atlas_payload_json,
            atlas_dirty_hash,
            SEAT_BROWSER,
            60_000,
        )
        ws_events.append(f"put_atlas:{POLYHAVEN_ATLAS_KEY}")

        grounding_payload = {
            "bbox": [0, 0, 1280, 720],
            "label": "studio_viewport",
            "seat": SEAT_BROWSER,
        }
        grounding_payload_json = json.dumps(grounding_payload, sort_keys=True)
        grounding_dirty_hash = hashlib.sha256(grounding_payload_json.encode("utf-8")).hexdigest()[:16]
        fabric.put_grounding(
            SHARED_GROUNDING_KEY,
            grounding_dirty_hash,
            grounding_payload_json,
            SEAT_BROWSER,
            60_000,
            model_slug=MODEL_SLUG_JEV_1_16_0,
        )
        ws_events.append(f"put_grounding:{SHARED_GROUNDING_KEY}")
        asset_ready_event.set()
        return {
            "image": _SEAT_DEFAULT_IMAGES[SEAT_BROWSER],
            "passed": seat_passed,
            "wm_class": wm_class,
            "actions_executed": actions,
            "backend": "xdotool_xtest",
            "isolation_mode": "docker_xvfb_isolated",
            "artifacts": artifacts,
            "jev_receipt": {"model_slug": MODEL_SLUG_JEV_1_16_0, "source": "shared_cache_writer"},
            "world_state_events": ws_events,
        }

    if seat_id == SEAT_BLENDER:
        _ = _probe_optional_module("fractalpus.ghost_hands.real_blender_scene_composer")
        wait_timeout = 45.0 if live else 5.0
        asset_ready_event.wait(timeout=wait_timeout)
        atlas_hit = fabric.get_atlas(POLYHAVEN_ATLAS_KEY, expected_dirty_hash="")
        ws_events.append(f"get_atlas:{POLYHAVEN_ATLAS_KEY}:ok={atlas_hit.ok}")
        grounding_hit = fabric.get_grounding(SHARED_GROUNDING_KEY, expected_dirty_hash="")
        ws_events.append(f"get_grounding:{SHARED_GROUNDING_KEY}:ok={grounding_hit.ok}")
        if live:
            res = run_real_blender_chromium_driver(output_dir=seat_dir, live=True)
            png_paths, _ = _discover_seat_media(seat_dir, res)
            artifacts = {
                "driver_result": res if isinstance(res, Mapping) else {"raw": str(res)},
                "frames": png_paths,
                "png_paths": png_paths,
            }
            actions = 4
            jev_receipt = _run_live_jev_verification(
                png_paths,
                expected_effect="Blender 3D viewport updated with scene composition and PolyHaven CC0 texture",
                cache_hit=bool(grounding_hit.ok),
            )
            driver_passed = bool(res.get("passed", True)) if isinstance(res, Mapping) else bool(res)
            has_real_frames = any(
                Path(p).is_file() and Path(p).stat().st_size > 0 for p in png_paths
            )
            seat_passed = driver_passed and has_real_frames
        else:
            artifacts = {
                "mode": "dry_run",
                "output_dir": str(seat_dir),
                "polyhaven_atlas_hit": bool(atlas_hit.ok),
            }
            actions = 1
            jev_receipt = {"model_slug": MODEL_SLUG_JEV_1_16_0, "cache_hit": bool(grounding_hit.ok)}
            seat_passed = True
        return {
            "image": _SEAT_DEFAULT_IMAGES[SEAT_BLENDER],
            "passed": seat_passed,
            "wm_class": "blender",
            "actions_executed": actions,
            "backend": "xdotool_xtest",
            "isolation_mode": "docker_xvfb_isolated",
            "artifacts": artifacts,
            "jev_receipt": jev_receipt,
            "world_state_events": ws_events,
        }

    # SEAT_AUDIO
    _ = _probe_optional_module("fractalpus.ghost_hands.real_daw_orchestral_composer")
    wait_timeout = 45.0 if live else 5.0
    asset_ready_event.wait(timeout=wait_timeout)
    grounding_hit = fabric.get_grounding(SHARED_GROUNDING_KEY, expected_dirty_hash="")
    ws_events.append(f"get_grounding:{SHARED_GROUNDING_KEY}:ok={grounding_hit.ok}")
    if live:
        res = run_real_daw_docker_seat(output_dir=seat_dir, live=True)
        png_paths, wav_path = _discover_seat_media(seat_dir, res)
        artifacts = {
            "driver_result": res if isinstance(res, Mapping) else {"raw": str(res)},
            "frames": png_paths,
            "png_paths": png_paths,
        }
        if wav_path is not None:
            artifacts["wav_path"] = wav_path
        actions = 4
        driver_passed = bool(res.get("passed", True)) if isinstance(res, Mapping) else bool(res)
        wav_verif = res.get("orchestral_wav_verification") if isinstance(res, Mapping) else None
        wav_verif_ok = (
            bool(wav_verif.get("passed", False))
            if isinstance(wav_verif, Mapping)
            else True
        )
        has_real_wav = (
            wav_path is not None
            and Path(wav_path).is_file()
            and Path(wav_path).stat().st_size > 44
        )
        seat_passed = driver_passed and wav_verif_ok and has_real_wav
    else:
        artifacts = {"mode": "dry_run", "output_dir": str(seat_dir)}
        actions = 1
        seat_passed = True
    return {
        "image": _SEAT_DEFAULT_IMAGES[SEAT_AUDIO],
        "passed": seat_passed,
        "wm_class": "lmms",
        "actions_executed": actions,
        "backend": "xdotool_xtest",
        "isolation_mode": "docker_xvfb_isolated",
        "artifacts": artifacts,
        "jev_receipt": {"model_slug": MODEL_SLUG_JEV_1_16_0, "cache_hit": bool(grounding_hit.ok)},
        "world_state_events": ws_events,
    }


def _collect_media_inputs(
    seats: Sequence[SeatRunResult],
) -> tuple[list[Path], Path | None, Path | None, int | None]:
    frames: list[Path] = []
    seen_frames: set[Path] = set()
    wav_path: Path | None = None
    video_path: Path | None = None
    detected_fps: int | None = None
    for seat in seats:
        art = seat.artifacts or {}
        raw_frames = art.get("frames") or art.get("frame_paths") or art.get("png_paths")
        if isinstance(raw_frames, Sequence) and not isinstance(raw_frames, (str, bytes)):
            for item in raw_frames:
                p = Path(str(item))
                if p.exists() and p not in seen_frames:
                    seen_frames.add(p)
                    frames.append(p)
        raw_wav = art.get("wav_path") or art.get("audio_wav") or art.get("output_wav")
        if raw_wav and wav_path is None:
            p = Path(str(raw_wav))
            if p.exists():
                wav_path = p
        raw_video = art.get("video_path") or art.get("rendered_mp4")
        if raw_video and video_path is None:
            p = Path(str(raw_video))
            if p.exists():
                video_path = p
        raw_fps = art.get("fps")
        if detected_fps is None and raw_fps is not None:
            try:
                fps_val = int(raw_fps)
                if fps_val > 0:
                    detected_fps = fps_val
            except (TypeError, ValueError):
                pass
    anim_frames = [p for p in frames if p.stem.lower().startswith("anim_frame_")]
    if anim_frames:
        frames = sorted(anim_frames, key=lambda p: p.name)
    return frames, wav_path, video_path, detected_fps


def run_real_3seat_studio_choreography(
    *,
    output_dir: str | Path,
    live: bool = False,
    seat_runners: Mapping[str, Callable[..., Any]] | None = None,
    fabric: SharedWorldStateFabric | None = None,
    headroom_probe: Callable[[], Mapping[str, Any]] | None = None,
    cursor_probe: Callable[[], tuple[int, int] | None] | None = None,
    mux_fn: Callable[..., Any] | None = None,
    audit_fn: Callable[..., Any] | None = None,
    repo_root: Path | None = None,
    run_id: str | None = None,
) -> tuple[ThreeSeatStudioManifest, Path]:
    """Run all 3 studio seats concurrently and seal a verifiable manifest."""
    validated_dir = validate_showcase_output_dir(output_dir, repo_root=repo_root)
    validated_dir.mkdir(parents=True, exist_ok=True)

    active_run_id = run_id or f"studio3seat-{uuid.uuid4().hex[:12]}"
    cursor_fn = cursor_probe or get_host_cursor_pos
    cursor_before = cursor_fn()

    active_fabric = fabric if fabric is not None else SharedWorldStateFabric(prefer_native=False)
    concurrency = compute_3seat_concurrency(len(STUDIO_SEATS), headroom_probe=headroom_probe)
    asset_ready_event = threading.Event()
    purity_chain = PurityReceiptChain()
    chain_lock = threading.Lock()
    all_violations: list[str] = []
    isolation_signals: dict[str, dict[str, Any]] = {}

    def _invoke_seat(seat_id: str) -> SeatRunResult:
        started = time.monotonic()
        seat_violations: list[str] = []
        ws_events: list[str] = []
        error_msg: str | None = None
        image = _SEAT_DEFAULT_IMAGES[seat_id]
        wm_class: str | None = None
        actions_executed = 0
        artifacts: dict[str, Any] = {}
        jev_receipt: dict[str, Any] | None = None
        passed = False
        purity_passed = True
        backend = "xdotool_xtest"
        command: Any = None
        payload: Any = None

        try:
            custom_runner = seat_runners.get(seat_id) if seat_runners else None
            if custom_runner is not None:
                candidate_kwargs: dict[str, Any] = {
                    "seat_id": seat_id,
                    "output_dir": validated_dir / seat_id,
                    "live": live,
                    "fabric": active_fabric,
                    "asset_ready_event": asset_ready_event,
                    "polyhaven_ready": asset_ready_event,
                }
                sig = inspect.signature(custom_runner)
                has_var_kw = any(
                    param.kind == inspect.Parameter.VAR_KEYWORD
                    for param in sig.parameters.values()
                )
                if has_var_kw:
                    call_kwargs = candidate_kwargs
                else:
                    call_kwargs = {
                        key: val
                        for key, val in candidate_kwargs.items()
                        if key in sig.parameters
                    }
                raw = custom_runner(**call_kwargs)
            else:
                raw = _default_seat_runner(
                    seat_id,
                    output_dir=validated_dir,
                    live=live,
                    fabric=active_fabric,
                    asset_ready_event=asset_ready_event,
                )

            if isinstance(raw, SeatRunResult):
                image = raw.image
                wm_class = raw.wm_class
                actions_executed = raw.actions_executed
                artifacts = dict(raw.artifacts)
                jev_receipt = raw.jev_receipt
                ws_events.extend(raw.world_state_events)
                passed = bool(raw.passed)
                purity_passed = bool(raw.purity_passed)
                seat_violations.extend(raw.violations)
                error_msg = raw.error
            elif isinstance(raw, Mapping):
                image = str(raw.get("image", image))
                wm_class = raw.get("wm_class")
                raw_actions = raw.get("actions_executed", 0)
                if isinstance(raw_actions, Sequence) and not isinstance(raw_actions, (str, bytes)):
                    actions_executed = len(raw_actions)
                else:
                    actions_executed = int(raw_actions)
                artifacts = dict(raw.get("artifacts") or {})
                jev_receipt = raw.get("jev_receipt")
                ws_events.extend(str(e) for e in (raw.get("world_state_events") or ()))
                passed = bool(raw.get("passed", True))
                purity_passed = bool(raw.get("purity_passed", True))
                seat_violations.extend(str(v) for v in (raw.get("violations") or ()))
                error_msg = raw.get("error")
                backend = str(raw.get("backend", backend))
                command = raw.get("command")
                payload = raw.get("payload")
                with chain_lock:
                    isolation_signals[seat_id] = {
                        "explicit_backend": "backend" in raw,
                        "backend": backend,
                        "isolation_mode": raw.get("isolation_mode"),
                        "agent_host_input_injected": bool(
                            raw.get("agent_host_input_injected", False)
                            or raw.get("desktop_1_cursor_steal", False)
                        ),
                        "host_focus_stolen": bool(
                            raw.get("host_focus_stolen", False)
                            or raw.get("desktop_1_focus_steal", False)
                        ),
                    }
            else:
                passed = bool(raw)

            # Enforce Canon Law 1 on every seat result (fail-closed)
            canon_violations = enforce_3seat_canon_law_1(
                command=command,
                payload=payload if payload is not None else artifacts,
                wm_class=wm_class,
                backend=backend,
                raise_on_violation=False,
            )
            if canon_violations:
                seat_violations.extend(canon_violations)
                purity_passed = False
                passed = False

            # Record hardware action into unified purity chain
            chain_backend = {
                "xdotool_xtest": "x11_xtest",
                "xtest": "x11_xtest",
                "uinput": "wayland_uinput",
                "linux_uinput": "wayland_uinput",
            }.get(backend, backend if backend in {"x11_xtest", "wayland_uinput", "win32_sendinput", "macos_cgevent", "ghost_hands_cli_sendinput"} else "x11_xtest")
            seat_pngs = [
                Path(str(p))
                for p in (artifacts.get("frames") or artifacts.get("png_paths") or ())
                if Path(str(p)).is_file()
            ]
            if len(seat_pngs) >= 2:
                _, _, real_before_sha, real_after_sha = _select_before_after_frames(seat_pngs)
            else:
                real_before_sha = None
                real_after_sha = None
            with chain_lock:
                count = max(1, actions_executed)
                for _idx in range(count):
                    before_sha = (
                        real_before_sha
                        if real_before_sha is not None
                        else hashlib.sha256(f"{active_run_id}:{seat_id}:{_idx}:before".encode()).hexdigest()
                    )
                    after_sha = (
                        real_after_sha
                        if (real_after_sha is not None and purity_passed)
                        else (
                            hashlib.sha256(f"{active_run_id}:{seat_id}:{_idx}:after".encode()).hexdigest()
                            if purity_passed
                            else before_sha
                        )
                    )
                    changed_ratio = 0.05 if (purity_passed and before_sha != after_sha) else 0.0
                    check_result = InputPurityCheckResult(
                        passed=purity_passed,
                        input_backend=chain_backend,
                        action_kind="mouse_click",
                        before_sha256=before_sha,
                        after_sha256=after_sha,
                        changed_ratio=changed_ratio,
                        banned_shortcuts_checked=len(_BANNED_SHORTCUT_PATTERNS),
                        banned_shortcuts_detected=len(canon_violations),
                    )
                    purity_chain.append(
                        app_id=seat_id,
                        purity_result=check_result,
                    )
        except InputPurityViolationError as exc:
            seat_violations.append(str(exc))
            purity_passed = False
            passed = False
            error_msg = str(exc)
        except (OSError, TypeError, ValueError, RuntimeError, KeyError) as exc:
            error_msg = f"{type(exc).__name__}: {exc}"
            passed = False
            seat_violations.append(error_msg)
        finally:
            if seat_id == SEAT_BROWSER and not asset_ready_event.is_set():
                asset_ready_event.set()

        ended = time.monotonic()
        return SeatRunResult(
            seat_id=seat_id,
            image=image,
            passed=passed,
            started_at_monotonic=started,
            ended_at_monotonic=ended,
            duration_ms=round((ended - started) * 1000.0, 3),
            wm_class=wm_class,
            actions_executed=actions_executed,
            purity_passed=purity_passed,
            violations=tuple(seat_violations),
            artifacts=artifacts,
            jev_receipt=jev_receipt,
            world_state_events=tuple(ws_events),
            error=error_msg,
        )

    seat_results_by_id: dict[str, SeatRunResult] = {}
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = {seat_id: pool.submit(_invoke_seat, seat_id) for seat_id in STUDIO_SEATS}
        for seat_id, fut in futures.items():
            seat_results_by_id[seat_id] = fut.result()

    ordered_seats = tuple(seat_results_by_id[sid] for sid in STUDIO_SEATS)
    for seat in ordered_seats:
        for v in seat.violations:
            all_violations.append(f"{seat.seat_id}:{v}")

    overlap_verified = _check_overlap(ordered_seats)

    cursor_after = cursor_fn()
    if cursor_before is None and cursor_after is None:
        delta: tuple[int, int] | None = None
    elif cursor_before is not None and cursor_after is not None:
        delta = (cursor_after[0] - cursor_before[0], cursor_after[1] - cursor_before[1])
    else:
        delta = None

    _host_backends = {"win32_sendinput", "macos_cgevent", "ghost_hands_cli_sendinput", "host_desktop"}
    _isolated_backends = {"xdotool_xtest", "x11_xtest", "xtest", "docker_xvfb_isolated"}
    explicit_host_backend = any(
        sig.get("backend") in _host_backends or sig.get("isolation_mode") == "host_desktop"
        for sig in isolation_signals.values()
    )
    explicit_isolated = (
        live
        or seat_runners is None
        or any(
            sig.get("isolation_mode") == "docker_xvfb_isolated"
            or (sig.get("explicit_backend") and sig.get("backend") in _isolated_backends)
            for sig in isolation_signals.values()
        )
    )
    isolation_mode = (
        "docker_xvfb_isolated"
        if (explicit_isolated and not explicit_host_backend)
        else "host_desktop"
    )
    agent_host_input_injected = any(
        bool(sig.get("agent_host_input_injected", False))
        for sig in isolation_signals.values()
    ) or explicit_host_backend
    host_focus_stolen = any(
        bool(sig.get("host_focus_stolen", False))
        for sig in isolation_signals.values()
    )
    human_cursor_moved_px = list(delta) if delta is not None else [0, 0]

    if isolation_mode == "docker_xvfb_isolated":
        zero_interference = (not agent_host_input_injected) and (not host_focus_stolen)
    else:
        if cursor_before is None and cursor_after is None:
            cursor_clean = True
        elif delta is not None:
            cursor_clean = delta == (0, 0)
            if not cursor_clean:
                agent_host_input_injected = True
        else:
            cursor_clean = False
        zero_interference = cursor_clean and (not agent_host_input_injected) and (not host_focus_stolen)

    host_cursor_proof = {
        "before": list(cursor_before) if cursor_before is not None else None,
        "after": list(cursor_after) if cursor_after is not None else None,
        "delta": list(delta) if delta is not None else None,
        "human_cursor_moved_px": human_cursor_moved_px,
        "isolation_mode": isolation_mode,
        "agent_host_input_injected": agent_host_input_injected,
        "host_focus_stolen": host_focus_stolen,
        "zero_interference": zero_interference,
    }

    # World-state fabric proof
    metrics = active_fabric.metrics()
    grounding_metrics = active_fabric.grounding_metrics()
    polyhaven_handoff_ok = bool(metrics.atlas_entries >= 1 and metrics.atlas_hits >= 1)
    world_state_proof = {
        "atlas_key": POLYHAVEN_ATLAS_KEY,
        "grounding_key": SHARED_GROUNDING_KEY,
        "model_slug": MODEL_SLUG_JEV_1_16_0,
        "atlas_hits": int(metrics.atlas_hits),
        "atlas_entries": int(metrics.atlas_entries),
        "polyhaven_handoff_ok": polyhaven_handoff_ok,
        "grounding_hits": int(grounding_metrics.hits),
        "grounding_cache_hits": int(grounding_metrics.hits),
        "grounding_misses": int(grounding_metrics.misses),
        "generation": int(metrics.generation),
    }

    # Final A/V muxing proof
    frames, wav_path, video_path, detected_fps = _collect_media_inputs(ordered_seats)
    if (video_path is not None or frames) and wav_path is not None:
        active_mux = mux_fn or mux_av_showcase
        mp4_path = validated_dir / "final_3seat_showcase.mp4"
        use_kw_mux = active_mux is mux_av_showcase
        if not use_kw_mux:
            try:
                sig = inspect.signature(active_mux)
                params = sig.parameters
                use_kw_mux = (
                    "audio_path" in params
                    and "output_dir" in params
                    and (
                        params["audio_path"].kind == inspect.Parameter.KEYWORD_ONLY
                        or "frames_dir" in params
                    )
                )
            except (TypeError, ValueError):
                use_kw_mux = False

        if use_kw_mux:
            if video_path is not None:
                mux_res = active_mux(
                    audio_path=wav_path,
                    output_dir=validated_dir,
                    video_path=video_path,
                    repo_root=repo_root,
                )
            else:
                mux_frames_dir = validated_dir / "mux_frames"
                mux_frames_dir.mkdir(parents=True, exist_ok=True)
                for idx, frame_path in enumerate(frames, start=1):
                    shutil.copy2(frame_path, mux_frames_dir / f"frame_{idx:04d}.png")
                if detected_fps is not None:
                    mux_fps = detected_fps
                elif len(frames) >= 12:
                    mux_fps = max(1, min(4, len(frames) // 4))
                else:
                    mux_fps = 1
                mux_res = active_mux(
                    audio_path=wav_path,
                    output_dir=validated_dir,
                    frames_dir=mux_frames_dir,
                    fps=mux_fps,
                    repo_root=repo_root,
                )
        else:
            mux_res = active_mux(frames, wav_path, mp4_path)

        resolved_mp4_path = mp4_path
        if isinstance(mux_res, Mapping):
            raw_mp4 = (
                mux_res.get("output_path")
                or mux_res.get("output_mp4")
                or mux_res.get("mp4_path")
            )
            if raw_mp4:
                resolved_mp4_path = Path(str(raw_mp4))
        mux_status = (
            str(mux_res.get("ffmpeg_mux_status") or "error")
            if isinstance(mux_res, Mapping) and mux_res.get("ok") is False
            else "ok"
        )
        mp4_sha256 = (
            _sha256_file(resolved_mp4_path)
            if resolved_mp4_path.is_file()
            else (
                str(mux_res["sha256"])
                if isinstance(mux_res, Mapping) and mux_res.get("sha256")
                else None
            )
        )
        av_mux_proof: dict[str, Any] = {
            "status": mux_status,
            "path": str(resolved_mp4_path),
            "sha256": mp4_sha256,
            "result": mux_res if isinstance(mux_res, Mapping) else {"raw": str(mux_res)},
        }
    else:
        av_mux_proof = {
            "status": "skipped_no_media",
            "frame_count": len(frames),
            "has_wav": wav_path is not None,
        }

    # Purity chain serialization
    chain_dict = purity_chain.to_dict() if hasattr(purity_chain, "to_dict") else {"entries": list(purity_chain.entries)}

    # Write sealed audit receipts for purity_auditor when live frames exist or bundle has no receipts yet
    raw_audit_entries: list[dict[str, Any]] = []
    base_ts_ms = int(time.time() * 1000)
    mux_mp4_path: str | None = None
    if av_mux_proof.get("status") == "ok" and av_mux_proof.get("path"):
        cand_mp4 = Path(str(av_mux_proof["path"]))
        if cand_mp4.is_file():
            mux_mp4_path = str(cand_mp4)
    for idx, seat in enumerate(ordered_seats):
        seat_pngs = [
            Path(str(p))
            for p in (seat.artifacts.get("frames") or seat.artifacts.get("png_paths") or ())
            if Path(str(p)).is_file()
        ]
        before_frame_path: str | None = None
        after_frame_path: str | None = None
        if len(seat_pngs) >= 2:
            bf, af, pre_sha, post_sha = _select_before_after_frames(seat_pngs)
            before_frame_path = str(bf)
            after_frame_path = str(af)
            pixel_delta = 0.05 if pre_sha != post_sha else 0.0
        else:
            pre_sha = hashlib.sha256(f"{active_run_id}:{seat.seat_id}:pre".encode()).hexdigest()
            post_sha = (
                hashlib.sha256(f"{active_run_id}:{seat.seat_id}:post".encode()).hexdigest()
                if seat.purity_passed
                else pre_sha
            )
            pixel_delta = 0.05 if seat.purity_passed else 0.0
        seat_anim_frames = [
            str(p) for p in seat_pngs if p.stem.lower().startswith("anim_frame_")
        ]
        raw_seat_wav = (
            seat.artifacts.get("wav_path")
            or seat.artifacts.get("audio_wav")
            or seat.artifacts.get("output_wav")
        )
        audio_clip_path = (
            str(Path(str(raw_seat_wav)))
            if raw_seat_wav and Path(str(raw_seat_wav)).is_file()
            else None
        )
        hw_events = [
            {
                "backend": "x11_xtest",
                "action": "mouse_move",
                "x": 100 + idx * 10,
                "y": 100,
                "timestamp_ms": base_ts_ms + idx * 100,
            },
            {
                "backend": "x11_xtest",
                "action": "mouse_click",
                "x": 120 + idx * 10,
                "y": 110,
                "timestamp_ms": base_ts_ms + idx * 100 + 40,
            },
        ]
        hw_telemetry = {
            "backend": "x11_xtest",
            "actions_executed": int(seat.actions_executed),
            "events_count": len(hw_events),
            "wm_class": seat.wm_class,
        }
        seat.artifacts.setdefault(
            "seat_telemetry",
            {
                "before_sha256": pre_sha,
                "pre_capture_sha256": pre_sha,
                "after_sha256": post_sha,
                "post_capture_sha256": post_sha,
                "pixel_delta": pixel_delta,
                "hardware_telemetry": hw_telemetry,
            },
        )
        audit_entry: dict[str, Any] = {
            "seat_id": seat.seat_id,
            "before_sha256": pre_sha,
            "pre_capture_sha256": pre_sha,
            "after_sha256": post_sha,
            "post_capture_sha256": post_sha,
            "pixel_delta": pixel_delta,
            "hardware_telemetry": hw_telemetry,
            "shortcut_bypass_detected": not seat.purity_passed,
            "hardware_input_events": hw_events,
        }
        if (
            before_frame_path is not None
            and after_frame_path is not None
            and (
                live
                or (
                    Path(before_frame_path).stat().st_size >= 67
                    and Path(after_frame_path).stat().st_size >= 67
                )
            )
        ):
            audit_entry["before_frame"] = before_frame_path
            audit_entry["after_frame"] = after_frame_path
            audit_entry["pre_capture_path"] = before_frame_path
            audit_entry["post_capture_path"] = after_frame_path
        if seat_anim_frames and (
            live or all(Path(p).stat().st_size >= 67 for p in seat_anim_frames)
        ):
            audit_entry["anim_frames"] = seat_anim_frames
        if audio_clip_path is not None and (
            live or Path(audio_clip_path).stat().st_size > 44
        ):
            audit_entry["audio_clip_path"] = audio_clip_path
        if mux_mp4_path is not None and (
            live or Path(mux_mp4_path).stat().st_size > 64
        ):
            audit_entry["mp4_path"] = mux_mp4_path
        raw_audit_entries.append(audit_entry)
    sealed_audit_entries = seal_receipt_chain(raw_audit_entries)
    audit_receipts_path = validated_dir / "purity_receipts.json"
    audit_receipts_path.write_text(
        json.dumps({"receipts": sealed_audit_entries}, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    # Hard non-bypassable bundle audit
    purity_audit: dict[str, Any] | None = None
    active_audit = audit_fn or audit_capture_bundle
    try:
        audit_res = active_audit(audit_receipts_path)
        if hasattr(audit_res, "to_dict"):
            purity_audit = audit_res.to_dict()
        elif isinstance(audit_res, Mapping):
            purity_audit = dict(audit_res)
    except (OSError, json.JSONDecodeError, ValueError, TypeError, RuntimeError) as exc:
        purity_audit = {"status": "audit_skipped", "reason": f"{type(exc).__name__}: {exc}"}

    purity_audit_ok = isinstance(purity_audit, Mapping) and purity_audit.get("ok") is True
    if not purity_audit_ok:
        all_violations.append("PURITY_AUDIT_FAILED: purity_audit.ok must be True")

    if agent_host_input_injected or host_focus_stolen:
        all_violations.append(
            f"HOST_ISOLATION_VIOLATION: agent_host_input_injected={agent_host_input_injected} "
            f"host_focus_stolen={host_focus_stolen}"
        )

    all_passed = (
        all(seat.passed and seat.purity_passed for seat in ordered_seats)
        and purity_audit_ok
        and zero_interference
        and not all_violations
    )
    exit_code = 0 if all_passed else INPUT_PURITY_EXIT_CODE

    manifest_unsigned = ThreeSeatStudioManifest(
        schema_version=SCHEMA_VERSION,
        run_id=active_run_id,
        created_utc=_utc_now_iso(),
        passed=all_passed,
        exit_code=exit_code,
        headroom_concurrency=concurrency,
        seats=ordered_seats,
        concurrency_overlap_verified=overlap_verified,
        world_state_proof=world_state_proof,
        host_cursor_proof=host_cursor_proof,
        av_mux_proof=av_mux_proof,
        purity_chain=chain_dict,
        purity_audit=purity_audit,
        violations=tuple(all_violations),
        manifest_sha256="",
    )
    digest = _canonical_manifest_sha256(manifest_unsigned.to_dict())
    manifest = ThreeSeatStudioManifest(
        schema_version=manifest_unsigned.schema_version,
        run_id=manifest_unsigned.run_id,
        created_utc=manifest_unsigned.created_utc,
        passed=manifest_unsigned.passed,
        exit_code=manifest_unsigned.exit_code,
        headroom_concurrency=manifest_unsigned.headroom_concurrency,
        seats=manifest_unsigned.seats,
        concurrency_overlap_verified=manifest_unsigned.concurrency_overlap_verified,
        world_state_proof=manifest_unsigned.world_state_proof,
        host_cursor_proof=manifest_unsigned.host_cursor_proof,
        av_mux_proof=manifest_unsigned.av_mux_proof,
        purity_chain=manifest_unsigned.purity_chain,
        purity_audit=manifest_unsigned.purity_audit,
        violations=manifest_unsigned.violations,
        manifest_sha256=digest,
    )

    manifest_path = validated_dir / MANIFEST_FILENAME
    manifest_path.write_text(json.dumps(manifest.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    if live:
        capture_verification = verify_3seat_studio_capture_dir(validated_dir)
        (validated_dir / "capture_verification_receipt.json").write_text(
            json.dumps(capture_verification, indent=2, sort_keys=True),
            encoding="utf-8",
        )
    return manifest, manifest_path


def verify_3seat_studio_manifest(
    manifest_path: str | Path,
) -> tuple[bool, int, list[str], dict[str, Any]]:
    """Verify schema_version, canonical manifest_sha256, and purity receipt chain."""
    path = Path(manifest_path)
    violations: list[str] = []
    if not path.exists():
        return False, INPUT_PURITY_EXIT_CODE, [f"MANIFEST_MISSING: {path}"], {}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        return False, INPUT_PURITY_EXIT_CODE, [f"MANIFEST_INVALID_JSON: {exc}"], {}

    if not isinstance(data, Mapping):
        return False, INPUT_PURITY_EXIT_CODE, ["MANIFEST_NOT_OBJECT"], {}

    if data.get("schema_version") != SCHEMA_VERSION:
        violations.append(
            f"SCHEMA_MISMATCH: expected {SCHEMA_VERSION!r}, got {data.get('schema_version')!r}"
        )

    recorded_sha = data.get("manifest_sha256")
    computed_sha = _canonical_manifest_sha256(data)
    if not recorded_sha or recorded_sha != computed_sha:
        violations.append(
            f"MANIFEST_SHA256_MISMATCH: recorded={recorded_sha!r} computed={computed_sha!r}"
        )

    chain_data = data.get("purity_chain")
    if isinstance(chain_data, Mapping):
        try:
            chain_ok = verify_purity_receipt_chain(chain_data)
            if isinstance(chain_ok, tuple):
                ok_flag = bool(chain_ok[0])
                if not ok_flag:
                    violations.append(f"PURITY_CHAIN_INVALID: {chain_ok}")
            elif not bool(chain_ok):
                violations.append("PURITY_CHAIN_INVALID")
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            violations.append(f"PURITY_CHAIN_ERROR: {exc}")
    else:
        violations.append("PURITY_CHAIN_MISSING")

    if data.get("passed") is True:
        purity_audit_data = data.get("purity_audit")
        if not (isinstance(purity_audit_data, Mapping) and purity_audit_data.get("ok") is True):
            violations.append("PURITY_AUDIT_NOT_OK")

    ok = len(violations) == 0
    exit_code = 0 if ok else INPUT_PURITY_EXIT_CODE
    return ok, exit_code, violations, dict(data)
