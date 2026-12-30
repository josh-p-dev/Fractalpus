"""Heavy-App Workflow Packs registry for Ghost Hands (`GH-INT-008`).

Registers Channel-1 heavy-app workflow packs backed by
:mod:`fractalpus.ghost_hands.heavy_app_drivers` while preserving strict
Honesty Ladder semantics (``protocol_loopback_only`` when live OS apps are
not attached).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

__all__ = [
    "HEAVY_APP_WORKFLOW_PACKS",
    "HeavyAppWorkflowPack",
    "discover_registered_heavy_app_packs",
    "get_heavy_app_pack",
    "list_heavy_app_packs",
]


@dataclass(frozen=True)
class HeavyAppWorkflowPack:
    """Descriptor for a registered Ghost Hands heavy-app workflow pack."""

    pack_id: str
    name: str
    driver_key: str
    channel: str
    description: str
    capabilities: tuple[str, ...]
    requires_deopt_policy: bool = False
    privacy_rail: str = "bucket_a_local_only"
    anti_theater_notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["capabilities"] = list(self.capabilities)
        return payload


HEAVY_APP_WORKFLOW_PACKS: dict[str, HeavyAppWorkflowPack] = {
    "blender_3d_beat_locked": HeavyAppWorkflowPack(
        pack_id="blender_3d_beat_locked",
        name="Blender 3D Beat-Locked Animation",
        driver_key="blender",
        channel="channel_1_bpy_json_rpc_script",
        description=(
            "Channel-1 bpy JSON-RPC/script driver for beat-locked 3D animation "
            "using beat_ms_to_frame with <= +-8.34 ms sync at 60 fps."
        ),
        capabilities=(
            "bpy_json_rpc",
            "bpy_scene_script_generation",
            "beat_ms_to_frame",
            "beat_sync_60fps_8_34ms",
        ),
        requires_deopt_policy=False,
        privacy_rail="bucket_a_local_only",
        anti_theater_notes=(
            "Live verification requires an attached Blender process producing "
            "an observed OS app state delta; otherwise reports protocol_loopback_only."
        ),
    ),
    "daw_osc_midi_production": HeavyAppWorkflowPack(
        pack_id="daw_osc_midi_production",
        name="DAW OSC/MIDI/ReaScript Production",
        driver_key="daw",
        channel="channel_1_osc_midi_reascript",
        description=(
            "Channel-1 OSC 1.0 UDP, SMF Type 0/1 MIDI, and ReaScript Lua/Python "
            "bridge for DAW session automation and verification."
        ),
        capabilities=(
            "osc_1_0_udp",
            "smf_type_0",
            "smf_type_1",
            "reascript_lua_bridge",
            "reascript_python_bridge",
        ),
        requires_deopt_policy=False,
        privacy_rail="bucket_a_local_only",
        anti_theater_notes=(
            "OSC loopback and SMF byte validation are protocol_loopback checks "
            "and never claim live_verified without an attached DAW state delta."
        ),
    ),
    "browser_ide_os_workflow": HeavyAppWorkflowPack(
        pack_id="browser_ide_os_workflow",
        name="Multi-Tab Browser & IDE/OS Workflow",
        driver_key="browser_ide",
        channel="channel_1_cdp_ide_os_shortcuts",
        description=(
            "Channel-1 CDP, IDE, and OS Explorer shortcut workflows with "
            "mandatory deopt_policy, zero invented tab caps, and Bucket-A privacy."
        ),
        capabilities=(
            "cdp_browser_workflow",
            "ide_shortcut_workflow",
            "os_explorer_shortcuts",
            "mandatory_deopt_policy",
            "ssrf_guard",
            "zero_invented_tab_caps",
        ),
        requires_deopt_policy=True,
        privacy_rail="bucket_a_local_only",
        anti_theater_notes=(
            "Workflow planning and SSRF guard checks run in protocol_loopback_only "
            "mode until a live browser/IDE/OS app delta is verified."
        ),
    ),
}


def list_heavy_app_packs() -> list[dict[str, Any]]:
    """Return all registered heavy-app workflow packs as JSON-ready dicts."""
    return [pack.to_dict() for pack in HEAVY_APP_WORKFLOW_PACKS.values()]


def get_heavy_app_pack(pack_id: str) -> HeavyAppWorkflowPack | None:
    """Look up a registered heavy-app workflow pack by ``pack_id``."""
    return HEAVY_APP_WORKFLOW_PACKS.get(pack_id)


def discover_registered_heavy_app_packs() -> dict[str, Any]:
    """Combine registered workflow packs with live driver discovery.

    Gracefully preserves honest ``protocol_loopback_only`` mode when
    :func:`fractalpus.ghost_hands.heavy_app_drivers.discover_heavy_app_drivers`
    is unavailable or no live OS apps are attached.
    """
    packs = list_heavy_app_packs()
    driver_discovery: dict[str, Any]
    discovery_error: str | None = None

    try:
        from fractalpus.ghost_hands.heavy_app_drivers import (
            discover_heavy_app_drivers,
        )

        raw = discover_heavy_app_drivers()
        driver_discovery = dict(raw) if isinstance(raw, dict) else {"raw": raw}
    except Exception as exc:  # noqa: BLE001 — degrade honestly to protocol_loopback_only
        discovery_error = f"{type(exc).__name__}: {exc}"
        driver_discovery = {
            "execution_mode": "protocol_loopback_only",
            "live_verified": False,
            "drivers": {},
        }

    drivers_map = driver_discovery.get("drivers")
    if not isinstance(drivers_map, dict):
        drivers_map = {}

    combined: list[dict[str, Any]] = []
    for pack in packs:
        key = pack["driver_key"]
        driver_info = drivers_map.get(key)
        entry = dict(pack)
        entry["driver_status"] = (
            dict(driver_info)
            if isinstance(driver_info, dict)
            else {"available": False, "execution_mode": "protocol_loopback_only"}
        )
        combined.append(entry)

    execution_mode = str(
        driver_discovery.get("execution_mode") or "protocol_loopback_only"
    )
    live_verified = bool(driver_discovery.get("live_verified", False))
    if execution_mode != "live_os_app":
        live_verified = False

    return {
        "execution_mode": execution_mode,
        "live_verified": live_verified,
        "pack_count": len(combined),
        "packs": combined,
        "drivers": driver_discovery,
        "discovery_error": discovery_error,
    }
