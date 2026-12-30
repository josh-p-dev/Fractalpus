"""$0 local web + ANSI TUI Mission Control cockpit for Fractalpus."""

from __future__ import annotations

from fractalpus.mission_control.data import (
    collect_autopilot_health,
    collect_backlog_runway,
    collect_cost_savings_roi,
    collect_cost_status,
    collect_ghost_hands_status,
    collect_handoffs_status,
    collect_plain_english_summary,
    collect_prs_and_ci,
    collect_release_train_status,
    collect_smartscripts_catalog,
    collect_snapshot,
    collect_substrates_status,
    collect_swarm_status,
    collect_worktrees_status,
)
from fractalpus.mission_control.html import render_dashboard_html
from fractalpus.mission_control.server import (
    CockpitHTTPServer,
    create_cockpit_server,
    generate_session_token,
    is_loopback_host,
    validate_loopback_host,
)
from fractalpus.mission_control.tui import (
    render_plain_snapshot,
    render_tui,
    run_snapshot,
    run_tui,
)

__all__ = [
    "CockpitHTTPServer",
    "collect_autopilot_health",
    "collect_backlog_runway",
    "collect_cost_savings_roi",
    "collect_cost_status",
    "collect_ghost_hands_status",
    "collect_handoffs_status",
    "collect_plain_english_summary",
    "collect_prs_and_ci",
    "collect_release_train_status",
    "collect_smartscripts_catalog",
    "collect_snapshot",
    "collect_substrates_status",
    "collect_swarm_status",
    "collect_worktrees_status",
    "create_cockpit_server",
    "generate_session_token",
    "is_loopback_host",
    "render_dashboard_html",
    "render_plain_snapshot",
    "render_tui",
    "run_snapshot",
    "run_tui",
    "validate_loopback_host",
]
