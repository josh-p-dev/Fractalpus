"""External ecosystem bridges for Fractalpus (GitHub Actions, CI/CD, etc.)."""

from __future__ import annotations

from .gh_actions_bridge import (
    DEFAULT_WORKFLOW_REL_PATH,
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
    write_gh_actions_workflow,
)

__all__ = [
    "DEFAULT_WORKFLOW_REL_PATH",
    "WorkflowGenConfig",
    "generate_gh_actions_workflow",
    "validate_workflow_yaml",
    "write_gh_actions_workflow",
]
