"""Live read-only data collectors for the Fractalpus Mission Control cockpit.

Pure stdlib collectors with graceful fallbacks and honest ``observed`` flags.
Never hangs when optional external binaries (e.g., ``gh``) or sibling modules
(e.g., ``fractalpus.cost_arbitrage``) are unavailable.

This module is a thin compatibility facade re-exporting symbols from
``data_helpers``, ``data_collectors``, ``data_telemetry``, and
``data_live_feed``.
"""

from __future__ import annotations

import shutil  # noqa: F401  # re-exported for test patch compatibility
import subprocess  # noqa: F401  # re-exported for test patch compatibility
from pathlib import Path
from typing import Any

from .data_collectors import (
    _collect_decisions,
    _collect_recent_handoffs,
    _extract_bus_entries,
    _parse_astra_status_and_verdict,
    collect_cost_status,
    collect_ghost_hands_status,
    collect_handoffs_status,
    collect_prs_and_ci,
    collect_smartscripts_catalog,
    collect_substrates_status,
    collect_swarm_status,
    collect_worktrees_status,
)
from .data_helpers import (
    _DEFAULT_SUBPROCESS_TIMEOUT_S,
    _MAX_READ_BYTES,
    _MAX_TAIL_READ_BYTES,
    LIVE_FEED_SCHEMA_VERSION,
    PLAIN_SUMMARY_SCHEMA_VERSION,
    SCHEMA_VERSION,
    _normalize_level,
    _prefer_local_ops_dir,
    _read_installed_version,
    _read_json_safe,
    _read_jsonl_safe,
    _read_jsonl_tail_safe,
    _resolve_gh_timeout_s,
    _resolve_ops_dir,
    _resolve_repo_root,
    _resolve_runtime_paths,
    _safe_finite_float,
    _safe_nonneg_int,
    _utc_now_iso,
    _validate_loopback_watch_url,
)
from .data_live_feed import (
    _BEARER_TOKEN_RE,
    _CID_RE,
    _JWT_TOKEN_RE,
    _LEVEL_LABELS,
    _POSIX_HOME_PATH_RE,
    _SECRET_PREFIX_RE,
    _TILDE_PATH_RE,
    _UUID_RE,
    _WHITESPACE_RE,
    _WIN_PATH_RE,
    LiveMissionFeed,
    _clean_headline_fragment,
    collect_live_feed_delta,
    format_plain_english_event,
    scrub_live_feed_payload,
    scrub_live_feed_text,
)
from .data_telemetry import (
    _discover_read_share_candidates,
    _extract_seat_entries,
    _normalize_seat_health_status,
    _probe_hub_flavor,
    _read_pid_file,
    _summarize_active_waves,
    collect_autopilot_health,
    collect_backlog_runway,
    collect_cost_savings_roi,
    collect_hdesk_seat_health,
    collect_hub_runtime_status,
    collect_read_share_metrics,
    collect_release_train_status,
    collect_world_state_summary,
)
from .event_stream_bridge import (
    EventFrame,
    EventStreamBridge,
    Subscriber,
)

__all__ = [
    "LIVE_FEED_SCHEMA_VERSION",
    "PLAIN_SUMMARY_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "_BEARER_TOKEN_RE",
    "_CID_RE",
    "_DEFAULT_SUBPROCESS_TIMEOUT_S",
    "_JWT_TOKEN_RE",
    "_LEVEL_LABELS",
    "_MAX_READ_BYTES",
    "_MAX_TAIL_READ_BYTES",
    "_POSIX_HOME_PATH_RE",
    "_SECRET_PREFIX_RE",
    "_TILDE_PATH_RE",
    "_UUID_RE",
    "_WHITESPACE_RE",
    "_WIN_PATH_RE",
    "EventFrame",
    "EventStreamBridge",
    "LiveMissionFeed",
    "Subscriber",
    "_clean_headline_fragment",
    "_collect_decisions",
    "_collect_recent_handoffs",
    "_discover_read_share_candidates",
    "_extract_bus_entries",
    "_extract_seat_entries",
    "_normalize_level",
    "_normalize_seat_health_status",
    "_parse_astra_status_and_verdict",
    "_prefer_local_ops_dir",
    "_probe_hub_flavor",
    "_read_installed_version",
    "_read_json_safe",
    "_read_jsonl_safe",
    "_read_jsonl_tail_safe",
    "_read_pid_file",
    "_resolve_gh_timeout_s",
    "_resolve_ops_dir",
    "_resolve_repo_root",
    "_resolve_runtime_paths",
    "_safe_finite_float",
    "_safe_nonneg_int",
    "_summarize_active_waves",
    "_utc_now_iso",
    "_validate_loopback_watch_url",
    "collect_autopilot_health",
    "collect_backlog_runway",
    "collect_cost_savings_roi",
    "collect_cost_status",
    "collect_event_delta",
    "collect_ghost_hands_status",
    "collect_handoffs_status",
    "collect_hdesk_seat_health",
    "collect_hub_runtime_status",
    "collect_live_feed_delta",
    "collect_plain_english_summary",
    "collect_prs_and_ci",
    "collect_read_share_metrics",
    "collect_release_train_status",
    "collect_smartscripts_catalog",
    "collect_snapshot",
    "collect_substrates_status",
    "collect_swarm_status",
    "collect_worktrees_status",
    "collect_world_state_summary",
    "create_event_stream_bridge",
    "format_plain_english_event",
    "scrub_live_feed_payload",
    "scrub_live_feed_text",
]

def collect_plain_english_summary(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Build a fast (<2s), $0 local plain-English Mission Control summary.

    Deliberately skips slow external ``gh`` queries and ``git worktree list``.
    """
    root = _resolve_repo_root(repo_root)
    swarm = collect_swarm_status(root)
    return {
        "schema_version": PLAIN_SUMMARY_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "backlog_runway": collect_backlog_runway(root),
        "active_waves": _summarize_active_waves(swarm),
        "release_train": collect_release_train_status(root),
        "autopilot_health": collect_autopilot_health(root),
        "cost_savings_roi": collect_cost_savings_roi(root),
        "live_feed": collect_live_feed_delta(root),
    }


def collect_snapshot(
    repo_root: Path | str | None = None,
    *,
    include_prs: bool = True,
) -> dict[str, Any]:
    """Build unified live Mission Control JSON snapshot."""
    root = _resolve_repo_root(repo_root)
    handoffs_bundle = collect_handoffs_status(root, include_prs=include_prs)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "repo_root": str(root),
        "swarm": collect_swarm_status(root),
        "substrates": collect_substrates_status(root),
        "prs_ci": handoffs_bundle["prs_ci"],
        "smartscripts": collect_smartscripts_catalog(root),
        "ghost_hands": collect_ghost_hands_status(root),
        "handoffs": {
            "observed": handoffs_bundle["observed"],
            "count": handoffs_bundle["handoff_count"],
            "items": handoffs_bundle["handoffs"],
        },
        "decisions": handoffs_bundle["decisions"],
        "worktrees": collect_worktrees_status(root),
        "cost": collect_cost_status(root),
        "backlog_runway": collect_backlog_runway(root),
        "release_train": collect_release_train_status(root),
        "autopilot_health": collect_autopilot_health(root),
        "cost_savings_roi": collect_cost_savings_roi(root),
        "world_state": collect_world_state_summary(root),
        "live_feed": collect_live_feed_delta(root),
    }


def create_event_stream_bridge(
    repo_root: Path | str | None = None,
    **kwargs: Any,
) -> EventStreamBridge:
    """Create an ``EventStreamBridge`` bound to the resolved ``.ops`` directory."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _resolve_ops_dir(root)
    return EventStreamBridge(ops_dir, **kwargs)


def collect_event_delta(
    repo_root: Path | str | None = None,
    *,
    last_event_id: int | str | None = None,
) -> list[dict[str, Any]]:
    """Return replayable SSE event frames since ``last_event_id``."""
    bridge = create_event_stream_bridge(repo_root)
    frames = bridge.replay_since(last_event_id)
    return [{"seq": frame.seq, "event": frame.event, "data": frame.data} for frame in frames]
