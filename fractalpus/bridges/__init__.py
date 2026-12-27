"""External ecosystem bridges for Fractalpus.

Generation and validation are pure. The workflow writer verifies installed
bytes before recording a changed workflow in the repository ledger.
"""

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
