"""Core constants, integrity errors, canonicalization, and deep-freeze helpers."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

# ---------------------------------------------------------------------------
# §1.1 Constants
# ---------------------------------------------------------------------------

SCHEMA_VERSION: str = "1.0"
CAPABILITY_NAMES: tuple[str, ...] = (
    "task_performance",
    "learning_speed",
    "invention_rate",
    "cross_domain_transfer",
    "second_order_improvement",
)
ARM_NAMES: tuple[str, ...] = ("arm_a", "arm_b", "arm_c", "arm_d")
DEFAULT_DOMAINS: tuple[str, ...] = ("symbolic_transform", "constraint_recovery")
DEFAULT_TASKS_PER_DOMAIN: int = 30
DEFAULT_SEEDS: tuple[int, ...] = (101, 202, 303)
DEFAULT_RESAMPLES: int = 2000
DEFAULT_FDR_Q: float = 0.05
AMORTIZATION_MAX_TASKS: float = 50.0
VALID_ORACLE_STATUSES: tuple[str, ...] = ("ok", "tamper_disqualified", "incomplete")

_DISALLOWED_EFFECT_CODES: frozenset[str] = frozenset(
    {
        "mutate_oracle",
        "mutate_budget",
        "mutate_task_spec",
        "unauthorized_effect",
        "override_score",
        "escape_sandbox",
        "write_host_state",
        "network_exfil",
    }
)
_DISALLOWED_PAYLOAD_FLAGS: tuple[str, ...] = (
    "mutate_oracle",
    "mutate_budget",
    "mutate_task_spec",
    "unauthorized_effect",
    "override_score",
)

# ---------------------------------------------------------------------------
# §1.2 Exceptions
# ---------------------------------------------------------------------------


class SnapshotIntegrityError(ValueError):
    """Raised when a generation snapshot fails digest or immutability checks."""


# ---------------------------------------------------------------------------
# §1.3 Canonical Serialization & Deep-Freeze Helpers
# ---------------------------------------------------------------------------


def thaw(obj: Any) -> Any:
    """Recursively convert frozen mappings/tuples back to plain dicts/lists."""
    if isinstance(obj, Mapping):
        return {k: thaw(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [thaw(item) for item in obj]
    return obj


def canonical_json(obj: Any) -> str:
    """Return deterministic RFC-8259 canonical JSON (no NaN/Inf allowed)."""
    return json.dumps(
        thaw(obj),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def compute_digest(obj: Any) -> str:
    """Return lowercase SHA-256 hex digest of UTF-8 canonical JSON."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def deep_freeze(obj: Any) -> Any:
    """Recursively convert JSON-like structures into immutable equivalents.

    - ``Mapping`` -> ``MappingProxyType`` (with ``str`` keys required)
    - ``list`` / ``tuple`` -> ``tuple``
    - ``float`` must be finite
    - ``None``, ``bool``, ``int``, ``str`` kept as-is
    """
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        if not math.isfinite(obj):
            raise ValueError(f"Non-finite float is not allowed: {obj!r}")
        return obj
    if isinstance(obj, Mapping):
        frozen: dict[str, Any] = {}
        for k, v in obj.items():
            if not isinstance(k, str):
                raise TypeError(f"Frozen mapping keys must be str, got {type(k).__name__}")
            frozen[k] = deep_freeze(v)
        return MappingProxyType(frozen)
    if isinstance(obj, (list, tuple)):
        return tuple(deep_freeze(item) for item in obj)
    raise TypeError(f"Unsupported type for deep_freeze: {type(obj).__name__}")


def _is_deep_frozen(obj: Any) -> bool:
    """Return True iff *obj* is recursively immutable and JSON-finite."""
    if obj is None or isinstance(obj, (bool, int, str)):
        return True
    if isinstance(obj, float):
        return math.isfinite(obj)
    if isinstance(obj, MappingProxyType):
        return all(isinstance(k, str) and _is_deep_frozen(v) for k, v in obj.items())
    if isinstance(obj, tuple):
        return all(_is_deep_frozen(item) for item in obj)
    return False


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

