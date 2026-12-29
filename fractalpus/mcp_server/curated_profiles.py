"""Curated tool profiles for the Fractalpus MCP server.

Provides pure-stdlib profile resolution and dynamic tool selection so callers
can expose either the full live tool catalog (``full``) or a compact,
high-leverage 8-tool subset (``core8``) without hard-coding stale tool names.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from typing import Any

PROFILE_CORE8 = "core8"
PROFILE_FULL = "full"
VALID_PROFILES = frozenset({PROFILE_CORE8, PROFILE_FULL})
PROFILE_ENV_VAR = "FRACTALPUS_MCP_PROFILE"
CORE8_TARGET_COUNT = 8

_CORE8_PREFERENCE_ORDER: tuple[str, ...] = (
    "fractalpus_do",
    "fractalpus_status",
    "fractalpus_doctor",
    "fractalpus_capabilities",
    "fractalpus_smartscript_run",
    "fractalpus_memory_query",
    "bus_directory",
    "bus_send",
    "bus_inbox",
    "fractalpus_vitals",
    "fractalpus_architect_scan",
    "octopus_quality",
)


def _normalize_profile(raw: str) -> str:
    """Normalize and validate a profile name."""
    normalized = raw.strip().lower()
    if normalized not in VALID_PROFILES:
        valid = ", ".join(sorted(VALID_PROFILES))
        raise ValueError(f"Unknown MCP profile {raw!r}; expected one of: {valid}")
    return normalized


def resolve_profile(
    explicit_profile: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the active MCP tool profile.

    Precedence:
    1. ``explicit_profile`` (if not ``None`` and non-empty after stripping).
    2. ``FRACTALPUS_MCP_PROFILE`` from ``env`` (defaults to ``os.environ``).
    3. ``"full"`` (default).

    Raises:
        ValueError: If the resolved profile name is not in ``VALID_PROFILES``.
    """
    if explicit_profile is not None:
        return _normalize_profile(explicit_profile)

    source = os.environ if env is None else env
    raw_env = source.get(PROFILE_ENV_VAR)
    if raw_env is not None and raw_env.strip():
        return _normalize_profile(raw_env)

    return PROFILE_FULL


def _tool_name(tool: Mapping[str, Any]) -> str | None:
    """Extract a non-empty string tool name from a tool mapping."""
    name = tool.get("name")
    if isinstance(name, str) and name:
        return name
    return None


def select_core8_tool_names(tools: Sequence[Mapping[str, Any]]) -> list[str]:
    """Dynamically select up to 8 highest-leverage tool names from ``tools``.

    Every returned name is guaranteed to exist in ``tools``. Ranked preference
    matches come first; if fewer than ``CORE8_TARGET_COUNT`` match, remaining
    unique tool names are appended deterministically in sorted order.
    """
    available: list[str] = []
    seen_available: set[str] = set()
    for tool in tools:
        name = _tool_name(tool)
        if name is not None and name not in seen_available:
            seen_available.add(name)
            available.append(name)

    if len(available) <= CORE8_TARGET_COUNT:
        return available

    selected: list[str] = []
    selected_set: set[str] = set()

    for preferred in _CORE8_PREFERENCE_ORDER:
        if preferred in seen_available and preferred not in selected_set:
            selected.append(preferred)
            selected_set.add(preferred)
            if len(selected) == CORE8_TARGET_COUNT:
                return selected

    for name in sorted(available):
        if name not in selected_set:
            selected.append(name)
            selected_set.add(name)
            if len(selected) == CORE8_TARGET_COUNT:
                return selected

    return selected


def filter_tools_for_profile(
    tools: Sequence[dict[str, Any]],
    profile: str,
) -> list[dict[str, Any]]:
    """Filter ``tools`` according to ``profile``, preserving tool schemas."""
    resolved = _normalize_profile(profile)
    if resolved == PROFILE_FULL:
        return list(tools)

    allowed = set(select_core8_tool_names(tools))
    return [tool for tool in tools if _tool_name(tool) in allowed]


def is_tool_allowed_in_profile(
    tool_name: str,
    tools: Sequence[Mapping[str, Any]],
    profile: str,
) -> bool:
    """Return True if ``tool_name`` exists in ``tools`` and is allowed in ``profile``."""
    resolved = _normalize_profile(profile)
    available = {name for tool in tools if (name := _tool_name(tool)) is not None}
    if tool_name not in available:
        return False

    if resolved == PROFILE_FULL:
        return True

    return tool_name in set(select_core8_tool_names(tools))
