"""Heavy application drivers for Ghost Hands (Blender, DAW/OSC/MIDI, Browser/IDE)."""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any

from .blender_bpy_driver import (
    WINDOWS_CREATE_NO_WINDOW,
    BlenderBpyDriver,
    beat_ms_to_frame,
    beat_sync_error_ms,
    generate_bpy_scene_script,
    probe_blender_capability,
)
from .browser_ide_driver import (
    BrowserIdeWorkflowDriver,
    DeoptPolicy,
    probe_browser_ide_capability,
    validate_capture_path,
    validate_remote_target_url,
)
from .daw_osc_midi_driver import (
    DawOscMidiDriver,
    decode_osc_bundle,
    decode_osc_message,
    encode_osc_bundle,
    encode_osc_message,
    generate_reascript_lua,
    generate_reascript_python,
    generate_smf_bytes,
    parse_smf_header,
    probe_daw_capability,
    verify_osc_udp_loopback,
)


def discover_heavy_app_drivers() -> dict[str, Any]:
    """Run non-intrusive capability probes across all heavy application drivers."""
    return {
        "blender": probe_blender_capability(),
        "daw": probe_daw_capability(),
        "browser_ide": probe_browser_ide_capability(),
    }


def run_heavy_app_crucible_checks(
    drivers: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Run protocol-loopback crucible checks for the requested heavy app drivers."""
    selected = tuple(drivers) if drivers is not None else ("blender", "daw", "browser_ide")
    results: list[dict[str, Any]] = []

    for driver_name in selected:
        started = time.perf_counter()
        capability: dict[str, Any] = {}
        details: dict[str, Any] = {}
        error: str | None = None
        ok = False
        try:
            if driver_name == "blender":
                capability = probe_blender_capability()
                fps = 60.0
                sample_beats_ms = (0.0, 123.4, 500.0, 1000.0)
                frames = [beat_ms_to_frame(t, fps) for t in sample_beats_ms]
                sync_errors = [
                    beat_sync_error_ms(t, f, fps)
                    for t, f in zip(sample_beats_ms, frames, strict=True)
                ]
                max_sync_error_ms = max(sync_errors, default=0.0)
                script = generate_bpy_scene_script(
                    scene_name="CrucibleBeatScene",
                    fps=fps,
                    beat_timestamps_ms=sample_beats_ms,
                )
                details = {
                    "fps": fps,
                    "frames": frames,
                    "max_sync_error_ms": max_sync_error_ms,
                    "script_len": len(script),
                }
                ok = max_sync_error_ms <= 8.34 and len(script) > 0
            elif driver_name == "daw":
                capability = probe_daw_capability()
                osc = verify_osc_udp_loopback()
                smf0 = parse_smf_header(generate_smf_bytes(smf_type=0))
                smf1 = parse_smf_header(generate_smf_bytes(smf_type=1))
                lua_script = generate_reascript_lua()
                details = {
                    "osc_ok": bool(osc.get("ok")),
                    "osc_latency_ms": osc.get("latency_ms"),
                    "smf0_valid": bool(smf0.get("valid")),
                    "smf1_valid": bool(smf1.get("valid")),
                    "reascript_lua_len": len(lua_script),
                }
                ok = (
                    bool(osc.get("ok"))
                    and bool(smf0.get("valid"))
                    and bool(smf1.get("valid"))
                    and len(lua_script) > 0
                )
            elif driver_name == "browser_ide":
                capability = probe_browser_ide_capability()
                policy = DeoptPolicy()
                driver = BrowserIdeWorkflowDriver(policy)
                empty_plan = driver.plan_workflow([])
                blocked_urls: list[str] = []
                for bad_url in ("file:///etc/passwd", "http://169.254.169.254/latest/meta-data/"):
                    try:
                        driver.plan_workflow([{"url": bad_url}])
                    except ValueError:
                        blocked_urls.append(bad_url)
                details = {
                    "empty_plan_count": empty_plan.get("count", 0),
                    "ssrf_blocked_count": len(blocked_urls),
                }
                ok = empty_plan.get("count", -1) == 0 and len(blocked_urls) == 2
            else:
                error = f"Unknown heavy app driver: {driver_name!r}"
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            ok = False

        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        results.append(
            {
                "driver": driver_name,
                "ok": ok,
                "execution_mode": "protocol_loopback",
                "live_verified": False,
                "os_app_state_delta": False,
                "capability": capability,
                "details": details,
                "error": error,
                "duration_ms": duration_ms,
            }
        )

    return results


__all__ = [
    "WINDOWS_CREATE_NO_WINDOW",
    "BlenderBpyDriver",
    "BrowserIdeWorkflowDriver",
    "DawOscMidiDriver",
    "DeoptPolicy",
    "beat_ms_to_frame",
    "beat_sync_error_ms",
    "decode_osc_bundle",
    "decode_osc_message",
    "discover_heavy_app_drivers",
    "encode_osc_bundle",
    "encode_osc_message",
    "generate_bpy_scene_script",
    "generate_reascript_lua",
    "generate_reascript_python",
    "generate_smf_bytes",
    "parse_smf_header",
    "probe_blender_capability",
    "probe_browser_ide_capability",
    "probe_daw_capability",
    "run_heavy_app_crucible_checks",
    "validate_capture_path",
    "validate_remote_target_url",
    "verify_osc_udp_loopback",
]
