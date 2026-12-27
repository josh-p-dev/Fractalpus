"""Thin compatibility facade for the Native Work Market Portal.

Delegates to modular cells under ``fractalpus.board_cells.work_market``
(``ledger``, ``portal``, ``guard``) while preserving 100% of public/private exports
and isolated-wheel safety.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fractalpus.board_cells.work_market import guard as _guard
from fractalpus.board_cells.work_market import ledger as _ledger
from fractalpus.board_cells.work_market import portal as _portal
from fractalpus.board_cells.work_market.ledger import (
    DEFAULT_OPS_LOG_FILENAME,
    EVENT_BID_SUBMITTED,
    EVENT_HEAD_SHA_VERIFIED,
    EVENT_LEASE_EXPIRED_REQUEUED,
    EVENT_LEASE_GRANTED,
    EVENT_LEASE_HEARTBEAT,
    EVENT_MERGED,
    EVENT_TASK_POSTED,
    EVENT_TYPES,
    GENESIS_PREV_HASH,
    ORGAN_ID,
    REQUIRED_EVENT_FIELDS,
    SCHEMA_VERSION,
    WorkMarketError,
    append_event,
    compute_event_hash,
    normalize_glob_list,
    normalize_head_sha,
    read_events,
    verify_chain,
    _canonical_json as _canonical_json,
    _EVENT_TYPE_SET as _EVENT_TYPE_SET,
    _format_utc as _format_utc,
    _get_thread_lock as _get_thread_lock,
    _HEX_SHA_RE as _HEX_SHA_RE,
    _log_file_lock as _log_file_lock,
    _LOG_LOCKS as _LOG_LOCKS,
    _LOG_LOCKS_GUARD as _LOG_LOCKS_GUARD,
    _normalize_finite_number as _normalize_finite_number,
    _normalize_ttl_seconds as _normalize_ttl_seconds,
    _parse_jsonl_file as _parse_jsonl_file,
    _parse_utc as _parse_utc,
    _require_non_empty_str as _require_non_empty_str,
    _utc_now as _utc_now,
)
from fractalpus.board_cells.work_market.portal import (
    discover_native_binary,
    dispatch_native_board_ship,
    replay_events,
    windows_silent_subprocess_kwargs as windows_silent_subprocess_kwargs,
    _looks_unsupported_subcommand as _looks_unsupported_subcommand,
    _UNSUPPORTED_MARKERS as _UNSUPPORTED_MARKERS,
)


class WorkMarketEngine(_guard.WorkMarketEngine):
    """Append-only hash-chained Work Market engine with TTL fencing & HEAD-SHA merge gate."""


def resolve_default_log_path(ops_dir: str | Path | None = None) -> Path:
    """Resolve the default work-market JSONL event log path, honoring ``FRACTALPUS_OPS_DIR``."""
    return _ledger.resolve_default_log_path(ops_dir=ops_dir)


def verify_log_chain(
    log_path: str | Path, *, fail_closed: bool = False
) -> dict[str, Any]:
    """Verify JSONL syntax and hash-chain integrity of an event log file."""
    return _ledger.verify_log_chain(log_path, fail_closed=fail_closed)


def replay_log(
    log_path: str | Path, *, verify_chain_integrity: bool = True
) -> dict[str, Any]:
    """Read and deterministically replay a JSONL event log file."""
    return _portal.replay_log(log_path, verify_chain_integrity=verify_chain_integrity)


def run_board_ship_portal(
    subcommand: str,
    args: list[str] | tuple[str, ...] = (),
    *,
    fallback_fn: Callable[[], dict[str, Any]] | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Dispatch to native ``board-ship`` portal and fall back cleanly to Python parity."""
    return _portal.run_board_ship_portal(
        subcommand, args, fallback_fn=fallback_fn, timeout_seconds=timeout_seconds
    )


def check_glob_overlap_portal(
    glob_a: str,
    glob_b: str,
    *,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Check glob overlap via native ``board-ship glob-overlap`` portal with Python parity fallback."""
    return _portal.check_glob_overlap_portal(
        glob_a, glob_b, timeout_seconds=timeout_seconds
    )


def emit_work_market_telemetry(**kwargs: Any) -> dict[str, Any]:
    """Build DecisionContractV1/DecisionEffectV1 and emit fail-open via octopus_ledger."""
    return _portal.emit_work_market_telemetry(**kwargs)


__all__ = [
    "DEFAULT_OPS_LOG_FILENAME",
    "EVENT_BID_SUBMITTED",
    "EVENT_HEAD_SHA_VERIFIED",
    "EVENT_LEASE_EXPIRED_REQUEUED",
    "EVENT_LEASE_GRANTED",
    "EVENT_LEASE_HEARTBEAT",
    "EVENT_MERGED",
    "EVENT_TASK_POSTED",
    "EVENT_TYPES",
    "GENESIS_PREV_HASH",
    "ORGAN_ID",
    "REQUIRED_EVENT_FIELDS",
    "SCHEMA_VERSION",
    "WorkMarketEngine",
    "WorkMarketError",
    "append_event",
    "check_glob_overlap_portal",
    "compute_event_hash",
    "discover_native_binary",
    "dispatch_native_board_ship",
    "emit_work_market_telemetry",
    "normalize_glob_list",
    "normalize_head_sha",
    "read_events",
    "replay_events",
    "replay_log",
    "resolve_default_log_path",
    "run_board_ship_portal",
    "verify_chain",
    "verify_log_chain",
]
