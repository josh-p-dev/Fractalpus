"""Fractalpus infrastructure primitives."""

from __future__ import annotations

from .card_hints import (
    CARD_HINTS_MAX_BYTES_ENV,
    CARD_HINTS_PATH_ENV,
    lookup_card_hint,
    prune_card_hints,
    register_card_hint,
    resolve_card_hints_path,
)
from .resilience import (
    CallPermit,
    CircuitBreaker,
    CircuitConfig,
    CircuitOpenError,
    CircuitRegistry,
    CircuitSnapshot,
    CircuitState,
    ErrorClass,
    classify_error,
)
from .volume_pool import (
    DEFAULT_SPILLOVER_HEADROOM_GB,
    POOL_ROOT_OVERRIDE_ENV,
    SCHEMA_VERSION,
    SPILLOVER_HEADROOM_ENV,
    VolumeInfo,
    build_pool_paths,
    discover_local_volumes,
    select_best_volume,
)

__all__ = [
    "CARD_HINTS_MAX_BYTES_ENV",
    "CARD_HINTS_PATH_ENV",
    "CallPermit",
    "CircuitBreaker",
    "CircuitConfig",
    "CircuitOpenError",
    "CircuitRegistry",
    "CircuitSnapshot",
    "CircuitState",
    "DEFAULT_SPILLOVER_HEADROOM_GB",
    "ErrorClass",
    "POOL_ROOT_OVERRIDE_ENV",
    "SCHEMA_VERSION",
    "SPILLOVER_HEADROOM_ENV",
    "VolumeInfo",
    "build_pool_paths",
    "classify_error",
    "discover_local_volumes",
    "lookup_card_hint",
    "prune_card_hints",
    "register_card_hint",
    "resolve_card_hints_path",
    "select_best_volume",
]
