"""Cellular SmartScript agentic engine package.

Re-exports the public engine, toolset, safety, and canonical verdict contracts.
"""

from __future__ import annotations

from fractalpus.smartscripts.agentic.engine import (
    AgenticEngineHooks,
    AgenticEngineReceipt,
    SmartScriptAgenticEngine,
)
from fractalpus.smartscripts.agentic.safety import (
    FORBIDDEN_BASENAMES,
    FORBIDDEN_EXTENSIONS,
    FORBIDDEN_PATH_PARTS,
    SEARCH_EXCLUDE_DIRS,
    is_forbidden_path,
    resolve_safe_path,
)
from fractalpus.smartscripts.agentic.toolsets import (
    ToolSpec,
    Toolset,
    default_curiosity_toolset,
    scoped_actuation_toolset,
)
from fractalpus.smartscripts.base import ALIGNMENT_VERDICTS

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
