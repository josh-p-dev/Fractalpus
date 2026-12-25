"""Self-registering cellular guard package for `hooks/fractal_topology_guard.py`.

Each non-underscore sibling module (excluding `self_test`) is auto-discovered
once per process via `pkgutil.iter_modules` relative to this directory and
registers its handlers with `@register_guard(priority=..., phases=...)`.
"""

from __future__ import annotations

import importlib
import importlib.util
import pkgutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

_GUARDS_DIR = Path(__file__).resolve().parent
_EXCLUDED_MODULES = frozenset({"self_test"})

GuardHandler = Callable[["GuardContext"], dict[str, Any] | None]


@dataclass(frozen=True)
class GuardSpec:
    """Metadata for a single registered guard cell."""

    name: str
    priority: int
    phases: tuple[str, ...]
    handler: GuardHandler


@dataclass
class GuardContext:
    """Mutable per-invocation context passed through registered guard cells."""

    payload: dict[str, Any]
    ws_root: Path | None
    topo: dict[str, Any]
    tool_name: str | None
    args: dict[str, Any]
    harness: Any
    level: str
    velocity_tier: str
    forbid_edit_levels: set[str]
    law_val: str
    l2_mode: str
    sniper_max_files: int
    # Populated lazily / shared across PreToolUse guards
    active_leases: list[dict[str, Any]] = field(default_factory=list)
    lease_error: str | None = None
    caller_cid: str = ""
    is_cmd: bool = False
    cmd_text: str = ""
    is_direct_edit: bool = False
    extracted_targets: list[str] = field(default_factory=list)
    allowed_globs: list[str] = field(default_factory=list)
    allowed_dirs: list[Path] = field(default_factory=list)
    is_sniper_ctx: bool = False
    sniper_files: list[str] = field(default_factory=list)
    is_l2_sniper: bool = False
    is_declared_l1_sniper: bool = False
    is_cos_ops: bool = False
    anti_serial_msg: str = ""
    # Scratch bag for cross-cell flags within a single handle_payload call
    extras: dict[str, Any] = field(default_factory=dict)


_REGISTRY: dict[str, GuardSpec] = {}
_DISCOVERED = False


def register_guard(
    *,
    priority: int = 100,
    phases: tuple[str, ...] = ("PreToolUse",),
    name: str | None = None,
) -> Callable[[GuardHandler], GuardHandler]:
    """Decorator registering a guard handler for one or more hook phases."""

    def _decorator(fn: GuardHandler) -> GuardHandler:
        spec_name = name or f"{fn.__module__.rsplit('.', 1)[-1]}:{fn.__name__}"
        _REGISTRY[spec_name] = GuardSpec(
            name=spec_name,
            priority=int(priority),
            phases=tuple(phases),
            handler=fn,
        )
        return fn

    return _decorator


def _import_guard_module(mod_name: str) -> None:
    """Import a sibling guard module reliably under both package and script loading."""
    full_name = f"{__name__}.{mod_name}"
    if full_name in sys.modules:
        return
    try:
        if __package__:
            importlib.import_module(f".{mod_name}", package=__name__)
            return
    except ImportError:
        pass
    mod_path = _GUARDS_DIR / f"{mod_name}.py"
    if not mod_path.is_file():
        return
    spec = importlib.util.spec_from_file_location(full_name, mod_path)
    if spec is None or spec.loader is None:
        return
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)


def discover_guards(*, force: bool = False) -> list[GuardSpec]:
    """Discover and cache all non-underscore sibling guard cells (excluding `self_test`)."""
    global _DISCOVERED
    if _DISCOVERED and not force:
        return sorted(_REGISTRY.values(), key=lambda s: (s.priority, s.name))
    if force:
        _REGISTRY.clear()
        _DISCOVERED = False
    names = sorted(
        info.name
        for info in pkgutil.iter_modules([str(_GUARDS_DIR)])
        if not info.name.startswith("_") and info.name not in _EXCLUDED_MODULES
    )
    for mod_name in names:
        _import_guard_module(mod_name)
    _DISCOVERED = True
    return sorted(_REGISTRY.values(), key=lambda s: (s.priority, s.name))


def get_guards_for_phase(phase: str) -> list[GuardSpec]:
    """Return discovered guard specs registered for `phase`, ordered by priority."""
    return [spec for spec in discover_guards() if phase in spec.phases]


def reset_guard_registry() -> None:
    """Clear the registry and discovery flag (primarily for tests)."""
    global _DISCOVERED
    _REGISTRY.clear()
    _DISCOVERED = False


def run_phase(phase: str, ctx: GuardContext) -> dict[str, Any] | None:
    """Execute registered guards for `phase` in priority order until one responds."""
    for spec in get_guards_for_phase(phase):
        res = spec.handler(ctx)
        if res is not None:
            return res
    return None


__all__ = [
    "GuardContext",
    "GuardHandler",
    "GuardSpec",
    "discover_guards",
    "get_guards_for_phase",
    "register_guard",
    "reset_guard_registry",
    "run_phase",
]
