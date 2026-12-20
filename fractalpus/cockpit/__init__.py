"""Fractalpus Swarm Cockpit package.

Uses PEP 562 lazy imports so importing ``fractalpus.cockpit`` stays
lightweight and decoupled from individual submodules.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "ActorContext",
    "SwarmEvent",
    "EventSubscriber",
    "EventBus",
    "actor_context",
    "current_actor",
    "StateIndex",
    "ControlPlane",
    "CockpitAnomalyMonitor",
    "CockpitServer",
    "FleetBridgeConfig",
    "FleetTelemetryBridge",
    "CockpitStack",
    "build_cockpit_stack",
]

_EXPORT_MAP: dict[str, str] = {
    "ActorContext": ".event_bus",
    "SwarmEvent": ".event_bus",
    "EventSubscriber": ".event_bus",
    "EventBus": ".event_bus",
    "actor_context": ".event_bus",
    "current_actor": ".event_bus",
    "StateIndex": ".state_index",
    "ControlPlane": ".controls",
    "CockpitAnomalyMonitor": ".anomaly",
    "CockpitServer": ".server",
    "FleetBridgeConfig": ".fleet_bridge",
    "FleetTelemetryBridge": ".fleet_bridge",
    "CockpitStack": ".fleet_bridge",
    "build_cockpit_stack": ".fleet_bridge",
}


def __getattr__(name: str) -> Any:
    module_name = _EXPORT_MAP.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name, __name__)
    return getattr(module, name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(__all__))
