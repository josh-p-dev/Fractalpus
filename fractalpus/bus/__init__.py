"""Cellular bus subcommand registry and discovery kernel."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
import hashlib
import importlib
import importlib.util
import inspect
import os
import pathlib
import sys
from typing import Any


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.registry"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _normalize_names(value: str | Iterable[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(str(item) for item in value)


@dataclass
class BusCommandSpec:
    """Declarative metadata for a bus subcommand cell."""

    names: tuple[str, ...]
    register: Callable[..., Any]
    help: str = ""
    aliases: tuple[str, ...] = ()
    source_module: str = ""
    source_path: str = ""

    def __init__(
        self,
        names: str | Iterable[str] | None = None,
        register: Callable[..., Any] | None = None,
        help: str = "",
        aliases: str | Iterable[str] = (),
        source_module: str = "",
        source_path: str = "",
        *,
        name: str | None = None,
    ) -> None:
        if names is None and name is not None:
            normalized_names = _normalize_names(name)
        elif names is not None:
            normalized_names = _normalize_names(names)
        else:
            normalized_names = ()
        if register is None:
            raise ValueError("BusCommandSpec requires a 'register' callable")
        self.names = normalized_names
        self.register = register
        self.help = help
        self.aliases = _normalize_names(aliases)
        self.source_module = source_module
        self.source_path = source_path

    @property
    def name(self) -> str:
        """Primary command name."""
        return self.names[0] if self.names else ""


_REGISTRY: dict[str, BusCommandSpec] = {}
_DISCOVERED_DEFAULT: bool = False
_CAPTURE_STACK: list[list[BusCommandSpec]] = []
_ORG_BUS_MODULE: Any = None


def set_org_bus_module(mod: Any) -> Any:
    """Register the active ``org_bus`` module for bus subcommand cells."""
    global _ORG_BUS_MODULE
    prev = _ORG_BUS_MODULE
    _ORG_BUS_MODULE = mod
    return prev


def _load_org_bus_by_path() -> Any:
    """Load ``scripts/org_bus.py`` by file path when ``scripts`` is unimportable."""
    global _ORG_BUS_MODULE
    pkg_root = pathlib.Path(__file__).resolve().parent.parent
    candidates = (
        pkg_root.parent / "scripts" / "org_bus.py",
        pkg_root / "_plugin_root" / "scripts" / "org_bus.py",
        pkg_root / "scripts" / "org_bus.py",
    )
    for candidate in candidates:
        if not candidate.is_file():
            continue
        module_name = "_fractalpus_org_bus_loaded"
        existing = sys.modules.get(module_name)
        if existing is not None:
            _ORG_BUS_MODULE = existing
            return existing
        spec = importlib.util.spec_from_file_location(module_name, str(candidate))
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise
        _ORG_BUS_MODULE = module
        return module
    raise ModuleNotFoundError("Could not locate org_bus.py via package or path fallback")


def resolve_org_bus(org_bus_mod: Any = None) -> Any:
    """Resolve the active org_bus module without triggering duplicate imports."""
    if org_bus_mod is not None:
        return org_bus_mod

    for key in ("scripts.org_bus", "org_bus"):
        mod = sys.modules.get(key)
        if mod is not None and (_ORG_BUS_MODULE is None or mod is not _ORG_BUS_MODULE):
            return mod

    if _ORG_BUS_MODULE is not None:
        return _ORG_BUS_MODULE

    for key in ("scripts.org_bus", "org_bus"):
        mod = sys.modules.get(key)
        if mod is not None:
            return mod

    main_mod = sys.modules.get("__main__")
    if main_mod is not None:
        main_file = str(getattr(main_mod, "__file__", "")).replace("\\", "/")
        if (
            hasattr(main_mod, "cmd_launch")
            and hasattr(main_mod, "cmd_watch")
            and main_file.endswith("/org_bus.py")
        ):
            return main_mod

    return _load_org_bus_by_path()


def register_bus_command(
    names: str | Iterable[str] | None = None,
    *,
    help: str = "",
    aliases: str | Iterable[str] = (),
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Decorator declaring a bus subcommand registration function."""
    normalized_names = _normalize_names(names)
    normalized_aliases = _normalize_names(aliases)

    def decorator(func: Callable[..., Any]) -> Callable[..., Any]:
        spec = BusCommandSpec(
            names=normalized_names,
            register=func,
            help=help,
            aliases=normalized_aliases,
            source_module=getattr(func, "__module__", "") or "",
        )
        setattr(func, "_bus_command_spec", spec)
        if _CAPTURE_STACK:
            _CAPTURE_STACK[-1].append(spec)
        elif spec.source_module.startswith("fractalpus.bus."):
            for cmd_name in spec.names:
                _REGISTRY[cmd_name] = spec
        return func

    return decorator


def _collect_module_specs(
    mod: Any,
    captured: list[BusCommandSpec],
    module_name: str,
    file_path: pathlib.Path,
) -> list[BusCommandSpec]:
    specs: list[BusCommandSpec] = []
    seen: set[tuple[tuple[str, ...], Any]] = set()

    def _add(item: Any) -> None:
        if not isinstance(item, BusCommandSpec):
            return
        key = (item.names, item.register)
        if key in seen:
            return
        seen.add(key)
        enriched = replace(
            item,
            source_module=item.source_module or module_name,
            source_path=item.source_path or str(file_path),
        )
        specs.append(enriched)

    single = getattr(mod, "BUS_COMMAND_SPEC", None)
    if isinstance(single, BusCommandSpec):
        _add(single)
    elif isinstance(single, Iterable) and not isinstance(single, (str, bytes)):
        for entry in single:
            _add(entry)

    many = getattr(mod, "BUS_COMMAND_SPECS", None)
    if isinstance(many, Iterable) and not isinstance(many, (str, bytes)):
        for entry in many:
            _add(entry)

    for entry in captured:
        _add(entry)

    for attr_val in vars(mod).values():
        attached = getattr(attr_val, "_bus_command_spec", None)
        if isinstance(attached, BusCommandSpec):
            _add(attached)

    return specs


def _load_custom_module(file_path: pathlib.Path, target_dir: pathlib.Path) -> tuple[str, Any]:
    dir_hash = hashlib.sha1(str(target_dir).encode("utf-8")).hexdigest()[:10]
    module_name = f"_fractalpus_bus_cell_{dir_hash}_{file_path.stem}"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return module_name, existing
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    if module_name not in sys.modules:
        sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module_name, module


def discover_bus_commands(
    package_dir: str | pathlib.Path | None = None,
) -> list[BusCommandSpec]:
    """Discover bus subcommand specs from *.py cells in package_dir."""
    global _DISCOVERED_DEFAULT
    is_default = package_dir is None
    target_dir = (
        pathlib.Path(package_dir).resolve()
        if package_dir is not None
        else pathlib.Path(__file__).resolve().parent
    )
    if not target_dir.exists():
        if is_default:
            _REGISTRY.clear()
            _DISCOVERED_DEFAULT = True
        _emit_bus_decision_effect(
            action="discover_bus_commands",
            consumer_id="fractalpus.bus.subcommand_discovery_consumer",
            activation_mechanism="fractalpus.bus:discover_bus_commands",
            before="dir_missing",
            after="discovered:0",
            receipt_id=f"discover:{target_dir.name}",
            effective=False,
        )
        return []

    importlib.invalidate_caches()
    discovered: list[BusCommandSpec] = []
    owners: dict[str, str] = {}

    for py_file in sorted(target_dir.glob("*.py"), key=lambda p: p.name):
        stem = py_file.stem
        if stem.startswith("_"):
            continue

        captured: list[BusCommandSpec] = []
        _CAPTURE_STACK.append(captured)
        try:
            if is_default:
                module_name = f"fractalpus.bus.{stem}"
                mod = importlib.import_module(module_name)
            else:
                module_name, mod = _load_custom_module(py_file, target_dir)
        finally:
            _CAPTURE_STACK.pop()

        mod_specs = _collect_module_specs(mod, captured, module_name, py_file)
        for spec in mod_specs:
            for cmd_name in spec.names:
                prev_owner = owners.get(cmd_name)
                if prev_owner is not None and prev_owner != module_name:
                    raise ValueError(
                        f"Duplicate bus command {cmd_name!r} claimed by both "
                        f"{prev_owner!r} and {module_name!r}"
                    )
                owners[cmd_name] = module_name
            discovered.append(spec)

    if is_default:
        _REGISTRY.clear()
        for spec in discovered:
            for cmd_name in spec.names:
                _REGISTRY[cmd_name] = spec
        _DISCOVERED_DEFAULT = True

    _emit_bus_decision_effect(
        action="discover_bus_commands",
        consumer_id="fractalpus.bus.subcommand_discovery_consumer",
        activation_mechanism="fractalpus.bus:discover_bus_commands",
        before=f"scanning:{target_dir.name}",
        after=f"discovered:{len(discovered)}",
        receipt_id=f"discover:{target_dir.name}:{len(discovered)}",
        effective=bool(discovered),
        detail={"is_default": is_default, "spec_count": len(discovered)},
    )
    return discovered


def _invoke_register(
    register_fn: Callable[..., Any],
    subparsers: Any,
    org_bus_mod: Any,
) -> Any:
    try:
        sig = inspect.signature(register_fn)
    except (TypeError, ValueError):
        return register_fn(subparsers, org_bus_mod=org_bus_mod)

    params = sig.parameters.values()
    accepts_kwargs = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params
    )
    accepts_org_bus = "org_bus_mod" in sig.parameters
    if accepts_org_bus or accepts_kwargs:
        return register_fn(subparsers, org_bus_mod=org_bus_mod)
    return register_fn(subparsers)


def register_all_bus_commands(
    subparsers: Any,
    package_dir: str | pathlib.Path | None = None,
    org_bus_mod: Any = None,
) -> list[str]:
    """Discover and idempotently register all bus subcommands."""
    specs = discover_bus_commands(package_dir=package_dir)
    existing = set(getattr(subparsers, "choices", {}) or {})
    initial_existing = len(existing)
    registered: list[str] = []

    for spec in specs:
        if any(cmd_name in existing for cmd_name in spec.names):
            continue
        _invoke_register(spec.register, subparsers, org_bus_mod=org_bus_mod)
        for cmd_name in spec.names:
            existing.add(cmd_name)
            registered.append(cmd_name)

    _emit_bus_decision_effect(
        action="register_all_bus_commands",
        consumer_id="fractalpus.bus.subparser_registry_consumer",
        activation_mechanism="fractalpus.bus:register_all_bus_commands",
        before=f"existing:{initial_existing}",
        after=f"registered:{len(registered)}",
        receipt_id=f"register:{len(registered)}",
        effective=bool(registered),
        detail={"commands": list(registered), "spec_count": len(specs)},
    )
    return registered


def get_bus_command_registry() -> dict[str, BusCommandSpec]:
    """Return a shallow copy of the default bus command registry."""
    if not _DISCOVERED_DEFAULT:
        discover_bus_commands()
    return dict(_REGISTRY)


from fractalpus.bus.hardware_resource_leases import (
    HardwareResourceLeaseManager,
    LeaseReceipt,
    acquire_lease,
    inspect_lease,
    is_pid_alive,
    reap_stale_leases,
    release_lease,
    renew_lease,
)

__all__ = [
    "BusCommandSpec",
    "HardwareResourceLeaseManager",
    "LeaseReceipt",
    "acquire_lease",
    "discover_bus_commands",
    "get_bus_command_registry",
    "inspect_lease",
    "is_pid_alive",
    "reap_stale_leases",
    "register_all_bus_commands",
    "register_bus_command",
    "release_lease",
    "renew_lease",
    "resolve_org_bus",
    "set_org_bus_module",
]
