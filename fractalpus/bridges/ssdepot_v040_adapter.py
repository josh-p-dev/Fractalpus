"""Deprecated thin shim delegating to ``fractalpus.bridges.ssdepot_client``.

Provides backwards-compatible access to the unified ``smartscript-depot``
v0.4.0+ adapter functions now hosted in :mod:`fractalpus.bridges.ssdepot_client`.
"""

from __future__ import annotations

import warnings
from typing import Any

from fractalpus.bridges.ssdepot_client import (
    CORE_SYMBOL_NAMES,
    MISSING_DEPOT_V040_HINT,
    OPTIONAL_SUBPACKAGES,
    SYMBOL_SUBPACKAGES,
    compile_and_execute_expr,
    create_dag_executor,
    create_depot,
    create_pack_registry,
    is_depot_available,
    safe_import_subpackage,
    verify_manifest_certificate,
)
from fractalpus.bridges.ssdepot_client import (
    get_depot_symbols as _client_get_depot_symbols,
)
from fractalpus.bridges.ssdepot_client import (
    get_depot_version as _client_get_depot_version,
)
from fractalpus.bridges.ssdepot_client import (
    probe_v040_capabilities as _client_probe_v040_capabilities,
)

DEPRECATION_MESSAGE = (
    "ssdepot_v040_adapter is deprecated; use fractalpus.bridges.ssdepot_client.DepotProtocolV1Client instead."
)


def _emit_deprecation() -> None:
    warnings.warn(DEPRECATION_MESSAGE, DeprecationWarning, stacklevel=3)


def get_depot_version() -> str | None:
    """Return the installed ``smartscript_depot.__version__`` or ``None``."""
    _emit_deprecation()
    return _client_get_depot_version()


def get_depot_symbols() -> dict[str, Any]:
    """Lazily resolve core ``smartscript_depot`` v0.4.0 symbols and subpackages."""
    _emit_deprecation()
    return _client_get_depot_symbols()


def probe_v040_capabilities() -> dict[str, Any]:
    """Return a JSON-serializable capability report for ``smartscript-depot`` v0.4.0."""
    _emit_deprecation()
    return _client_probe_v040_capabilities()


__all__ = [
    "CORE_SYMBOL_NAMES",
    "DEPRECATION_MESSAGE",
    "MISSING_DEPOT_V040_HINT",
    "OPTIONAL_SUBPACKAGES",
    "SYMBOL_SUBPACKAGES",
    "compile_and_execute_expr",
    "create_dag_executor",
    "create_depot",
    "create_pack_registry",
    "get_depot_symbols",
    "get_depot_version",
    "is_depot_available",
    "probe_v040_capabilities",
    "safe_import_subpackage",
    "verify_manifest_certificate",
]
