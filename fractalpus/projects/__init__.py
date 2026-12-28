"""Multi-project Antigravity discovery, bootstrap, launch, and swarm transfer."""
from __future__ import annotations

from .bootstrap import bootstrap_project
from .discovery import discover_projects, resolve_project_id_for_repo
from .launcher import launch_project_l0
from .transfer import transfer_swarm

__all__ = [
    "bootstrap_project",
    "discover_projects",
    "launch_project_l0",
    "resolve_project_id_for_repo",
    "transfer_swarm",
]
