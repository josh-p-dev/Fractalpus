"""Org physics contract and mutable runtime bounds for the Fractalpus bus.

Pure Python 3.10+ standard-library implementation with zero third-party dependencies.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
import threading
from typing import Any

__all__ = [
    "DEFAULT_SCHEMA_VERSION",
    "DEFAULT_ALLOWED_RUN_STATES",
    "DEFAULT_REQUIRED_LAYOUT",
    "DEFAULT_ALLOWED_TIERS",
    "MAX_ORG_DEPTH",
    "RUNTIME_BOUNDS_LIMITS",
    "OrgPhysicsContract",
    "OrgRuntimeBounds",
]

DEFAULT_SCHEMA_VERSION: str = "1.0.0"
DEFAULT_ALLOWED_RUN_STATES: frozenset[str] = frozenset(
    {
        "PENDING",
        "RUNNING",
        "PIVOT_REQUESTED",
        "REPLANNING",
        "COMMITTED",
        "COMPLETED",
        "FAILED",
        "ESCALATED",
    }
)
DEFAULT_REQUIRED_LAYOUT: tuple[str, ...] = (".ops", "fractalpus", "tests", "docs")
DEFAULT_ALLOWED_TIERS: tuple[str, ...] = ("L0", "L1", "L2", "L3")
MAX_ORG_DEPTH: int = 3
RUNTIME_BOUNDS_LIMITS: dict[str, tuple[int, int]] = {
    "max_inflight_tasks": (1, 256),
    "max_payload_bytes": (1024, 16_777_216),
    "max_brief_chars": (256, 262_144),
    "max_replan_passes": (1, 10),
}

_BOUNDS_FIELDS: tuple[str, ...] = tuple(RUNTIME_BOUNDS_LIMITS.keys())


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _require_int_in_range(value: Any, field_name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer in [{low}, {high}]")
    if value < low or value > high:
        raise ValueError(
            f"{field_name} must satisfy {low} <= {field_name} <= {high}, got {value}"
        )
    return value


@dataclass(frozen=True)
class OrgPhysicsContract:
    """Immutable structural and lifecycle invariants for the organization bus."""

    schema_version: str = DEFAULT_SCHEMA_VERSION
    allowed_run_states: frozenset[str] = DEFAULT_ALLOWED_RUN_STATES
    required_layout: tuple[str, ...] = DEFAULT_REQUIRED_LAYOUT
    allowed_tiers: tuple[str, ...] = DEFAULT_ALLOWED_TIERS
    max_depth: int = MAX_ORG_DEPTH

    def __post_init__(self) -> None:
        if (
            not isinstance(self.schema_version, str)
            or not self.schema_version.strip()
            or self.schema_version != self.schema_version.strip()
        ):
            raise ValueError("schema_version must be a non-empty stripped string")

        if not isinstance(self.allowed_run_states, frozenset) or not self.allowed_run_states:
            raise ValueError("allowed_run_states must be a non-empty frozenset of strings")
        for state in self.allowed_run_states:
            _require_non_empty_str(state, "allowed_run_states entry")

        if not isinstance(self.required_layout, tuple) or not self.required_layout:
            raise ValueError("required_layout must be a non-empty tuple of strings")
        for entry in self.required_layout:
            _require_non_empty_str(entry, "required_layout entry")

        if not isinstance(self.allowed_tiers, tuple) or self.allowed_tiers != (
            "L0",
            "L1",
            "L2",
            "L3",
        ):
            raise ValueError(
                'allowed_tiers must be the tuple ("L0", "L1", "L2", "L3")'
            )

        if isinstance(self.max_depth, bool) or not isinstance(self.max_depth, int):
            raise ValueError("max_depth must be the integer 3")
        if self.max_depth != 3:
            raise ValueError(f"max_depth must equal 3, got {self.max_depth}")

    def validate_tier(self, tier: str) -> bool:
        """Return True iff ``tier`` is a valid string in ``allowed_tiers``."""
        return isinstance(tier, str) and tier in self.allowed_tiers

    def validate_depth(self, depth: int) -> None:
        """Validate that ``depth`` is an integer within ``[0, max_depth]``."""
        if (
            isinstance(depth, bool)
            or not isinstance(depth, int)
            or depth < 0
            or depth > self.max_depth
        ):
            raise ValueError(
                f"depth must be an integer in [0, {self.max_depth}], got {depth!r}"
            )

    def validate_state(self, state: str) -> None:
        """Validate that ``state`` is a member of ``allowed_run_states``."""
        if not isinstance(state, str) or state not in self.allowed_run_states:
            raise ValueError(f"state {state!r} is not in allowed_run_states")

    def validate_layout(self, root: Path | str) -> list[str]:
        """Return missing required directories relative to ``root``."""
        if isinstance(root, str):
            _require_non_empty_str(root, "root")
        elif not isinstance(root, Path):
            raise ValueError(f"root must be a Path or non-empty string, got {type(root).__name__}")
        base = Path(root)
        return [rel for rel in self.required_layout if not (base / rel).is_dir()]


@dataclass
class OrgRuntimeBounds:
    """Validated mutable runtime limits for org bus execution."""

    max_inflight_tasks: int = 16
    max_payload_bytes: int = 262_144
    max_brief_chars: int = 32_768
    max_replan_passes: int = 3

    def __post_init__(self) -> None:
        object.__setattr__(self, "_lock", threading.RLock())
        self.validate()

    def __setattr__(self, name: str, value: Any) -> None:
        if name in RUNTIME_BOUNDS_LIMITS:
            low, high = RUNTIME_BOUNDS_LIMITS[name]
            lock = self.__dict__.get("_lock")
            if lock is not None:
                with lock:
                    validated = _require_int_in_range(value, name, low, high)
                    object.__setattr__(self, name, validated)
            else:
                validated = _require_int_in_range(value, name, low, high)
                object.__setattr__(self, name, validated)
            return
        object.__setattr__(self, name, value)

    def validate(self) -> None:
        """Validate every bound field against ``RUNTIME_BOUNDS_LIMITS``."""
        with self._lock:
            for field_name, (low, high) in RUNTIME_BOUNDS_LIMITS.items():
                _require_int_in_range(getattr(self, field_name), field_name, low, high)

    def diff(self, other: OrgRuntimeBounds) -> dict[str, tuple[int, int]]:
        """Return ``{field: (old_val, new_val)}`` for fields differing from ``other``."""
        if not isinstance(other, OrgRuntimeBounds):
            raise TypeError(
                f"other must be an OrgRuntimeBounds instance, got {type(other).__name__}"
            )
        self_snap = self.to_dict()
        other_snap = other.to_dict()
        changes: dict[str, tuple[int, int]] = {}
        for field_name in _BOUNDS_FIELDS:
            old_val = self_snap[field_name]
            new_val = other_snap[field_name]
            if old_val != new_val:
                changes[field_name] = (old_val, new_val)
        return changes

    def _validate_updates(self, updates: Mapping[str, Any]) -> dict[str, int]:
        validated: dict[str, int] = {}
        for key, value in updates.items():
            if key not in RUNTIME_BOUNDS_LIMITS:
                raise ValueError(f"Unknown runtime bound field: {key!r}")
            low, high = RUNTIME_BOUNDS_LIMITS[key]
            validated[key] = _require_int_in_range(value, key, low, high)
        return validated

    def apply_updates(self, **updates: int) -> OrgRuntimeBounds:
        """Atomically validate and apply keyword updates to this instance."""
        with self._lock:
            validated = self._validate_updates(updates)
            for key, value in validated.items():
                object.__setattr__(self, key, value)
        return self

    def apply_diff(self, updates: Mapping[str, int]) -> dict[str, tuple[int, int]]:
        """Atomically validate and apply mapping updates, returning changed fields."""
        if not isinstance(updates, Mapping):
            raise TypeError(
                f"updates must be a Mapping, got {type(updates).__name__}"
            )
        with self._lock:
            validated = self._validate_updates(updates)
            changes: dict[str, tuple[int, int]] = {}
            for key, new_val in validated.items():
                old_val = getattr(self, key)
                if old_val != new_val:
                    changes[key] = (old_val, new_val)
            for key, new_val in validated.items():
                object.__setattr__(self, key, new_val)
        return changes

    def to_dict(self) -> dict[str, int]:
        """Return a plain dict containing the four runtime bound fields."""
        with self._lock:
            return {
                field_name: getattr(self, field_name) for field_name in _BOUNDS_FIELDS
            }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> OrgRuntimeBounds:
        """Construct and validate ``OrgRuntimeBounds`` from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError(f"data must be a Mapping, got {type(data).__name__}")
        unknown = [key for key in data if key not in RUNTIME_BOUNDS_LIMITS]
        if unknown:
            raise ValueError(f"Unknown runtime bound field(s): {unknown!r}")
        kwargs = {key: data[key] for key in _BOUNDS_FIELDS if key in data}
        return cls(**kwargs)
