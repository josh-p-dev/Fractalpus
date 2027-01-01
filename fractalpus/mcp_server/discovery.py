"""Dynamic cellular discovery for Fractalpus MCP tool modules and Gen-3 organs.

Zero hardcoded module or organ registries. Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
from collections.abc import Iterable
from pathlib import Path
from typing import Any, ClassVar

from fractalpus.mcp_server.hot_reload_watcher import (
    DEFAULT_DEBOUNCE_S,
    DEFAULT_POLL_INTERVAL_S,
    HotReloadEvent,
    HotReloadWatcher,
    NotificationListener,
)

logger = logging.getLogger(__name__)

_LAST_DISCOVERY_ERRORS: list[dict[str, str]] = []
_HOT_RELOAD_WATCHER: HotReloadWatcher | None = None
_HOT_RELOAD_LISTENERS: list[NotificationListener] = []
_ACTIVE_CATALOG: dict[str, Any] = {
    "tool_modules": [],
    "organs": [],
    "refresh_count": 0,
}


def last_discovery_errors() -> list[dict[str, str]]:
    """Return a copy of errors recorded during the latest default discovery."""
    return [dict(err) for err in _LAST_DISCOVERY_ERRORS]


def _load_module_from_path(path: Path, *, is_default_dir: bool, package_name: str, prefix: str) -> Any:
    """Import a module from the default package or from an arbitrary directory."""
    stem = path.stem
    if is_default_dir:
        return importlib.import_module(f"{package_name}.{stem}")

    unique_name = f"_{prefix}_{abs(hash(str(path.resolve())))}_{stem}"
    spec = importlib.util.spec_from_file_location(unique_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _invoke_tool_module_registration(mod: Any) -> bool:
    """Invoke registration on an opted-in MCP tool module.

    Precedence:
      1. Callable ``MCP_REGISTER_FN`` attribute.
      2. A single ``register_*_tools`` callable exported by the module.
      3. ``MCP_TOOL_SPECS`` iterable or single ``MCP_TOOL_SPEC`` object.
    """
    reg_fn = getattr(mod, "MCP_REGISTER_FN", None)
    if callable(reg_fn):
        res = reg_fn()
        return True if res is None else bool(res)

    candidates: list[Any] = []
    for attr in dir(mod):
        if not (attr.startswith("register_") and attr.endswith("_tools")):
            continue
        try:
            val = getattr(mod, attr)
        except Exception as exc:  # noqa: BLE001 - guard broken descriptors
            logger.debug("Ignoring broken attribute %s during MCP tool registration: %s", attr, exc)
            continue
        if callable(val):
            candidates.append(val)
    if len(candidates) == 1:
        res = candidates[0]()
        return True if res is None else bool(res)

    specs_obj = getattr(mod, "MCP_TOOL_SPECS", None)
    single_spec = getattr(mod, "MCP_TOOL_SPEC", None)
    specs_to_register: list[Any] = []
    if isinstance(specs_obj, (list, tuple)):
        specs_to_register.extend(specs_obj)
    elif single_spec is not None:
        specs_to_register.append(single_spec)

    if specs_to_register:
        from fractalpus.mcp_server.tools import _TOOL_REGISTRY

        registered_any = False
        for spec in specs_to_register:
            spec_name = getattr(spec, "name", None)
            if isinstance(spec_name, str) and spec_name:
                _TOOL_REGISTRY[spec_name] = spec
                registered_any = True
        return registered_any

    return False


def _register_builtin_tool_modules(
    registered: list[str],
    errors: list[dict[str, str]],
) -> set[str]:
    """Lazily import and register built-in auto-registered MCP tool modules fail-open."""
    seen: set[str] = set()

    def _run_registrar(stem: str, loader: Any) -> None:
        seen.add(stem)
        try:
            tool_names = loader()
        except Exception as exc:  # noqa: BLE001 - fail-open for optional modules
            logger.warning("Failed to register built-in MCP tool module %s: %s", stem, exc)
            errors.append({"module": stem, "error": str(exc)})
            return
        if tool_names:
            registered.append(stem)

    def _reg_comms() -> list[str]:
        from fractalpus.mcp_server.comms_tools import register_comms_tools

        return register_comms_tools()

    def _reg_federation() -> list[str]:
        from fractalpus.mcp_server.federation_tools import register_federation_tools

        return register_federation_tools()

    def _reg_ghost_hands() -> list[str]:
        from fractalpus.mcp_server.ghost_hands_tools import register_ghost_hands_tools

        return register_ghost_hands_tools()

    def _reg_octopus_unified() -> list[str]:
        from fractalpus.mcp_server.octopus_unified_tools import (
            register_octopus_unified_tools,
        )

        return register_octopus_unified_tools()

    for stem, loader in (
        ("comms_tools", _reg_comms),
        ("federation_tools", _reg_federation),
        ("ghost_hands_tools", _reg_ghost_hands),
        ("octopus_unified_tools", _reg_octopus_unified),
    ):
        _run_registrar(stem, loader)

    return seen


def discover_tool_modules(
    package_dir: Path | None = None,
    *,
    record_errors: list[dict[str, str]] | None = None,
) -> list[str]:
    """Scan ``package_dir`` for opted-in MCP tool modules and register them fail-open.

    Only modules declaring ``MCP_AUTO_REGISTER = True`` are invoked. Broken
    optional modules are skipped and recorded in ``last_discovery_errors()``.
    """
    errors: list[dict[str, str]] = []
    default_dir = Path(__file__).resolve().parent
    if package_dir is not None:
        try:
            target_dir = Path(package_dir).resolve()
        except (TypeError, ValueError, OSError) as exc:
            msg = f"Invalid tool package directory {package_dir!r}: {exc}"
            logger.warning(msg)
            errors.append({"module": str(package_dir), "error": msg})
            if isinstance(record_errors, list):
                record_errors.extend(errors)
            return []
    else:
        target_dir = default_dir
    is_default_dir = target_dir == default_dir

    registered: list[str] = []
    seen_stems: set[str] = set()

    if is_default_dir:
        seen_stems = _register_builtin_tool_modules(registered, errors)

    py_files: list[Path] = []
    try:
        if not target_dir.is_dir():
            msg = f"Tool package directory does not exist: {target_dir}"
            logger.warning(msg)
            errors.append({"module": str(target_dir), "error": msg})
        else:
            py_files = sorted(target_dir.glob("*.py"))
    except OSError as exc:
        msg = f"Failed to scan tool package directory {target_dir}: {exc}"
        logger.warning(msg)
        errors.append({"module": str(target_dir), "error": msg})

    for py_file in py_files:
        stem = py_file.stem
        if stem.startswith("_") or stem in seen_stems:
            continue
        try:
            mod = _load_module_from_path(
                py_file,
                is_default_dir=is_default_dir,
                package_name="fractalpus.mcp_server",
                prefix="fractalpus_mcp_tool",
            )
        except Exception as exc:  # noqa: BLE001 - fail-open for optional modules
            logger.warning("Failed to import MCP tool module %s: %s", stem, exc)
            errors.append({"module": stem, "error": str(exc)})
            continue

        if getattr(mod, "MCP_AUTO_REGISTER", False) is not True:
            continue

        try:
            if _invoke_tool_module_registration(mod):
                registered.append(stem)
        except Exception as exc:  # noqa: BLE001 - fail-open registration
            logger.warning("Failed to register MCP tool module %s: %s", stem, exc)
            errors.append({"module": stem, "error": str(exc)})

    if is_default_dir:
        _LAST_DISCOVERY_ERRORS.clear()
        _LAST_DISCOVERY_ERRORS.extend(errors)

    if isinstance(record_errors, list):
        record_errors.extend(errors)

    return registered


class Gen3OrganCell:
    """Optional convenience base class for Gen-3 MCP organ cells."""

    organ_name: str = ""
    description: str = ""
    priority: int = 100
    tags: tuple[str, ...] = ()

    _meta: ClassVar[dict[str, Any]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        try:
            priority = int(getattr(cls, "priority", 100))
        except (TypeError, ValueError):
            priority = 100
        cls._meta = {
            "name": getattr(cls, "organ_name", "") or cls.__name__.lower(),
            "description": getattr(cls, "description", ""),
            "priority": priority,
            "tags": tuple(getattr(cls, "tags", ())),
        }

    def handle(self, args: dict[str, Any], repo_root: Path) -> dict[str, Any]:
        """Default fail-closed handler returning structured metadata when unimplemented."""
        return {
            "ok": False,
            "organ": self._meta.get("name", type(self).__name__.lower()),
            "available": False,
            "status": "unimplemented",
            "repo_root": str(repo_root),
            "error": f"{type(self).__name__}.handle must be overridden by organ subclass.",
        }


def discover_gen3_organs(
    organs_dir: Path | None = None,
    *,
    cells_dir: Path | None = None,
    record_errors: list[dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Discover and return valid Gen-3 organ cells sorted by ``(priority, name)``.

    Scans ``organs_dir`` (or ``cells_dir`` override, defaulting to
    ``fractalpus/mcp_server/gen3_organs/``) for ``*.py`` files whose names do
    not start with ``_``. Modules exporting a dict ``ORGAN_META`` and callable
    ``handle(args, repo_root)`` are returned; broken optional modules are
    skipped fail-open and recorded via ``last_discovery_errors()``.
    """
    errors: list[dict[str, str]] = []
    default_dir = Path(__file__).resolve().parent / "gen3_organs"
    raw_dir = organs_dir if organs_dir is not None else cells_dir
    if raw_dir is not None:
        try:
            target_dir = Path(raw_dir).resolve()
        except (TypeError, ValueError, OSError) as exc:
            msg = f"Invalid Gen-3 organs directory {raw_dir!r}: {exc}"
            logger.warning(msg)
            errors.append({"module": str(raw_dir), "error": msg})
            if isinstance(record_errors, list):
                record_errors.extend(errors)
            return []
    else:
        target_dir = default_dir
    is_default_dir = target_dir == default_dir

    organs: list[dict[str, Any]] = []
    seen_stems: set[str] = set()

    if is_default_dir:
        try:
            from fractalpus.mcp_server.gen3_organs import load_builtin_gen3_organs

            builtin_organs = load_builtin_gen3_organs()
        except Exception as exc:  # noqa: BLE001 - fail-open for built-in organs
            logger.warning("Failed to load built-in Gen-3 organs: %s", exc)
            errors.append({"module": "gen3_organs", "error": str(exc)})
            builtin_organs = []
        for entry in builtin_organs:
            organs.append(entry)
            mod_obj = entry.get("module")
            mod_name = getattr(mod_obj, "__name__", "")
            if mod_name:
                seen_stems.add(mod_name.rsplit(".", 1)[-1])

    py_files: list[Path] = []
    try:
        if not target_dir.is_dir():
            msg = f"Gen-3 organs directory does not exist: {target_dir}"
            logger.warning(msg)
            errors.append({"module": str(target_dir), "error": msg})
        else:
            py_files = sorted(target_dir.glob("*.py"))
    except OSError as exc:
        msg = f"Failed to scan Gen-3 organs directory {target_dir}: {exc}"
        logger.warning(msg)
        errors.append({"module": str(target_dir), "error": msg})

    for py_file in py_files:
        stem = py_file.stem
        if stem.startswith("_") or stem in seen_stems:
            continue
        try:
            mod = _load_module_from_path(
                py_file,
                is_default_dir=is_default_dir,
                package_name="fractalpus.mcp_server.gen3_organs",
                prefix="fractalpus_gen3_organ",
            )
        except Exception as exc:  # noqa: BLE001 - fail-open for optional organs
            logger.warning("Failed to load Gen-3 organ %s: %s", stem, exc)
            errors.append({"module": stem, "error": str(exc)})
            continue

        meta = getattr(mod, "ORGAN_META", None)
        handle_fn = getattr(mod, "handle", None)
        if not isinstance(meta, dict) or not callable(handle_fn):
            continue

        name = str(meta.get("name", stem)).strip() or stem
        description = str(meta.get("description", ""))
        try:
            priority = int(meta.get("priority", 100))
        except (TypeError, ValueError):
            priority = 100
        raw_tags = meta.get("tags", ())
        tags = tuple(str(t) for t in raw_tags) if isinstance(raw_tags, (list, tuple, set)) else ()

        organs.append(
            {
                "name": name,
                "description": description,
                "priority": priority,
                "tags": tags,
                "module": mod,
                "handle": handle_fn,
                "meta": dict(meta),
            }
        )

    if is_default_dir:
        _LAST_DISCOVERY_ERRORS.clear()
        _LAST_DISCOVERY_ERRORS.extend(errors)

    if isinstance(record_errors, list):
        record_errors.extend(errors)

    organs.sort(key=lambda o: (o["priority"], o["name"]))
    return organs


def get_active_catalog() -> dict[str, Any]:
    """Return a shallow snapshot of the active hot-reloaded discovery catalog."""
    return {
        "tool_modules": list(_ACTIVE_CATALOG.get("tool_modules", ())),
        "organs": list(_ACTIVE_CATALOG.get("organs", ())),
        "refresh_count": int(_ACTIVE_CATALOG.get("refresh_count", 0)),
    }


def refresh_discovery_catalog(
    package_dir: Path | None = None,
    *,
    organs_dir: Path | None = None,
    event: HotReloadEvent | None = None,
) -> dict[str, Any]:
    """Re-run discovery in place to refresh the active tool and organ catalog."""
    tool_modules = discover_tool_modules(package_dir=package_dir)
    organs = discover_gen3_organs(organs_dir=organs_dir)
    _ACTIVE_CATALOG["tool_modules"] = list(tool_modules)
    _ACTIVE_CATALOG["organs"] = list(organs)
    _ACTIVE_CATALOG["refresh_count"] = int(_ACTIVE_CATALOG.get("refresh_count", 0)) + 1
    return {
        "tool_modules": tool_modules,
        "organs": organs,
        "refresh_count": _ACTIVE_CATALOG["refresh_count"],
        "event": event,
    }


def register_hot_reload_listener(listener: NotificationListener) -> None:
    """Register a JSON-RPC notification callback (stdio or Streamable HTTP)."""
    if listener not in _HOT_RELOAD_LISTENERS:
        _HOT_RELOAD_LISTENERS.append(listener)
    if _HOT_RELOAD_WATCHER is not None:
        _HOT_RELOAD_WATCHER.register_listener(listener)


def unregister_hot_reload_listener(listener: NotificationListener) -> None:
    """Unregister a previously registered hot-reload notification callback."""
    try:
        _HOT_RELOAD_LISTENERS.remove(listener)
    except ValueError:
        pass
    if _HOT_RELOAD_WATCHER is not None:
        _HOT_RELOAD_WATCHER.unregister_listener(listener)


def get_hot_reload_watcher() -> HotReloadWatcher | None:
    """Return the active module-level ``HotReloadWatcher``, if started."""
    return _HOT_RELOAD_WATCHER


def start_hot_reload_watcher(
    *,
    epoch_path: Path | None = None,
    manifest_dirs: Iterable[Path] = (),
    package_dir: Path | None = None,
    organs_dir: Path | None = None,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    debounce_s: float = DEFAULT_DEBOUNCE_S,
) -> HotReloadWatcher:
    """Start (or restart) the hot-reload watcher wired into the discovery catalog."""
    global _HOT_RELOAD_WATCHER
    stop_hot_reload_watcher()
    watcher = HotReloadWatcher(
        epoch_path=epoch_path,
        manifest_dirs=manifest_dirs,
        poll_interval_s=poll_interval_s,
        debounce_s=debounce_s,
    )
    watcher.register_change_callback(
        lambda evt: refresh_discovery_catalog(
            package_dir=package_dir,
            organs_dir=organs_dir,
            event=evt,
        )
    )
    for listener in _HOT_RELOAD_LISTENERS:
        watcher.register_listener(listener)
    _HOT_RELOAD_WATCHER = watcher
    watcher.start()
    return watcher


def stop_hot_reload_watcher(timeout: float = 2.0) -> None:
    """Stop the active module-level ``HotReloadWatcher`` and release its thread."""
    global _HOT_RELOAD_WATCHER
    watcher = _HOT_RELOAD_WATCHER
    _HOT_RELOAD_WATCHER = None
    if watcher is not None:
        watcher.stop(timeout=timeout)


__all__ = [
    "Gen3OrganCell",
    "discover_gen3_organs",
    "discover_tool_modules",
    "get_active_catalog",
    "get_hot_reload_watcher",
    "last_discovery_errors",
    "refresh_discovery_catalog",
    "register_hot_reload_listener",
    "start_hot_reload_watcher",
    "stop_hot_reload_watcher",
    "unregister_hot_reload_listener",
]
