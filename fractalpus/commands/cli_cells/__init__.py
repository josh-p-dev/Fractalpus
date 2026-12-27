"""Dynamic discovery and dispatch for cellular CLI modules under ``cli_cells``."""

from __future__ import annotations

import importlib
import inspect
import os
import pkgutil
import sys
import threading
import types
import warnings
from pathlib import Path
from typing import Any

_DEFAULT_PRIORITY = 100
_UNSET = object()

_REGISTRY_LOCK = threading.Lock()
_RELOAD_LOCK = threading.RLock()
_CELL_MODULES: list[types.ModuleType] | None = None
_HELPER_MODULES: list[types.ModuleType] | None = None
_DISCOVERY_ERRORS: list[dict[str, str]] = []


def clear_cli_cell_cache() -> None:
    """Clear cached cell and helper discovery state."""
    global _CELL_MODULES, _HELPER_MODULES
    with _REGISTRY_LOCK:
        _CELL_MODULES = None
        _HELPER_MODULES = None
        _DISCOVERY_ERRORS.clear()


def _record_discovery_error(
    module_name: str,
    exc: BaseException,
    *,
    strict: bool,
    sink: list[dict[str, str]] | None = None,
) -> None:
    entry = {
        "module": module_name,
        "type": type(exc).__name__,
        "error": str(exc),
    }
    if sink is not None:
        sink.append(entry)
    else:
        with _REGISTRY_LOCK:
            _DISCOVERY_ERRORS.append(entry)
    warnings.warn(
        f"Failed to load CLI cell '{module_name}': {type(exc).__name__}: {exc}",
        RuntimeWarning,
        stacklevel=3,
    )
    if strict:
        if sink is not None:
            with _REGISTRY_LOCK:
                _DISCOVERY_ERRORS.append(entry)
        raise exc


def _cell_priority(mod: types.ModuleType) -> int:
    raw = getattr(mod, "PRIORITY", _DEFAULT_PRIORITY)
    try:
        return int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_PRIORITY


def _iter_submodule_names(*, include_private: bool) -> list[str]:
    pkg_dir = str(Path(__file__).resolve().parent)
    names: list[str] = []
    for info in pkgutil.iter_modules([pkg_dir]):
        if info.ispkg:
            continue
        name = info.name
        if name == "__init__":
            continue
        if include_private:
            if not name.startswith("_"):
                continue
        else:
            if name.startswith("_"):
                continue
        names.append(name)
    names.sort()
    return names


def _load_submodule(stem: str, *, reload: bool) -> types.ModuleType:
    full_name = f"{__name__}.{stem}"
    if reload:
        with _RELOAD_LOCK:
            mod = importlib.import_module(full_name)
            return importlib.reload(mod)
    return importlib.import_module(full_name)


def discover_cli_cells(reload: bool = False, strict: bool = False) -> list[types.ModuleType]:
    """Discover non-underscore CLI cell modules in deterministic priority order."""
    global _CELL_MODULES
    if not reload:
        with _REGISTRY_LOCK:
            if _CELL_MODULES is not None:
                return list(_CELL_MODULES)

    loaded: list[types.ModuleType] = []
    local_errors: list[dict[str, str]] = []
    for stem in _iter_submodule_names(include_private=False):
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=reload)
            loaded.append(mod)
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=strict, sink=local_errors)

    loaded.sort(key=lambda m: (_cell_priority(m), m.__name__))
    with _REGISTRY_LOCK:
        _CELL_MODULES = loaded
        if reload:
            _DISCOVERY_ERRORS[:] = local_errors
        elif local_errors:
            _DISCOVERY_ERRORS.extend(local_errors)
    return list(loaded)


def _discover_helper_modules(reload: bool = False) -> list[types.ModuleType]:
    """Discover private ``_*.py`` helper modules for backward-compatible attribute resolution."""
    global _HELPER_MODULES
    if not reload:
        with _REGISTRY_LOCK:
            if _HELPER_MODULES is not None:
                return list(_HELPER_MODULES)

    loaded: list[types.ModuleType] = []
    local_errors: list[dict[str, str]] = []
    for stem in _iter_submodule_names(include_private=True):
        full_name = f"{__name__}.{stem}"
        try:
            mod = _load_submodule(stem, reload=reload)
            loaded.append(mod)
        except Exception as exc:
            _record_discovery_error(full_name, exc, strict=False, sink=local_errors)

    with _REGISTRY_LOCK:
        _HELPER_MODULES = loaded
        if local_errors:
            _DISCOVERY_ERRORS.extend(local_errors)
    return list(loaded)


def _accepts_skip_cmds(fn: Any) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    params = list(sig.parameters.values())
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2:
        return True
    if any(p.name == "skip_cmds" and p.kind == inspect.Parameter.KEYWORD_ONLY for p in params):
        return True
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    return False


def _emit_cli_cell_receipt(
    organ_id: str,
    *,
    activation_mechanism: str,
    summary: str,
    detail_extra: dict[str, Any] | None = None,
    effective: bool = True,
    provenance: str = "live_execution",
    ops_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Fail-open capability ledger receipt emitter for CLI cell registration and dispatch."""
    try:
        if (
            ops_dir is None
            and not os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
            and not (Path.cwd() / ".ops").is_dir()
        ):
            return None
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        decision_contract: dict[str, Any] = {
            "producer_id": organ_id,
            "consumer_id": "fractalpus.cli",
            "activation_mechanism": activation_mechanism,
            "default_on": True,
        }
        if effective:
            decision_effect: dict[str, Any] | None = {
                "claimed_state": "EFFECTIVE",
                "behavioral_delta": {
                    "changed": True,
                    "certified_by": "fractalpus.cli",
                    "summary": summary,
                    **(detail_extra or {}),
                },
            }
            detail: dict[str, Any] | None = None
        else:
            decision_effect = None
            detail = {**(detail_extra or {}), "summary": summary}

        receipt = record_organ_activation(
            organ_id,
            phase="cli",
            invoked=True,
            effective=effective,
            detail=detail,
            ops_dir=ops_dir,
            provenance=provenance,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
        return receipt
    except Exception:
        return None


def register_all_cli_cells(subparsers: Any, *, skip_cmds: set[str] | frozenset[str] | None = None) -> list[str]:
    """Invoke ``register_parser`` on all discovered CLI cell modules."""
    registered: list[str] = []
    effective_count = 0
    builtin_count = 0
    dropin_count = 0
    skip_set = set(skip_cmds) if skip_cmds is not None else set()
    for mod in discover_cli_cells():
        fn = getattr(mod, "register_parser", None)
        if not callable(fn):
            continue
        choices_obj = getattr(subparsers, "choices", None)
        before_choices = set(choices_obj.keys()) if isinstance(choices_obj, dict) else None
        if _accepts_skip_cmds(fn):
            fn(subparsers, skip_set)
        else:
            fn(subparsers)
        after_choices = set(choices_obj.keys()) if isinstance(choices_obj, dict) else None
        registered.append(mod.__name__)
        if before_choices is not None and after_choices is not None:
            added_cmds: list[str] | None = sorted(after_choices - before_choices)
            if not added_cmds:
                continue
        else:
            added_cmds = None
        effective_count += 1
        stem = mod.__name__.rsplit(".", 1)[-1]
        is_builtin = stem in _SHIPPED_CLI_CELL_NAMES or stem in _BUILTIN_CLI_CELL_MODULES
        if is_builtin:
            builtin_count += 1
        else:
            dropin_count += 1
        detail_extra: dict[str, Any] = {
            "builtin": is_builtin,
            "registered_index": len(registered) - 1,
            "skipped_count": len(skip_set),
        }
        if added_cmds is not None:
            detail_extra["added_cmds"] = added_cmds
        _emit_cli_cell_receipt(
            mod.__name__,
            activation_mechanism="cli_cells.register_all_cli_cells",
            summary=f"Registered CLI parser for {stem}",
            detail_extra=detail_extra,
            effective=True,
        )
    if effective_count:
        _emit_cli_cell_receipt(
            "fractalpus.commands.cli_cells",
            activation_mechanism="cli_cells.register_all_cli_cells",
            summary=f"Registered {effective_count} CLI cell parsers",
            detail_extra={
                "registered_count": effective_count,
                "builtin_count": builtin_count,
                "dropin_count": dropin_count,
                "skipped_count": len(skip_set),
            },
            effective=True,
        )
    return registered


def dispatch_cli_cells_passthrough(raw_argv: list[str]) -> int | None:
    """Dispatch ``raw_argv`` through cell ``passthrough_dispatch`` hooks in PRIORITY order."""
    for mod in discover_cli_cells():
        fn = getattr(mod, "passthrough_dispatch", None)
        if not callable(fn):
            continue
        result = fn(raw_argv)
        if result is not None:
            exit_code = int(result)
            stem = mod.__name__.rsplit(".", 1)[-1]
            is_builtin = stem in _SHIPPED_CLI_CELL_NAMES or stem in _BUILTIN_CLI_CELL_MODULES
            cmd = raw_argv[0] if raw_argv else ""
            is_dry_run = "--dry-run" in raw_argv
            is_help = "--help" in raw_argv or "-h" in raw_argv
            provenance = "dry_run" if is_dry_run else "live_execution"
            effective = exit_code == 0 and not is_dry_run and not is_help
            _emit_cli_cell_receipt(
                mod.__name__,
                activation_mechanism="cli_cells.dispatch_cli_cells_passthrough",
                summary=f"Dispatched passthrough command '{cmd}'",
                detail_extra={
                    "builtin": is_builtin,
                    "command": cmd,
                    "exit_code": exit_code,
                    "dry_run": is_dry_run,
                    "help": is_help,
                },
                effective=effective,
                provenance=provenance,
            )
            return exit_code
    return None


def resolve_cli_cell_attr(name: str) -> Any:
    """Resolve an exported attribute from discovered cells, then ``_*.py`` helper modules.

    Raises ``AttributeError`` if no module exports ``name`` via ``BACKWARD_COMPAT_EXPORTS``.
    """
    for mod in discover_cli_cells():
        exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
        if name in exports and hasattr(mod, name):
            return getattr(mod, name)
    for mod in _discover_helper_modules():
        exports = getattr(mod, "BACKWARD_COMPAT_EXPORTS", ())
        if name in exports and hasattr(mod, name):
            return getattr(mod, name)
    raise AttributeError(f"CLI cells do not export attribute {name!r}")


def get_cli_cell_discovery_errors() -> list[dict[str, str]]:
    """Return a copy of recorded CLI cell discovery errors."""
    with _REGISTRY_LOCK:
        return [dict(entry) for entry in _DISCOVERY_ERRORS]


_SHIPPED_CLI_CELL_NAMES: frozenset[str] = frozenset(
    {
        "contrib_ship_cell",
        "doctor_caps_cell",
        "doctor_checks_cell",
        "init_cell",
        "install_status_cell",
        "jev_ci_peer_cell",
        "ops_rsi_cell",
        "passthrough_cell",
        "team_cell",
        "upgrade_cell",
        "upgrade_github_cell",
    }
)

_BUILTIN_CLI_CELL_MODULES: dict[str, types.ModuleType] = {}

try:
    from . import contrib_ship_cell

    _BUILTIN_CLI_CELL_MODULES["contrib_ship_cell"] = contrib_ship_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.contrib_ship_cell", _exc, strict=False)

try:
    from . import doctor_caps_cell

    _BUILTIN_CLI_CELL_MODULES["doctor_caps_cell"] = doctor_caps_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.doctor_caps_cell", _exc, strict=False)

try:
    from . import doctor_checks_cell

    _BUILTIN_CLI_CELL_MODULES["doctor_checks_cell"] = doctor_checks_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.doctor_checks_cell", _exc, strict=False)

try:
    from . import init_cell

    _BUILTIN_CLI_CELL_MODULES["init_cell"] = init_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.init_cell", _exc, strict=False)

try:
    from . import install_status_cell

    _BUILTIN_CLI_CELL_MODULES["install_status_cell"] = install_status_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.install_status_cell", _exc, strict=False)

try:
    from . import jev_ci_peer_cell

    _BUILTIN_CLI_CELL_MODULES["jev_ci_peer_cell"] = jev_ci_peer_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.jev_ci_peer_cell", _exc, strict=False)

try:
    from . import ops_rsi_cell

    _BUILTIN_CLI_CELL_MODULES["ops_rsi_cell"] = ops_rsi_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.ops_rsi_cell", _exc, strict=False)

try:
    from . import passthrough_cell

    _BUILTIN_CLI_CELL_MODULES["passthrough_cell"] = passthrough_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.passthrough_cell", _exc, strict=False)

try:
    from . import team_cell

    _BUILTIN_CLI_CELL_MODULES["team_cell"] = team_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.team_cell", _exc, strict=False)

try:
    from . import upgrade_cell

    _BUILTIN_CLI_CELL_MODULES["upgrade_cell"] = upgrade_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.upgrade_cell", _exc, strict=False)

try:
    from . import upgrade_github_cell

    _BUILTIN_CLI_CELL_MODULES["upgrade_github_cell"] = upgrade_github_cell
except Exception as _exc:
    _record_discovery_error(f"{__name__}.upgrade_github_cell", _exc, strict=False)


__all__ = [
    "clear_cli_cell_cache",
    "discover_cli_cells",
    "dispatch_cli_cells_passthrough",
    "get_cli_cell_discovery_errors",
    "register_all_cli_cells",
    "resolve_cli_cell_attr",
]
