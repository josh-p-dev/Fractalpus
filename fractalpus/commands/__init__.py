"""Self-registering cellular CLI command registry.

Architect Extension Hook Point
------------------------------
To add a new ``fractalpus <cmd>`` command with ZERO central merge conflicts,
drop a new non-underscore module ``fractalpus/commands/<name>_cmd.py`` using
either pattern below:

1. Module-level ``COMMAND_SPEC`` (dict or :class:`CommandSpec`):

    from fractalpus.commands import CommandSpec

    def register_parser(subparsers):
        p = subparsers.add_parser("hello", help="Say hello")
        p.set_defaults(func=cmd_hello)
        return p

    def cmd_hello(args) -> int:
        print("hello")
        return 0

    COMMAND_SPEC = CommandSpec(
        name="hello",
        help="Say hello",
        register_parser=register_parser,
        handler=cmd_hello,
        group="examples",
    )

2. ``@register_command(...)`` decorator:

    from fractalpus.commands import register_command

    @register_command(name="hello", help="Say hello", group="examples")
    def cmd_hello(args) -> int:
        print("hello")
        return 0

Modules starting with ``_`` (such as ``__init__.py`` and ``_shared.py``) are
ignored. Discovery is deterministic (``sorted`` by filename), idempotent, and
records broken cell load errors without silently swallowing them.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
import threading
import uuid
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable


@dataclass(frozen=True)
class CommandSpec:
    """Metadata and hooks describing a single CLI command cell."""

    name: str
    help: str = ""
    register_parser: Callable[[Any], Any] | None = None
    handler: Callable[[Any], int] | None = None
    aliases: tuple[str, ...] = field(default_factory=tuple)
    group: str = ""
    passthrough: bool = False
    dispatch: Callable[[list[str]], int] | None = None
    priority: int = 100
    tier: str = ""


_REGISTRY_LOCK = threading.Lock()
_RELOAD_LOCK = threading.RLock()
_SCAN_STATE = threading.local()
_REGISTRY: dict[str, CommandSpec] = {}
_ALIAS_MAP: dict[str, str] = {}
_DISCOVERY_ERRORS: list[dict[str, str]] = []
_DISCOVERED_DEFAULT: bool = False
_LOADED_MODULES: set[str] = set()


def _coerce_spec(raw: CommandSpec | dict[str, Any]) -> CommandSpec:
    if isinstance(raw, CommandSpec):
        return raw
    if isinstance(raw, dict):
        aliases = raw.get("aliases", ())
        if isinstance(aliases, list):
            aliases = tuple(aliases)
        return CommandSpec(
            name=str(raw["name"]),
            help=str(raw.get("help", "")),
            register_parser=raw.get("register_parser"),
            handler=raw.get("handler"),
            aliases=tuple(aliases),
            group=str(raw.get("group", "")),
            passthrough=bool(raw.get("passthrough", False)),
            dispatch=raw.get("dispatch"),
            priority=int(raw.get("priority", 100)),
            tier=str(raw.get("tier", "")),
        )
    raise TypeError(f"Unsupported COMMAND_SPEC type: {type(raw).__name__}")


def _store_spec(
    spec: CommandSpec,
    target_registry: dict[str, CommandSpec],
    target_aliases: dict[str, str] | None = None,
) -> None:
    if target_registry is _REGISTRY:
        with _REGISTRY_LOCK:
            _REGISTRY[spec.name] = spec
            for alias in spec.aliases:
                _ALIAS_MAP[alias] = spec.name
        return
    target_registry[spec.name] = spec
    if target_aliases is not None:
        for alias in spec.aliases:
            target_aliases[alias] = spec.name


def _register_into_active(spec: CommandSpec) -> None:
    staged_reg = getattr(_SCAN_STATE, "target_registry", None)
    staged_aliases = getattr(_SCAN_STATE, "target_aliases", None)
    if staged_reg is not None:
        _store_spec(spec, staged_reg, staged_aliases)
        return
    _store_spec(spec, _REGISTRY)


def register_command(
    spec_or_name: CommandSpec | str | None = None,
    *,
    name: str | None = None,
    help: str = "",
    register_parser: Callable[[Any], Any] | None = None,
    handler: Callable[[Any], int] | None = None,
    aliases: tuple[str, ...] | list[str] = (),
    group: str = "",
    passthrough: bool = False,
    dispatch: Callable[[list[str]], int] | None = None,
    priority: int = 100,
    tier: str = "",
) -> Any:
    """Register a :class:`CommandSpec` directly or decorate a handler/dispatch function."""
    if isinstance(spec_or_name, CommandSpec):
        _register_into_active(spec_or_name)
        return spec_or_name

    resolved_name = spec_or_name if isinstance(spec_or_name, str) else name

    def _decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        cmd_name = resolved_name or fn.__name__.removeprefix("cmd_").removeprefix("_dispatch_")
        spec = CommandSpec(
            name=cmd_name,
            help=help or (fn.__doc__ or "").strip().splitlines()[0] if (help or fn.__doc__) else "",
            register_parser=register_parser,
            handler=handler if handler is not None else (None if passthrough else fn),
            aliases=tuple(aliases),
            group=group,
            passthrough=passthrough,
            dispatch=dispatch if dispatch is not None else (fn if passthrough else None),
            priority=priority,
            tier=tier,
        )
        _register_into_active(spec)
        setattr(fn, "__command_spec__", spec)
        return fn

    return _decorator


def _record_error(
    module_name: str,
    path: Path,
    exc: BaseException,
    *,
    strict: bool,
    sink: list[dict[str, str]] | None = None,
) -> None:
    entry = {
        "module": module_name,
        "path": str(path),
        "type": type(exc).__name__,
        "error": str(exc),
    }
    if sink is not None:
        sink.append(entry)
    else:
        with _REGISTRY_LOCK:
            _DISCOVERY_ERRORS.append(entry)
    msg = f"Failed to load CLI command cell '{module_name}' ({path}): {type(exc).__name__}: {exc}"
    warnings.warn(msg, RuntimeWarning, stacklevel=3)
    if strict:
        if sink is not None:
            with _REGISTRY_LOCK:
                _DISCOVERY_ERRORS.append(entry)
        raise exc


_BUILTIN_COMMAND_LOADERS: dict[str, Callable[[], Any]] = {
    "board_cmd": lambda: importlib.import_module("fractalpus.commands.board_cmd"),
    "bus_cmd": lambda: importlib.import_module("fractalpus.commands.bus_cmd"),
    "doctor_cmd": lambda: importlib.import_module("fractalpus.commands.doctor_cmd"),
    "exorcise_cmd": lambda: importlib.import_module("fractalpus.commands.exorcise_cmd"),
    "smartscripts_cmd": lambda: importlib.import_module("fractalpus.commands.smartscripts_cmd"),
    "status_cmd": lambda: importlib.import_module("fractalpus.commands.status_cmd"),
    "upgrade_cmd": lambda: importlib.import_module("fractalpus.commands.upgrade_cmd"),
}


def _collect_decorated_specs(
    mod: Any,
    target_registry: dict[str, CommandSpec],
    target_aliases: dict[str, str] | None = None,
) -> None:
    """Recover ``@register_command`` specs attached to already-imported modules."""
    loaded_mod_name = getattr(mod, "__name__", None)
    for obj in vars(mod).values():
        attached = getattr(obj, "__command_spec__", None)
        if not isinstance(attached, CommandSpec):
            continue
        if loaded_mod_name is not None and getattr(obj, "__module__", None) != loaded_mod_name:
            continue
        if attached.name not in target_registry:
            _store_spec(attached, target_registry, target_aliases)


def discover_commands(
    package_dir: str | Path | None = None,
    *,
    strict: bool = False,
    reload: bool = False,
) -> dict[str, CommandSpec]:
    """Discover and register CLI command cells from ``package_dir``.

    When ``package_dir`` is ``None`` (the default), scans ``fractalpus/commands``
    and populates the global registry idempotently. When a custom ``package_dir``
    is passed, returns a fresh snapshot dictionary of specs discovered there.
    """
    global _DISCOVERED_DEFAULT

    is_default = package_dir is None
    scan_dir = Path(__file__).resolve().parent if is_default else Path(package_dir).resolve()

    if is_default and not reload:
        with _REGISTRY_LOCK:
            if _DISCOVERED_DEFAULT:
                return dict(_REGISTRY)
            already_loaded = set(_LOADED_MODULES)
    else:
        already_loaded = set()

    if not scan_dir.is_dir():
        if is_default:
            with _REGISTRY_LOCK:
                return dict(_REGISTRY)
        return {}

    py_files = sorted(
        p for p in scan_dir.iterdir()
        if p.is_file() and p.suffix == ".py" and not p.name.startswith("_")
    )

    staged_registry: dict[str, CommandSpec] = {}
    staged_aliases: dict[str, str] = {}
    staged_loaded: set[str] = set()
    staged_errors: list[dict[str, str]] = []

    prev_reg = getattr(_SCAN_STATE, "target_registry", None)
    prev_aliases = getattr(_SCAN_STATE, "target_aliases", None)
    _SCAN_STATE.target_registry = staged_registry
    _SCAN_STATE.target_aliases = staged_aliases
    try:
        for py_file in py_files:
            stem = py_file.stem
            if is_default:
                full_name = f"{__name__}.{stem}"
                if full_name in already_loaded and not reload:
                    continue
                try:
                    if reload:
                        with _RELOAD_LOCK:
                            if stem in _BUILTIN_COMMAND_LOADERS:
                                mod = _BUILTIN_COMMAND_LOADERS[stem]()
                            else:
                                mod = importlib.import_module(full_name)
                            mod = importlib.reload(mod)
                    elif stem in _BUILTIN_COMMAND_LOADERS:
                        mod = _BUILTIN_COMMAND_LOADERS[stem]()
                    else:
                        mod = importlib.import_module(full_name)
                    staged_loaded.add(full_name)
                except Exception as exc:
                    _record_error(full_name, py_file, exc, strict=strict, sink=staged_errors)
                    continue
            else:
                temp_mod_name = f"_fractalpus_cmd_cell_{abs(hash(str(scan_dir)))}_{stem}_{uuid.uuid4().hex[:8]}"
                try:
                    spec_obj = importlib.util.spec_from_file_location(temp_mod_name, py_file)
                    if spec_obj is None or spec_obj.loader is None:
                        raise ImportError(f"Could not create module spec for {py_file}")
                    mod = importlib.util.module_from_spec(spec_obj)
                    if temp_mod_name not in sys.modules:
                        sys.modules[temp_mod_name] = mod
                    try:
                        spec_obj.loader.exec_module(mod)
                    finally:
                        if sys.modules.get(temp_mod_name) is mod:
                            sys.modules.pop(temp_mod_name, None)
                except Exception as exc:
                    _record_error(temp_mod_name, py_file, exc, strict=strict, sink=staged_errors)
                    continue

            _collect_decorated_specs(mod, staged_registry, staged_aliases)

            raw_spec = getattr(mod, "COMMAND_SPEC", None)
            if raw_spec is not None:
                try:
                    coerced = _coerce_spec(raw_spec)
                    _store_spec(coerced, staged_registry, staged_aliases)
                except Exception as exc:
                    _record_error(getattr(mod, "__name__", stem), py_file, exc, strict=strict, sink=staged_errors)
    finally:
        _SCAN_STATE.target_registry = prev_reg
        _SCAN_STATE.target_aliases = prev_aliases

    if is_default:
        with _REGISTRY_LOCK:
            if reload:
                _REGISTRY.clear()
                _REGISTRY.update(staged_registry)
                _ALIAS_MAP.clear()
                _ALIAS_MAP.update(staged_aliases)
                _LOADED_MODULES.clear()
                _LOADED_MODULES.update(staged_loaded)
                _DISCOVERY_ERRORS[:] = staged_errors
            else:
                _REGISTRY.update(staged_registry)
                _ALIAS_MAP.update(staged_aliases)
                _LOADED_MODULES.update(staged_loaded)
                if staged_errors:
                    _DISCOVERY_ERRORS.extend(staged_errors)
            _DISCOVERED_DEFAULT = True
            return dict(_REGISTRY)

    with _REGISTRY_LOCK:
        if reload:
            _DISCOVERY_ERRORS[:] = staged_errors
        elif staged_errors:
            _DISCOVERY_ERRORS.extend(staged_errors)

    return dict(staged_registry)


def get_command_registry() -> dict[str, CommandSpec]:
    """Return a shallow copy of the discovered command registry."""
    with _REGISTRY_LOCK:
        if _DISCOVERED_DEFAULT:
            return dict(_REGISTRY)
    return discover_commands()


def _try_load_single_command_module(name: str) -> CommandSpec | None:
    """Lazily load a single command cell by name without full package discovery."""
    with _REGISTRY_LOCK:
        if _DISCOVERED_DEFAULT:
            return None
    name_norm = name.strip().replace("-", "_")
    if not name_norm or not name_norm.isidentifier() or name_norm.startswith("_"):
        return None

    scan_dir = Path(__file__).resolve().parent
    for stem in (f"{name_norm}_cmd", name_norm):
        py_file = scan_dir / f"{stem}.py"
        if not py_file.is_file():
            continue
        full_name = f"{__name__}.{stem}"
        try:
            if stem in _BUILTIN_COMMAND_LOADERS:
                mod = _BUILTIN_COMMAND_LOADERS[stem]()
            else:
                mod = importlib.import_module(full_name)
        except Exception as exc:
            _record_error(full_name, py_file, exc, strict=False)
            continue

        with _REGISTRY_LOCK:
            _LOADED_MODULES.add(full_name)

        staged_reg: dict[str, CommandSpec] = {}
        staged_aliases: dict[str, str] = {}
        _collect_decorated_specs(mod, staged_reg, staged_aliases)
        raw_spec = getattr(mod, "COMMAND_SPEC", None)
        if raw_spec is not None:
            try:
                coerced = _coerce_spec(raw_spec)
                _store_spec(coerced, staged_reg, staged_aliases)
            except Exception as exc:
                _record_error(getattr(mod, "__name__", stem), py_file, exc, strict=False)

        with _REGISTRY_LOCK:
            _REGISTRY.update(staged_reg)
            _ALIAS_MAP.update(staged_aliases)
            if name in _REGISTRY:
                return _REGISTRY[name]
            target = _ALIAS_MAP.get(name)
            if target is not None:
                return _REGISTRY.get(target)
    return None


def get_command_spec(name: str) -> CommandSpec | None:
    """Look up a command spec by canonical name or alias."""
    with _REGISTRY_LOCK:
        if name in _REGISTRY:
            return _REGISTRY[name]
        target = _ALIAS_MAP.get(name)
        if target is not None:
            return _REGISTRY.get(target)
        discovered = _DISCOVERED_DEFAULT

    if not discovered:
        spec = _try_load_single_command_module(name)
        if spec is not None:
            return spec
        discover_commands()
        with _REGISTRY_LOCK:
            if name in _REGISTRY:
                return _REGISTRY[name]
            target = _ALIAS_MAP.get(name)
            if target is not None:
                return _REGISTRY.get(target)
    return None


def register_all_commands(subparsers: Any) -> set[str]:
    """Register all discovered command cells into an argparse subparsers object."""
    registry = get_command_registry()
    ordered = sorted(registry.values(), key=lambda s: (s.priority, s.name))
    registered: set[str] = set()
    for spec in ordered:
        if spec.register_parser is not None:
            spec.register_parser(subparsers)
        registered.add(spec.name)
        registered.update(spec.aliases)
    return registered


def dispatch_passthrough(name: str, argv: list[str]) -> int | None:
    """Dispatch a passthrough command cell with raw ``argv`` if registered.

    Returns the integer exit code when handled, or ``None`` if no matching
    passthrough cell is registered.
    """
    spec = get_command_spec(name)
    if spec is not None and spec.passthrough and spec.dispatch is not None:
        return int(spec.dispatch(argv))
    return None


def get_discovery_errors() -> list[dict[str, str]]:
    """Return a copy of recorded command-cell discovery errors."""
    with _REGISTRY_LOCK:
        return [dict(entry) for entry in _DISCOVERY_ERRORS]


def get_primary_cli_domains() -> list[dict[str, Any]]:
    """Return structured metadata for the primary top-level CLI domain verbs."""
    from fractalpus.commands.domain_router import get_primary_cli_domains as _get_primary

    return _get_primary()


def get_all_cli_commands() -> list[dict[str, Any]]:
    """Return full CLI command catalog merged with live discovered cells."""
    from fractalpus.commands.domain_router import get_all_cli_commands as _get_all

    return _get_all()


def get_lab_cli_commands() -> list[dict[str, Any]]:
    """Return structured metadata for all lab-tier CLI commands."""
    from fractalpus.commands.domain_router import get_lab_cli_commands as _get_lab

    return _get_lab()


__all__ = [
    "CommandSpec",
    "discover_commands",
    "dispatch_passthrough",
    "get_all_cli_commands",
    "get_command_registry",
    "get_command_spec",
    "get_discovery_errors",
    "get_lab_cli_commands",
    "get_primary_cli_domains",
    "register_all_commands",
    "register_command",
]
