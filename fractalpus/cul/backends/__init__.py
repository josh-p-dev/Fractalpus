"""Cellular desktop backend protocol and dynamic self-registration registry.

Backends in ``fractalpus/cul/backends/`` self-register at import time via
:func:`register_backend`. Callers discover and select platform backends
dynamically via :func:`discover_backends` and :func:`get_backend` without
hardcoded OS switchboards.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from fractalpus.cul.grounding_cascade import AXNode

__all__ = [
    "ActionResult",
    "BackendCapabilities",
    "CaptureResult",
    "DesktopBackendProtocol",
    "WindowInfo",
    "discover_backends",
    "get_backend",
    "list_registered_backends",
    "register_backend",
    "unregister_backend",
]


@dataclass(frozen=True)
class BackendCapabilities:
    """Honest runtime capability and permission report for a desktop backend."""

    platform_id: str
    backend_name: str
    available: bool
    reason: str
    accessibility_trusted: bool = False
    screen_recording_granted: bool = False
    supports_mouse: bool = False
    supports_keyboard: bool = False
    supports_ax_tree: bool = False
    supports_screen_capture: bool = False
    remediation: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class WindowInfo:
    """Normalized desktop window metadata."""

    window_id: int
    title: str
    owner_name: str = ""
    pid: int = 0
    bbox: tuple[int, int, int, int] = (0, 0, 0, 0)
    is_on_screen: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaptureResult:
    """Outcome of a privacy-checked screen or window capture."""

    ok: bool
    path: str | None = None
    width: int = 0
    height: int = 0
    redacted_regions: tuple[tuple[int, int, int, int], ...] = ()
    reason: str = "ok"
    backend: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionResult:
    """Outcome of a desktop actuation or window-management call."""

    ok: bool
    action: str
    reason: str = "ok"
    backend: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class DesktopBackendProtocol(Protocol):
    """Typed contract implemented by every OS-native Ghost Hands backend cell."""

    backend_name: str
    supported_platforms: tuple[str, ...]

    def probe_capabilities(self) -> BackendCapabilities: ...

    def capture_frame(
        self,
        output_path: str | Path | None = None,
        *,
        window_id: int | None = None,
        sensitive_regions: Sequence[tuple[int, int, int, int]] = (),
    ) -> CaptureResult: ...

    def query_ax_tree(
        self,
        *,
        pid: int | None = None,
        max_depth: int = 6,
    ) -> list[AXNode]: ...

    def click(self, x: float, y: float, *, button: str = "left") -> ActionResult: ...

    def double_click(self, x: float, y: float, *, button: str = "left") -> ActionResult: ...

    def right_click(self, x: float, y: float) -> ActionResult: ...

    def drag(
        self,
        start_x: float,
        start_y: float,
        end_x: float,
        end_y: float,
        *,
        steps: int = 10,
        duration_s: float = 0.2,
    ) -> ActionResult: ...

    def scroll(
        self,
        delta_x: int = 0,
        delta_y: int = 0,
        *,
        x: float | None = None,
        y: float | None = None,
    ) -> ActionResult: ...

    def type_text(self, text: str, *, interval_s: float = 0.0) -> ActionResult: ...

    def hotkey(self, *keys: str) -> ActionResult: ...

    def list_windows(self) -> list[WindowInfo]: ...

    def focus_window(
        self,
        window_id: int | None = None,
        *,
        pid: int | None = None,
        title_substring: str | None = None,
    ) -> ActionResult: ...


BackendFactory = Callable[[], DesktopBackendProtocol]

_BACKEND_REGISTRY: dict[str, BackendFactory] = {}
_DISCOVERED: bool = False


def register_backend(name: str, factory: BackendFactory) -> None:
    """Register a desktop backend factory under ``name``."""
    clean_name = name.strip().lower()
    if not clean_name:
        raise ValueError("Backend name must be non-empty.")
    _BACKEND_REGISTRY[clean_name] = factory


def unregister_backend(name: str) -> bool:
    """Remove a backend factory from the registry if present."""
    return _BACKEND_REGISTRY.pop(name.strip().lower(), None) is not None


def list_registered_backends() -> dict[str, BackendFactory]:
    """Return a shallow copy of currently registered backend factories."""
    return dict(_BACKEND_REGISTRY)


def discover_backends(*, force_reload: bool = False) -> dict[str, BackendFactory]:
    """Dynamically import sibling backend cells so each self-registers."""
    global _DISCOVERED
    if _DISCOVERED and not force_reload:
        return dict(_BACKEND_REGISTRY)

    package_path = globals().get("__path__")
    if package_path is not None:
        for module_info in pkgutil.iter_modules(package_path):
            if module_info.name.startswith("_"):
                continue
            full_name = f"{__name__}.{module_info.name}"
            if force_reload and full_name in sys.modules:
                importlib.reload(sys.modules[full_name])
            else:
                importlib.import_module(full_name)

    _DISCOVERED = True
    return dict(_BACKEND_REGISTRY)


def get_backend(
    platform_name: str | None = None,
    *,
    backend_name: str | None = None,
) -> DesktopBackendProtocol | None:
    """Discover and instantiate the matching desktop backend for a platform."""
    registry = discover_backends()

    if backend_name is not None:
        factory = registry.get(backend_name.strip().lower())
        return factory() if factory is not None else None

    target_platform = (platform_name or sys.platform).strip().lower()
    for factory in registry.values():
        instance = factory()
        supported = tuple(p.lower() for p in getattr(instance, "supported_platforms", ()))
        if target_platform in supported:
            return instance
    return None
