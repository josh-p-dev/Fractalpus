"""Backward-compatible re-export facade for ``fractalpus.smartscripts.agentic``.

# Reason: preserve existing ``fractalpus.smartscripts.agentic_engine`` imports
# during cellular package migration; Expiry: 2027-03-01.
"""

from __future__ import annotations

from fractalpus.smartscripts.agentic import (
    ALIGNMENT_VERDICTS,
    FORBIDDEN_BASENAMES,
    FORBIDDEN_EXTENSIONS,
    FORBIDDEN_PATH_PARTS,
    SEARCH_EXCLUDE_DIRS,
    AgenticEngineHooks,
    AgenticEngineReceipt,
    SmartScriptAgenticEngine,
    Toolset,
    ToolSpec,
    default_curiosity_toolset,
    is_forbidden_path,
    resolve_safe_path,
    scoped_actuation_toolset,
)

__all__ = [
    "ALIGNMENT_VERDICTS",
    "FORBIDDEN_BASENAMES",
    "FORBIDDEN_EXTENSIONS",
    "FORBIDDEN_PATH_PARTS",
    "SEARCH_EXCLUDE_DIRS",
    "AgenticEngineHooks",
    "AgenticEngineReceipt",
    "SmartScriptAgenticEngine",
    "ToolSpec",
    "Toolset",
    "default_curiosity_toolset",
    "is_forbidden_path",
    "resolve_safe_path",
    "scoped_actuation_toolset",
]
