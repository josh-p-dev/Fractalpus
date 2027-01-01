"""Live desktop + world-fabric smoke runner (Canon Law 1 read-only).

Captures a read-only OS desktop/viewport frame when explicitly requested with
``prefer_live=True`` and falls back honestly to a deterministic synthetic frame
when headless, unavailable, or when ``synthetic=True``.

Honesty Ladder:
- ``verification_tier = "live_verified"`` is emitted ONLY when a genuine live
  OS desktop/viewport frame was captured.
- ``verification_tier = "unit_verified"`` is emitted for synthetic or fallback
  runs. Synthetic/fallback frames are never mislabeled as ``live_verified``.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import logging
import sys
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.crucibles.trajectory_drift_verifier import (
    DriftTolerance,
    TrajectoryEvent,
    build_reference_hardware_trajectory,
    verify_trajectory_drift,
)
from fractalpus.fs_atomic import atomic_write_text

__all__ = [
    "capture_live_desktop_frame",
    "make_synthetic_frame",
    "run_desktop_fabric_smoke",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_valid_live_frame(frame: Any) -> bool:
    if not isinstance(frame, dict) or not frame:
        return False
    width = frame.get("width")
    height = frame.get("height")
    has_dims = (
        not isinstance(width, bool)
        and isinstance(width, (int, float))
        and width > 0
        and not isinstance(height, bool)
        and isinstance(height, (int, float))
        and height > 0
    )
    frame_digest = frame.get("frame_digest")
    backend = frame.get("backend")
    has_meta = (isinstance(frame_digest, str) and bool(frame_digest.strip())) or (
        isinstance(backend, str) and bool(backend.strip())
    )
    return bool(has_dims or has_meta)


def capture_live_desktop_frame() -> dict[str, Any] | None:
    """Attempt a strictly read-only live OS desktop/viewport capture.

    Returns a frame metadata dictionary or ``None`` if unavailable, headless,
    or if capture fails. Never imports or mutates ``fractalpus.ghost_hands``.
    """
    captured_at = _utc_now_iso()
    dpi = 96
    window_title = "desktop"

    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            if hasattr(user32, "GetDpiForSystem"):
                detected_dpi = int(user32.GetDpiForSystem())
                if detected_dpi > 0:
                    dpi = detected_dpi
            if hasattr(user32, "GetForegroundWindow") and hasattr(
                user32, "GetWindowTextW"
            ):
                hwnd = user32.GetForegroundWindow()
                if hwnd:
                    buf = ctypes.create_unicode_buffer(256)
                    length = int(user32.GetWindowTextW(hwnd, buf, 256))
                    if length > 0 and buf.value.strip():
                        window_title = buf.value.strip()
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            logging.getLogger(__name__).debug("win32 dpi/title lookup skipped: %s", exc)

    try:
        from PIL import ImageGrab  # type: ignore[import-not-found]

        img = ImageGrab.grab()
        if img is not None and getattr(img, "size", None):
            width, height = int(img.size[0]), int(img.size[1])
            if width > 0 and height > 0:
                digest = hashlib.sha256(img.tobytes()).hexdigest()
                return {
                    "width": width,
                    "height": height,
                    "dpi": dpi,
                    "window_title": window_title,
                    "surface_id": "desktop:live-0",
                    "frame_digest": digest,
                    "captured_at_utc": captured_at,
                    "backend": "pil_imagegrab",
                    "is_pixel_capture": True,
                }
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        logging.getLogger(__name__).debug("PIL ImageGrab capture skipped: %s", exc)

    if sys.platform == "win32":
        try:
            user32 = ctypes.windll.user32
            width = int(user32.GetSystemMetrics(0))
            height = int(user32.GetSystemMetrics(1))
            if width > 0 and height > 0:
                raw = f"win32-metrics:{width}x{height}:{dpi}:{window_title}:{captured_at}"
                digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
                return {
                    "width": width,
                    "height": height,
                    "dpi": dpi,
                    "window_title": window_title,
                    "surface_id": "desktop:live-0",
                    "frame_digest": digest,
                    "captured_at_utc": captured_at,
                    "backend": "win32_system_metrics",
                    "is_pixel_capture": False,
                }
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            logging.getLogger(__name__).debug("win32 metrics fallback failed: %s", exc)
            return None

    return None


def make_synthetic_frame() -> dict[str, Any]:
    """Return a deterministic synthetic desktop frame for unit verification."""
    width = 1920
    height = 1080
    dpi = 96
    surface_id = "desktop:synthetic-0"
    payload = f"synthetic-frame:{surface_id}:{width}x{height}:dpi={dpi}".encode()
    return {
        "width": width,
        "height": height,
        "dpi": dpi,
        "window_title": "synthetic-desktop",
        "surface_id": surface_id,
        "frame_digest": hashlib.sha256(payload).hexdigest(),
        "captured_at_utc": "2026-01-01T00:00:00+00:00",
        "backend": "synthetic",
    }


def _run_stage(name: str, fn: Callable[[], str]) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        detail = fn()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "name": name,
            "ok": True,
            "elapsed_ms": round(elapsed_ms, 3),
            "detail": detail,
        }
    except Exception as exc:  # noqa: BLE001 - stage runner must capture all errors into receipt
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "name": name,
            "ok": False,
            "elapsed_ms": round(elapsed_ms, 3),
            "detail": "",
            "error": f"{type(exc).__name__}: {exc}",
        }


def run_desktop_fabric_smoke(
    *,
    prefer_live: bool = False,
    synthetic: bool = False,
    capture_fn: Callable[[], dict[str, Any] | None] | None = None,
    output_path: str | Path | None = None,
    trajectory_expected: Sequence[TrajectoryEvent] | None = None,
    trajectory_observed: Sequence[TrajectoryEvent] | None = None,
    drift_tolerances: DriftTolerance | None = None,
) -> dict[str, Any]:
    """Run a desktop frame through the merged ``fractalpus.world_fabric`` stages."""
    t_start = time.perf_counter()
    fallback_reason: str | None = None

    if synthetic or not prefer_live:
        frame = make_synthetic_frame()
        provenance = "synthetic_frame"
        verification_tier = "unit_verified"
    else:
        fn = capture_fn or capture_live_desktop_frame
        live_frame: dict[str, Any] | None = None
        try:
            candidate = fn()
            if _is_valid_live_frame(candidate):
                live_frame = candidate
            else:
                fallback_reason = "live_capture_unavailable_or_empty"
        except Exception as exc:  # noqa: BLE001 - injectable capture_fn boundary must fall back honestly
            fallback_reason = f"live_capture_error:{type(exc).__name__}: {exc}"

        if live_frame is not None:
            frame = live_frame
            backend = str(live_frame.get("backend") or "")
            is_pixel_capture = live_frame.get("is_pixel_capture")
            if backend == "win32_system_metrics" or is_pixel_capture is False:
                provenance = "metrics_fallback"
                verification_tier = "degraded_metrics_only"
                fallback_reason = (
                    "win32_system_metrics_no_pixels_captured"
                    if backend == "win32_system_metrics"
                    else f"{backend or 'unknown'}_no_pixels_captured"
                )
            else:
                provenance = "live_desktop"
                verification_tier = "live_verified"
        else:
            frame = make_synthetic_frame()
            provenance = "synthetic_frame"
            verification_tier = "unit_verified"

    width = int(frame.get("width") or 1920)
    height = int(frame.get("height") or 1080)
    dpi = float(frame.get("dpi") or 96)
    surface_id = str(frame.get("surface_id") or "desktop:0")
    frame_digest = str(frame.get("frame_digest") or "")
    pixel_hash = frame_digest[:16] if len(frame_digest) >= 16 else frame_digest.ljust(16, "0")
    if not all(ch in "0123456789abcdefABCDEF" for ch in pixel_hash):
        pixel_hash = hashlib.sha256(frame_digest.encode("utf-8")).hexdigest()[:16]

    raw_bounds = {
        "left": 0,
        "top": 0,
        "right": width,
        "bottom": height,
        "client_offset_x": 0,
        "client_offset_y": 0,
        "client_width": width,
        "client_height": height,
        "dpi": int(dpi),
        "monitor_left": 0,
        "monitor_top": 0,
        "monitor_right": width,
        "monitor_bottom": height,
    }
    surface_obs = {
        "surface_id": surface_id,
        "seat_id": "seat-smoke-a",
        "bounds": {"x1": 0, "y1": 0, "x2": width, "y2": height},
        "dirty_regions": [],
        "dpi": dpi,
        "frame_id": "frame-1",
        "observed_at": 1.0,
    }
    tile_w = max(1, min(256, width))
    tile_h = max(1, min(256, height))

    def _stage_surface_identity() -> str:
        from fractalpus.world_fabric.surface_identity_tracker import (
            SurfaceIdentityTracker,
        )

        tracker = SurfaceIdentityTracker()
        receipt = tracker.observe(surface_obs)
        if not receipt.get("ok"):
            raise RuntimeError(f"surface_identity failed: {receipt.get('error')}")
        return f"logical_surface_id={receipt['logical_surface_id']}"

    def _stage_viewport_bounds_normalizer() -> str:
        from fractalpus.world_fabric.viewport_bounds_normalizer import (
            denormalize_viewport_box,
            logical_to_physical_box,
            normalize_viewport_box,
        )

        box = (0, 0, tile_w, tile_h)
        norm = normalize_viewport_box(raw_bounds, box, frame="window", space="physical")
        if not norm.get("ok"):
            raise RuntimeError(f"normalize_viewport_box failed: {norm.get('error')}")
        denorm = denormalize_viewport_box(
            raw_bounds, norm["box"], frame="window", space="physical"
        )
        if not denorm.get("ok"):
            raise RuntimeError(f"denormalize_viewport_box failed: {denorm.get('error')}")
        phys = logical_to_physical_box(box, dpi=dpi)
        if not phys.get("ok"):
            raise RuntimeError(f"logical_to_physical_box failed: {phys.get('error')}")
        return f"roundtrip_box={denorm['box']} dpi={dpi}"

    def _stage_dirty_region_hash_cache() -> str:
        from fractalpus.world_fabric.dirty_region_hash_cache import (
            DirtyRegionHashCache,
            TileRegionRecord,
        )

        cache = DirtyRegionHashCache()
        rec = TileRegionRecord(
            tile_id="tile:0,0",
            x=0,
            y=0,
            width=tile_w,
            height=tile_h,
            digest=frame_digest or pixel_hash,
            surface_id=surface_id,
            frame_epoch=1,
        )
        put_res = cache.put(rec, {"tile": "smoke"}, seat_id="seat-smoke-a")
        if not put_res.get("ok"):
            raise RuntimeError(f"cache.put failed: {put_res.get('error')}")
        get_res = cache.get(rec, seat_id="seat-smoke-b")
        if not (get_res.get("ok") and get_res.get("hit")):
            raise RuntimeError(f"cache.get miss: {get_res}")
        return f"cross_seat_reuse={get_res.get('cross_seat_reuse')}"

    def _stage_tile_coherence() -> str:
        from fractalpus.world_fabric.tile_coherence_validator import (
            TileCoherenceValidator,
            TileFrameStamp,
        )

        validator = TileCoherenceValidator()
        stamp = TileFrameStamp(
            surface_id=surface_id,
            tile_id="tile:0,0",
            epoch=1,
            gen=1,
            content_hash=frame_digest or pixel_hash,
            seat_id="seat-smoke-a",
            updated_ms=100,
            ttl_ms=5000,
        )
        res = validator.validate(stamp, now_ms=150)
        if not (res.ok and res.coherent):
            raise RuntimeError(f"tile_coherence failed: {res.reason_codes}")
        return f"action={res.action} coherent={res.coherent}"

    def _stage_cross_seat_routing() -> str:
        from fractalpus.world_fabric.cross_seat_grounding_router import (
            CrossSeatGroundingRouter,
        )
        from fractalpus.world_fabric.dirty_region_hash_cache import TileRegionRecord

        router = CrossSeatGroundingRouter()
        rec = TileRegionRecord(
            tile_id="tile:0,0",
            x=0,
            y=0,
            width=tile_w,
            height=tile_h,
            digest=frame_digest or pixel_hash,
            surface_id=surface_id,
            frame_epoch=1,
        )
        d1 = router.route(
            seat_id="seat-smoke-a",
            surface_id=surface_id,
            query_key="smoke-query",
            frame_version=1,
            observation=surface_obs,
            tile_record=rec,
        )
        router.record_resolved(
            seat_id="seat-smoke-a",
            surface_id=surface_id,
            query_key="smoke-query",
            logical_surface_id=d1.logical_surface_id,
            tile_record=rec,
            payload={"ok": True},
            frame_version=1,
        )
        d2 = router.route(
            seat_id="seat-smoke-b",
            surface_id=surface_id,
            query_key="smoke-query",
            frame_version=1,
            tile_record=rec,
        )
        return f"seat_a={d1.action} seat_b={d2.action}"

    def _stage_world_state_replay() -> str:
        from fractalpus.world_fabric.world_state_replay_debugger import (
            WorldStateReplayDebugger,
        )

        dbg = WorldStateReplayDebugger()
        dbg.record(
            "fanout_write_accepted",
            surface_id=surface_id,
            tile_key="tile:0,0",
            seat_id="seat-smoke-a",
            epoch=1,
            payload={"frame_digest": pixel_hash},
        )
        chain = dbg.verify_chain()
        if not chain.valid:
            raise RuntimeError(f"verify_chain failed: {chain.reason}")
        replay_res = dbg.replay()
        if not replay_res.matched:
            raise RuntimeError("replay did not match recorded chain")
        return f"checked_count={chain.checked_count} matched={replay_res.matched}"

    def _stage_uia_pixel_fusion() -> str:
        from fractalpus.world_fabric.uia_pixel_fusion_matcher import (
            ElementBounds,
            UIAElementObservation,
            match_element_observation,
        )
        from fractalpus.world_fabric.uia_readonly_snapshot_cache import (
            UIAReadOnlySnapshotCache,
        )

        elem = UIAElementObservation(
            element_id="elem-smoke-0",
            role="pane",
            name="desktop-root",
            bounds=ElementBounds(x=0.0, y=0.0, width=float(tile_w), height=float(tile_h)),
            pixel_hash=pixel_hash,
            age_ms=10,
            frame_epoch=1,
        )
        cache = UIAReadOnlySnapshotCache()
        cache.put_snapshot(
            window_id=surface_id,
            tree_hash=pixel_hash,
            snapshot={"elements": {"elem-smoke-0": elem}},
            seat_id="seat-smoke-a",
            cache_epoch=1,
        )
        verdict = match_element_observation(elem, elem)
        if not verdict.ok:
            raise RuntimeError(f"fusion verdict failed: {verdict.reasons}")
        return f"status={verdict.status} confidence={verdict.confidence:.3f}"

    stages = [
        _run_stage("surface_identity", _stage_surface_identity),
        _run_stage("viewport_bounds_normalizer", _stage_viewport_bounds_normalizer),
        _run_stage("dirty_region_hash_cache", _stage_dirty_region_hash_cache),
        _run_stage("tile_coherence", _stage_tile_coherence),
        _run_stage("cross_seat_routing", _stage_cross_seat_routing),
        _run_stage("world_state_replay", _stage_world_state_replay),
        _run_stage("uia_pixel_fusion", _stage_uia_pixel_fusion),
    ]

    errors = [
        f"{stage['name']}: {stage['error']}"
        for stage in stages
        if not stage["ok"] and stage.get("error")
    ]

    if trajectory_expected is not None and trajectory_observed is not None:
        exp_traj = trajectory_expected
        obs_traj = trajectory_observed
        drift_source_prov = provenance
    else:
        ref_traj = build_reference_hardware_trajectory(
            width,
            height,
            provenance="hardware_os" if provenance == "live_desktop" else provenance,
        )
        exp_traj = trajectory_expected if trajectory_expected is not None else ref_traj
        obs_traj = trajectory_observed if trajectory_observed is not None else ref_traj
        drift_source_prov = (
            "hardware_os" if provenance == "live_desktop" else provenance
        )

    drift_receipt = verify_trajectory_drift(
        exp_traj,
        obs_traj,
        tolerance=drift_tolerances,
        source_provenance=drift_source_prov,
    )
    if not drift_receipt.ok and (
        trajectory_expected is not None or trajectory_observed is not None
    ):
        errors.append(f"trajectory_drift: verdict={drift_receipt.verdict}")
        if verification_tier == "live_verified":
            verification_tier = "degraded_rejected"

    total_elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 3)

    result: dict[str, Any] = {
        "ok": len(errors) == 0,
        "verification_tier": verification_tier,
        "provenance": provenance,
        "stages": stages,
        "elapsed_ms": total_elapsed_ms,
        "errors": errors,
        "trajectory_drift": drift_receipt.to_dict(),
        "frame_summary": {
            "width": width,
            "height": height,
            "dpi": dpi,
            "surface_id": surface_id,
            "backend": str(frame.get("backend") or "unknown"),
            "frame_digest_prefix": frame_digest[:16],
        },
    }
    if fallback_reason is not None:
        result["fallback_reason"] = fallback_reason

    if output_path is not None:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(out, json.dumps(result, indent=2) + "\n")

    return result
