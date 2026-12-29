"""$0 local web + ANSI TUI Mission Control cockpit for Fractalpus."""

from __future__ import annotations

from fractalpus.cockpit.data import (
    collect_cost_status,
    collect_ghost_hands_status,
    collect_handoffs_status,
    collect_prs_and_ci,
    collect_smartscripts_catalog,
    collect_snapshot,
    collect_swarm_status,
    collect_worktrees_status,
)
from fractalpus.cockpit.html import render_dashboard_html
from fractalpus.cockpit.server import (
    CockpitHTTPServer,
    create_cockpit_server,
    generate_session_token,
    is_loopback_host,
    validate_loopback_host,
)
from fractalpus.cockpit.tui import render_tui, run_tui

__all__ = [
    "CockpitHTTPServer",
    "collect_cost_status",
    "collect_ghost_hands_status",
    "collect_handoffs_status",
    "collect_prs_and_ci",
    "collect_smartscripts_catalog",
    "collect_snapshot",
    "collect_swarm_status",
    "collect_worktrees_status",
    "create_cockpit_server",
    "generate_session_token",
    "is_loopback_host",
    "render_dashboard_html",
    "render_tui",
    "run_tui",
    "validate_loopback_host",
]
