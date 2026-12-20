#!/usr/bin/env python3
"""Meta-RSI organizational vitals and anti-dormancy detector.

Pure Python 3.10+ stdlib. Fully repo-agnostic: inspects only the supplied
``--repo-root`` and user-level configuration overlays. Never reads, logs, or
echoes ``JEV_API_KEY`` or any secret values.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

KNOWN_LIVE_HOOK_KEYS: frozenset[str] = frozenset(
    {
        "tool_output_filter",
        "post_tool_use_filter",
        "done_audit",
        "pr_risk",
        "merge_train_pr_gate",
        "watch",
        "watch_ingest",
        "routing_bandit",
    }
)

TERMINAL_WITNESS_STAGES: frozenset[str] = frozenset(
    {
        "independently_witnessed_effect",
        "witnessed",
        "witnessed_effect",
        "effect_witnessed",
        "terminal_success",
    }
)
_FAILURE_WITNESS_STAGES: frozenset[str] = frozenset(
    {"failure", "error", "timeout", "failed"}
)
_ATTEMPT_WITNESS_STAGES: frozenset[str] = frozenset(
    {"attempt", "cache_hit", "attempt_or_valid_cache_hit"}
)

HIGH_EFFORT_GEARS: frozenset[str] = frozenset(
    {
        "high",
        "overdrive",
        "full-effort",
        "full_effort",
    }
)

HEALTH_STATES: frozenset[str] = frozenset(
    {
        "disabled",
        "no_opportunity",
        "telemetry_unknown",
        "degraded",
        "healthy",
    }
)

HUMAN_INTERVENTION_LEDGER: tuple[dict[str, str], ...] = (
    {
        "id": "jev_dormancy_key_mismatch",
        "human_evidence": "Jev hooks stayed dormant because post_tool_use_filter was stripped or mismatched in config overlays.",
        "org_observable_source": "scripts/org_vitals.py:load_raw_jev_overlay + _check_config_keys + _check_jev_live",
        "detector_test": "tests/test_org_vitals_meta_rsi.py::test_config_key_alias_vs_typo_alarm",
    },
    {
        "id": "jev_tile_search_timeout_misattribution",
        "human_evidence": "Multi-tile timeout in jev_tile_search was misattributed as source=jev and triggered evict_to_graveyard.",
        "org_observable_source": "hooks/tool_output_spooled_filter.py coverage/failure_reasons receipt contract",
        "detector_test": "tests/test_tool_output_spooled_filter.py::test_p0a_total_timeout_never_jev_never_evicted",
    },
    {
        "id": "rsi_metrics_goodhart_done_json",
        "human_evidence": "cost_per_verified_slice could be gamed by emitting multiple DONE.json reports for a single logical completion.",
        "org_observable_source": "scripts/org_vitals.py:dedup_done_audit_receipts + hooks/post_tool_use.py done_audit_dedup.jsonl",
        "detector_test": "tests/test_org_vitals_meta_rsi.py::test_p0b_dedup_done_audit_receipts_and_post_tool_use_dedup",
    },
    {
        "id": "watch_wake_mode_serialized_rpc_stall",
        "human_evidence": "watch --wake-mode any blocked on serialized remote state RPCs instead of local bounded checks.",
        "org_observable_source": "scripts/org_vitals.py:reconcile_observer_events + fast_local_only bounded execution",
        "detector_test": "tests/test_org_vitals_meta_rsi.py::test_p0b_observer_mid_shift_silence_and_expiry",
    },
)

_FEAT_FIX_RE = re.compile(r"^(feat|fix)(\([^)]*\))?!?:", re.IGNORECASE)
_TOP_LEVEL_SECTIONS: tuple[str, ...] = (
    "jev",
    "gear_state",
    "github",
    "paths",
    "models",
    "proportional_effort",
    "gear_shifting",
    "jev_gates",
)
_GIT_TIMEOUT_SECONDS = 5.0
_SHOWCASE_STALE_THRESHOLD = 3
_ADVISORY_SEVERITY = "advisory"
_OBSERVER_EXPECTED_FILENAME = "observer_expected.jsonl"
_OBSERVER_WITNESSED_FILENAME = "observer_witnessed.jsonl"


def _deep_merge_dict(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``override`` into a copy of ``base`` without dropping siblings."""
    merged = dict(base)
    for key, value in override.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge_dict(existing, value)
        elif isinstance(value, Mapping):
            merged[key] = _deep_merge_dict({}, value)
        else:
            merged[key] = value
    return merged


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Read a JSON object from ``path``, returning ``None`` on missing/corrupt data."""
    try:
        if not path.is_file():
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _read_jsonl_objects(path: Path) -> list[dict[str, Any]]:
    """Read valid JSON object lines from a JSONL file (missing/corrupt lines ignored)."""
    records: list[dict[str, Any]] = []
    try:
        if not path.is_file():
            return records
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    item = json.loads(stripped)
                except (ValueError, TypeError):
                    continue
                if isinstance(item, dict):
                    records.append(item)
    except OSError:
        return []
    return records


def _normalize_traffic_bucket(source: Any) -> str:
    """Map an event source label into one of ``synthetic_canary``, ``cache_hit``, ``organic``."""
    raw = str(source or "organic").strip().lower()
    if raw in {"synthetic_canary", "canary", "synthetic"}:
        return "synthetic_canary"
    if raw in {"cache_hit", "cache"}:
        return "cache_hit"
    return "organic"


def _empty_causal_chain() -> dict[str, int]:
    return {
        "eligible": 0,
        "attempt_or_valid_cache_hit": 0,
        "valid_response": 0,
        "consumer_decision": 0,
        "independently_witnessed_effect": 0,
    }


def _empty_traffic_counts() -> dict[str, int]:
    return {
        "synthetic_canary": 0,
        "cache_hit": 0,
        "organic": 0,
    }


def _observer_key(record: Mapping[str, Any]) -> tuple[str, int, str]:
    """Return canonical ``(event_id, revision, deadline)`` tuple key."""
    event_id = str(record.get("event_id", ""))
    rev_raw = record.get("revision", 1)
    if isinstance(rev_raw, bool) or not isinstance(rev_raw, (int, float)):
        revision = 1
    else:
        revision = int(rev_raw)
    deadline_raw = record.get("deadline")
    if deadline_raw is None:
        deadline_raw = record.get("deadline_ts")
    if deadline_raw is None:
        deadline_raw = record.get("deadline_s")
    if isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
        deadline = f"{float(deadline_raw):.6f}"
    else:
        deadline = str(deadline_raw or "")
    return (event_id, revision, deadline)


def record_eligible_event(
    event_id: str,
    *,
    revision: int = 1,
    deadline_s: float = 60.0,
    ops_dir: Path | str | None = None,
    source: str = "organic",
    now_ts: float | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record an eligible upstream event in ``.ops/observer_expected.jsonl``."""
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (Path.cwd() / ".ops")
    ts = float(now_ts) if now_ts is not None else time.time()
    deadline_val = float(deadline_s)
    deadline_ts = ts + deadline_val
    bucket = _normalize_traffic_bucket(source)

    entry: dict[str, Any] = {
        "event_id": str(event_id),
        "revision": int(revision),
        "deadline_s": deadline_val,
        "deadline": round(deadline_ts, 6),
        "recorded_at": ts,
        "observer_heartbeat_ts": ts,
        "source": bucket,
    }
    if metadata is not None:
        entry["metadata"] = dict(metadata)

    target_ops.mkdir(parents=True, exist_ok=True)
    expected_path = target_ops / _OBSERVER_EXPECTED_FILENAME
    with expected_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def record_witnessed_event(
    event_id: str,
    *,
    revision: int = 1,
    stage: str = "independently_witnessed_effect",
    deadline: float | str | None = None,
    ops_dir: Path | str | None = None,
    source: str = "organic",
    now_ts: float | None = None,
    effect_witnessed: bool | None = None,
    valid_response: bool | None = None,
    consumer_decision: bool | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Record a witnessed observer event in ``.ops/observer_witnessed.jsonl`` (fail-open)."""
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (Path.cwd() / ".ops")
    ts = float(now_ts) if now_ts is not None else time.time()
    bucket = _normalize_traffic_bucket(source)

    entry: dict[str, Any] = {
        "event_id": str(event_id),
        "revision": int(revision),
        "stage": str(stage),
        "recorded_at": ts,
        "source": bucket,
    }
    if deadline is not None:
        entry["deadline"] = round(float(deadline), 6) if isinstance(deadline, (int, float)) and not isinstance(deadline, bool) else deadline
    if effect_witnessed is not None:
        entry["effect_witnessed"] = bool(effect_witnessed)
    if valid_response is not None:
        entry["valid_response"] = bool(valid_response)
    if consumer_decision is not None:
        entry["consumer_decision"] = bool(consumer_decision)
    if metadata is not None:
        entry["metadata"] = dict(metadata)

    try:
        target_ops.mkdir(parents=True, exist_ok=True)
        witnessed_path = target_ops / _OBSERVER_WITNESSED_FILENAME
        with witnessed_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
    except OSError:
        pass
    return entry


def reconcile_observer_events(
    *,
    ops_dir: Path | str | None = None,
    now_ts: float | None = None,
    observer_heartbeat_ts: float | None = None,
    max_observer_staleness_s: float = 300.0,
) -> dict[str, Any]:
    """Reconcile expected vs witnessed observer events and classify health state."""
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (Path.cwd() / ".ops")
    now = float(now_ts) if now_ts is not None else time.time()
    max_staleness = float(max_observer_staleness_s)

    expected_path = target_ops / _OBSERVER_EXPECTED_FILENAME
    witnessed_path = target_ops / _OBSERVER_WITNESSED_FILENAME

    expected_records = _read_jsonl_objects(expected_path)
    witnessed_records = _read_jsonl_objects(witnessed_path)

    causal_chain = _empty_causal_chain()
    traffic_counts = _empty_traffic_counts()

    # Check explicit heartbeat staleness first.
    explicit_hb_stale = (
        observer_heartbeat_ts is not None
        and (now - float(observer_heartbeat_ts)) > max_staleness
    )

    if not expected_records:
        if explicit_hb_stale:
            return {
                "health_state": "telemetry_unknown",
                "observer_stale": True,
                "expected_count": 0,
                "witnessed_count": 0,
                "missed_count": 0,
                "pending_count": 0,
                "missed_events": [],
                "causal_chain": causal_chain,
                "traffic_counts": traffic_counts,
            }
        return {
            "health_state": "no_opportunity",
            "observer_stale": False,
            "expected_count": 0,
            "witnessed_count": 0,
            "missed_count": 0,
            "pending_count": 0,
            "missed_events": [],
            "causal_chain": causal_chain,
            "traffic_counts": traffic_counts,
        }

    # Deduplicate expected events by (event_id, revision, deadline).
    expected_by_key: dict[tuple[str, int, str], dict[str, Any]] = {}
    missing_observer_meta = False
    latest_meta_ts: float | None = None

    for rec in expected_records:
        key = _observer_key(rec)
        expected_by_key[key] = rec
        rec_ts = rec.get("observer_heartbeat_ts", rec.get("recorded_at"))
        if isinstance(rec_ts, bool) or not isinstance(rec_ts, (int, float)):
            missing_observer_meta = True
        else:
            val = float(rec_ts)
            if latest_meta_ts is None or val > latest_meta_ts:
                latest_meta_ts = val

    # Index ALL witnessed records by exact key and fallback (event_id, revision)
    # so a later non-terminal attempt/failure never shadows a terminal witness.
    witnessed_by_key: dict[tuple[str, int, str], list[dict[str, Any]]] = {}
    witnessed_by_pair: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for rec in witnessed_records:
        key = _observer_key(rec)
        if rec.get("deadline") is not None or rec.get("deadline_ts") is not None:
            witnessed_by_key.setdefault(key, []).append(rec)
        else:
            witnessed_by_pair.setdefault((key[0], key[1]), []).append(rec)

    matched_count = 0
    missed_events: list[dict[str, Any]] = []
    pending_count = 0

    for key, exp in expected_by_key.items():
        bucket = _normalize_traffic_bucket(exp.get("source"))
        traffic_counts[bucket] += 1

        matched_wits = list(witnessed_by_key.get(key, ())) + list(
            witnessed_by_pair.get((key[0], key[1]), ())
        )

        if matched_wits:
            has_terminal = False
            has_attempt = False
            has_valid_resp = False
            has_consumer_dec = False

            for wit in matched_wits:
                raw_stage = wit.get("stage")
                stage = str(raw_stage).strip().lower() if raw_stage is not None else ""
                is_terminal = (wit.get("effect_witnessed") is not False) and (
                    stage in TERMINAL_WITNESS_STAGES or wit.get("effect_witnessed") is True
                )
                if is_terminal:
                    has_terminal = True
                    has_attempt = True
                    has_valid_resp = True
                    has_consumer_dec = True
                    continue

                if (
                    stage in (_ATTEMPT_WITNESS_STAGES | {"valid_response", "consumer_decision"})
                    or wit.get("attempted") is True
                    or wit.get("cache_hit") is True
                    or wit.get("valid_response") is True
                    or wit.get("consumer_decision") is True
                ):
                    has_attempt = True
                if stage not in _FAILURE_WITNESS_STAGES:
                    if stage in {"valid_response", "consumer_decision"} or wit.get("valid_response") is True:
                        has_valid_resp = True
                    if stage == "consumer_decision" or wit.get("consumer_decision") is True:
                        has_consumer_dec = True

            if has_attempt:
                causal_chain["attempt_or_valid_cache_hit"] += 1
            if has_valid_resp:
                causal_chain["valid_response"] += 1
            if has_consumer_dec:
                causal_chain["consumer_decision"] += 1
            if has_terminal:
                matched_count += 1
                causal_chain["independently_witnessed_effect"] += 1
                continue

        deadline_raw = exp.get("deadline", exp.get("deadline_ts"))
        if isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
            deadline_ts = float(deadline_raw)
        else:
            rec_ts = exp.get("recorded_at")
            ds_raw = exp.get("deadline_s", 60.0)
            base_ts = float(rec_ts) if isinstance(rec_ts, (int, float)) and not isinstance(rec_ts, bool) else now
            ds = float(ds_raw) if isinstance(ds_raw, (int, float)) and not isinstance(ds_raw, bool) else 60.0
            deadline_ts = base_ts + ds

        if now > deadline_ts:
            missed_events.append(
                {
                    "event_id": key[0],
                    "revision": key[1],
                    "deadline": deadline_ts,
                    "source": bucket,
                }
            )
        else:
            pending_count += 1

    causal_chain["eligible"] = len(expected_by_key)

    # Determine whether the observer itself is stale / unknown.
    if observer_heartbeat_ts is not None:
        observer_stale = (now - float(observer_heartbeat_ts)) > max_staleness
    elif missing_observer_meta or latest_meta_ts is None:
        observer_stale = True
    else:
        observer_stale = (now - latest_meta_ts) > max_staleness

    if observer_stale:
        health_state = "telemetry_unknown"
    elif missed_events:
        health_state = "degraded"
    elif matched_count > 0 and pending_count == 0:
        health_state = "healthy"
    else:
        health_state = "no_opportunity"

    return {
        "health_state": health_state,
        "observer_stale": observer_stale,
        "expected_count": len(expected_by_key),
        "witnessed_count": matched_count,
        "missed_count": len(missed_events),
        "pending_count": pending_count,
        "missed_events": missed_events,
        "causal_chain": causal_chain,
        "traffic_counts": traffic_counts,
    }


def dedup_done_audit_receipts(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate done-audit receipts by ``(logical_completion, scope, rubric)``."""
    seen: set[tuple[str, str, str]] = set()
    result: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        logical_completion = str(
            rec.get("logical_completion")
            or rec.get("issue")
            or rec.get("slot")
            or rec.get("event_id")
            or ""
        )
        scope = str(rec.get("scope") or rec.get("level") or "default")
        rubric = str(rec.get("rubric") or rec.get("rubric_version") or "default")
        key = (logical_completion, scope, rubric)
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(rec))
    return result


def _config_candidate_paths(
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
) -> list[Path]:
    """Return config paths in increasing precedence order (aligned with ``config_loader``)."""
    if config_path is not None:
        return [Path(config_path).expanduser()]
    home = Path.home()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        paths = [Path(user_env).expanduser()]
    else:
        paths = [
            home / ".config" / "fractalpus" / "config.json",
            home / ".fractalpus" / "config.json",
        ]
    paths.extend(
        [
            root / ".ops" / "ORG_CONFIG.json",
            root / ".ops" / "fractalpus.json",
            root / ".ops" / "fractalpus.local.json",
        ]
    )
    explicit_env = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_env:
        paths.append(Path(explicit_env).expanduser())
    return paths


def load_raw_jev_overlay(
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load and deep-merge raw JSON config overlays without stripping unknown keys.

    If ``config_path`` is provided, only that file is read. Otherwise reads user
    config (``FRACTALPUS_USER_CONFIG`` or ``~/.config/fractalpus/config.json`` +
    ``~/.fractalpus/config.json``), repo overlays (``ORG_CONFIG.json``,
    ``fractalpus.json``, ``fractalpus.local.json``), and ``FRACTALPUS_CONFIG``
    in increasing precedence order.
    """
    merged: dict[str, Any] = {section: {} for section in _TOP_LEVEL_SECTIONS}
    sources: list[str] = []

    for path in _config_candidate_paths(repo_root=repo_root, config_path=config_path):
        data = _read_json_object(path)
        if data is None:
            continue
        sources.append(str(path))
        for section in _TOP_LEVEL_SECTIONS:
            value = data.get(section)
            if isinstance(value, dict):
                merged[section] = _deep_merge_dict(merged[section], value)

    merged["sources"] = sources
    return merged


def _resolve_active_gear(gear_state: Mapping[str, Any]) -> str:
    """Resolve normalized lowercase active gear string (default ``'cruise'``)."""
    for key in ("active_gear", "current", "default"):
        val = gear_state.get(key)
        if isinstance(val, str):
            normalized = val.strip().lower()
            if normalized:
                return normalized
    return "cruise"


def _count_non_empty_lines(path: Path) -> int:
    """Count non-empty, non-whitespace lines in a text file."""
    count = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.strip():
                    count += 1
    except OSError:
        return 0
    return count


_RECEIPT_TS_FIELDS: tuple[str, ...] = (
    "ts",
    "timestamp",
    "recorded_at",
    "completed_utc",
    "created_utc",
    "time",
)
_MANUAL_ROUTING_EVENTS: frozenset[str] = frozenset(
    {"gear_shift", "config_change", "manual_gear_shift", "gear_set"}
)
_INVALID_JEV_STATUSES: frozenset[str] = frozenset(
    {
        "manual",
        "dry_run",
        "dry-run",
        "skipped",
        "dedup_skipped",
        "unavailable",
        "offline",
        "offline_deterministic",
        "error",
        "failed",
        "timeout",
    }
)
_INVALID_JEV_SOURCES: frozenset[str] = frozenset(
    {
        "offline_deterministic",
        "offline",
        "dry_run",
        "unavailable",
        "error",
        "failed",
        "skipped",
        "manual",
    }
)
_VALID_JEV_STATUSES: frozenset[str] = frozenset(
    {"ok", "pass", "passed", "success", "completed", "live", "jev_ok"}
)
_VALID_DONE_AUDIT_STATUSES: frozenset[str] = frozenset(
    {"ok", "pass", "passed", "completed", "success"}
)
_INVALID_ASTRA_STATUSES: frozenset[str] = frozenset(
    {
        "skipped",
        "dry_run",
        "dry-run",
        "error",
        "unavailable",
        "failed",
        "timeout",
        "disabled",
        "pending",
        "running",
        "not_run",
        "none",
    }
)
_INVALID_ASTRA_VERDICTS: frozenset[str] = frozenset(
    {
        "skipped",
        "dry_run",
        "dry-run",
        "error",
        "unavailable",
        "failed",
        "timeout",
        "disabled",
        "not_run",
    }
)
_VALID_ASTRA_VERDICTS: frozenset[str] = frozenset(
    {"pass", "passed", "ok", "approved", "clean", "block", "changes_requested"}
)


def _is_receipt_recent(
    rec: Mapping[str, Any],
    *,
    now_ts: float | None = None,
    max_age_s: float | None = None,
) -> bool:
    """Return True if ``rec`` has no timestamp field or its timestamp is within ``max_age_s``."""
    raw_ts: Any = None
    has_ts = False
    for field in _RECEIPT_TS_FIELDS:
        if field in rec and rec.get(field) is not None:
            raw_ts = rec.get(field)
            has_ts = True
            break
    if not has_ts or max_age_s is None:
        return True

    parsed_ts: float | None = None
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        parsed_ts = float(raw_ts)
    elif isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            return False
        try:
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            parsed_ts = dt.timestamp()
        except ValueError:
            try:
                parsed_ts = float(text)
            except ValueError:
                return False
    else:
        return False

    now = float(now_ts) if now_ts is not None else time.time()
    return (now - parsed_ts) <= float(max_age_s)


def _is_valid_jev_routing_row(
    rec: Mapping[str, Any],
    *,
    now_ts: float,
    max_age_s: float,
) -> bool:
    """Return True only when a routing/Jev JSONL row represents real recent live Jev traffic."""
    if not _is_receipt_recent(rec, now_ts=now_ts, max_age_s=max_age_s):
        return False
    event = str(rec.get("event") or rec.get("type") or rec.get("action") or "").strip().lower()
    if event in _MANUAL_ROUTING_EVENTS:
        return False
    if rec.get("dry_run") is True or rec.get("skipped") is True or rec.get("offline") is True:
        return False
    status = str(rec.get("jev_status") or rec.get("status") or "").strip().lower()
    if status in _INVALID_JEV_STATUSES:
        return False
    source = str(rec.get("source") or "").strip().lower()
    if source in _INVALID_JEV_SOURCES:
        return False
    return (
        source == "jev"
        or rec.get("llm_used") is True
        or rec.get("live") is True
        or status in _VALID_JEV_STATUSES
    )


def _count_jev_live_receipts(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
    max_age_s: float = 86400.0,
) -> int:
    """Count validated, recent local Jev live traffic receipts under ``.ops``."""
    if not ops_dir.is_dir():
        return 0

    now = float(now_ts) if now_ts is not None else time.time()
    total = 0

    routing_ledger = ops_dir / "routing_ledger.jsonl"
    if routing_ledger.is_file():
        for rec in _read_jsonl_objects(routing_ledger):
            if _is_valid_jev_routing_row(rec, now_ts=now, max_age_s=max_age_s):
                total += 1

    try:
        for path in ops_dir.glob("jev_*.jsonl"):
            if path.is_file():
                for rec in _read_jsonl_objects(path):
                    if _is_valid_jev_routing_row(rec, now_ts=now, max_age_s=max_age_s):
                        total += 1
    except OSError:
        pass

    done_audit_dedup = ops_dir / "done_audit_dedup.jsonl"
    if done_audit_dedup.is_file():
        for rec in _read_jsonl_objects(done_audit_dedup):
            if not _is_receipt_recent(rec, now_ts=now, max_age_s=max_age_s):
                continue
            status = str(rec.get("status") or "").strip().lower()
            if status in _VALID_DONE_AUDIT_STATUSES:
                total += 1

    return total


def _check_config_keys(jev_cfg: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Validate keys under ``jev.live_hooks`` against ``KNOWN_LIVE_HOOK_KEYS``."""
    raw_hooks = jev_cfg.get("live_hooks")
    if not isinstance(raw_hooks, Mapping):
        return {"status": "ok", "unknown_keys": [], "known_keys": []}, []

    unknown_keys: list[str] = []
    known_keys: list[str] = []
    alarms: list[dict[str, str]] = []

    for key in sorted(str(k) for k in raw_hooks.keys()):
        if key in KNOWN_LIVE_HOOK_KEYS:
            known_keys.append(key)
        else:
            unknown_keys.append(key)
            alarms.append(
                {
                    "code": "CONFIG_KEY_TYPO",
                    "severity": "warning",
                    "detail": f"Unknown jev.live_hooks key '{key}' (possible typo or unsupported alias).",
                }
            )

    status = "alarm" if unknown_keys else "ok"
    return {"status": status, "unknown_keys": unknown_keys, "known_keys": known_keys}, alarms


def _check_jev_live(
    ops_dir: Path,
    jev_cfg: Mapping[str, Any],
    active_gear: str,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check whether enabled Jev engines have recorded any local live traffic."""
    enabled_hooks: list[str] = []
    raw_hooks = jev_cfg.get("live_hooks")
    if isinstance(raw_hooks, Mapping):
        enabled_hooks = sorted(str(k) for k, v in raw_hooks.items() if v is True)

    explicitly_disabled = jev_cfg.get("enabled") is False
    required = (not explicitly_disabled) and (
        active_gear in HIGH_EFFORT_GEARS or bool(enabled_hooks)
    )

    if not required:
        return (
            {
                "status": "ok",
                "active_gear": active_gear,
                "required": False,
                "enabled_hooks": enabled_hooks,
                "receipt_count": 0,
            },
            [],
        )

    receipt_count = _count_jev_live_receipts(ops_dir)
    if receipt_count == 0:
        hooks_summary = ", ".join(enabled_hooks) if enabled_hooks else "none"
        alarm = {
            "code": "SUBSYSTEM_DORMANT",
            "severity": "alarm",
            "detail": (
                f"Zero local Jev live receipts found under .ops while active "
                f"(gear={active_gear}, enabled_hooks=[{hooks_summary}])."
            ),
        }
        return (
            {
                "status": "alarm",
                "active_gear": active_gear,
                "required": True,
                "enabled_hooks": enabled_hooks,
                "receipt_count": 0,
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "active_gear": active_gear,
            "required": True,
            "enabled_hooks": enabled_hooks,
            "receipt_count": receipt_count,
        },
        [],
    )


def _run_git(args: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only git command, returning ``None`` if git is unavailable or times out."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _check_showcase_sync(
    root: Path,
    *,
    fast_local_only: bool,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check if README.md or assets/*.svg lag behind recent feat/fix commits."""
    if fast_local_only:
        return {"status": "skipped", "reason": "fast_local_only"}, []

    readme = root / "README.md"
    if not readme.is_file():
        return {"status": "skipped", "reason": "no_readme"}, []

    inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=root)
    if inside is None or inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        return {"status": "skipped", "reason": "not_git_repo"}, []

    pathspecs = ["README.md"]
    assets_dir = root / "assets"
    if assets_dir.is_dir():
        for svg in sorted(assets_dir.glob("*.svg")):
            if svg.is_file():
                try:
                    pathspecs.append(svg.relative_to(root).as_posix())
                except ValueError:
                    continue

    base_proc = _run_git(["log", "-n", "1", "--format=%H", "--", *pathspecs], cwd=root)
    if base_proc is None or base_proc.returncode != 0:
        return {"status": "skipped", "reason": "git_log_unavailable"}, []

    base_sha = base_proc.stdout.strip()
    if not base_sha:
        return {"status": "skipped", "reason": "no_showcase_history"}, []

    commits_proc = _run_git(["log", "--format=%s", f"{base_sha}..HEAD"], cwd=root)
    if commits_proc is None or commits_proc.returncode != 0:
        return {"status": "skipped", "reason": "git_log_unavailable"}, []

    feat_fix_count = sum(
        1
        for line in commits_proc.stdout.splitlines()
        if _FEAT_FIX_RE.match(line.strip())
    )

    if feat_fix_count >= _SHOWCASE_STALE_THRESHOLD:
        alarm = {
            "code": "SHOWCASE_STALE",
            "severity": _ADVISORY_SEVERITY,
            "detail": (
                f"{feat_fix_count} feat/fix commit(s) landed since README.md "
                f"or assets/*.svg was last updated."
            ),
        }
        return (
            {
                "status": "advisory",
                "feat_fix_commits_since_update": feat_fix_count,
                "base_commit": base_sha[:12],
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "feat_fix_commits_since_update": feat_fix_count,
            "base_commit": base_sha[:12],
        },
        [],
    )


def _check_backlog_queue(
    ops_dir: Path,
    github_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check cached local backlog state without blocking on network calls."""
    repo = github_cfg.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return {"status": "skipped", "reason": "no_github_repo"}, []

    cache_path: Path | None = None
    cache_data: dict[str, Any] | None = None
    for candidate_name in ("board_cache.json", "backlog_state.json"):
        candidate = ops_dir / candidate_name
        data = _read_json_object(candidate)
        if data is not None:
            cache_path = candidate
            cache_data = data
            break

    if cache_path is None or cache_data is None:
        return {"status": "skipped", "reason": "no_local_cache"}, []

    ready_raw = cache_data.get("ready_count")
    if isinstance(ready_raw, bool) or not isinstance(ready_raw, (int, float)):
        return {"status": "skipped", "reason": "no_ready_count"}, []
    ready_count = int(ready_raw)

    min_raw = cache_data.get("min_ready", github_cfg.get("min_ready", 1))
    if isinstance(min_raw, bool) or not isinstance(min_raw, (int, float)):
        min_ready = 1
    else:
        min_ready = int(min_raw)

    if ready_count < min_ready:
        alarm = {
            "code": "BACKLOG_STARVED",
            "severity": _ADVISORY_SEVERITY,
            "detail": (
                f"Local backlog cache ({cache_path.name}) reports ready_count="
                f"{ready_count} < min_ready={min_ready}."
            ),
        }
        return (
            {
                "status": "advisory",
                "ready_count": ready_count,
                "min_ready": min_ready,
                "source": cache_path.name,
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "ready_count": ready_count,
            "min_ready": min_ready,
            "source": cache_path.name,
        },
        [],
    )


def _is_valid_astra_receipt_obj(
    data: Mapping[str, Any],
    *,
    now_ts: float,
    max_age_s: float,
) -> bool:
    """Return True only when an Astra receipt represents an actual recent executed audit."""
    if not data or not _is_receipt_recent(data, now_ts=now_ts, max_age_s=max_age_s):
        return False
    if (
        data.get("dry_run") is True
        or data.get("skipped") is True
        or data.get("stubbed") is True
        or data.get("enabled") is False
    ):
        return False

    status = str(data.get("status") or "").strip().lower()
    if status and status in _INVALID_ASTRA_STATUSES:
        return False
    verdict = str(data.get("verdict") or "").strip().lower()
    if verdict and verdict in _INVALID_ASTRA_VERDICTS:
        return False

    passes_used = data.get("passes_used")
    has_positive_passes = (
        isinstance(passes_used, int) and not isinstance(passes_used, bool) and passes_used > 0
    )
    return (
        status in _VALID_DONE_AUDIT_STATUSES
        or verdict in _VALID_ASTRA_VERDICTS
        or has_positive_passes
    )


_ASTRA_SCAN_MAX_DEPTH = 4
_ASTRA_SCAN_MAX_DIRS = 200


def _collect_bounded_dirs(root: Path, *, max_depth: int = _ASTRA_SCAN_MAX_DEPTH, max_dirs: int = _ASTRA_SCAN_MAX_DIRS) -> list[Path]:
    """Return ``root`` and bounded nested subdirectories (newest-first breadth-first, fast)."""
    if not root.is_dir():
        return []
    from collections import deque

    result: list[Path] = []
    queue: deque[tuple[Path, int]] = deque([(root, 0)])
    seen: set[Path] = set()
    while queue and len(result) < max_dirs:
        current, depth = queue.popleft()
        try:
            resolved = current.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(current)
        if depth >= max_depth:
            continue
        children: list[Path] = []
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            children.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
        # Reverse-sort so ISO-timestamped run directories are scanned newest-first under the cap.
        children.sort(key=lambda p: p.name, reverse=True)
        for child in children:
            queue.append((child, depth + 1))
    return result


def _discover_sibling_ops_runs_dirs(ops_dir: Path) -> list[Path]:
    """Discover sibling ``*-ops/runs`` directories (including enclosing ``*-ops/runs`` for linked worktrees)."""
    repo_root = ops_dir.parent
    parent = repo_root.parent
    if not parent.is_dir() or parent == repo_root:
        return []
    found: list[Path] = []
    seen: set[Path] = set()

    def _add_if_dir(candidate: Path) -> None:
        if not candidate.is_dir():
            return
        try:
            resolved = candidate.resolve()
        except OSError:
            return
        if resolved not in seen:
            seen.add(resolved)
            found.append(candidate)

    search_parents: list[Path] = [parent]
    if parent.name == "worktrees" and parent.parent.is_dir() and parent.parent != parent:
        enclosing = parent.parent
        if enclosing.name.endswith("-ops"):
            _add_if_dir(enclosing / "runs")
        if enclosing.parent.is_dir() and enclosing.parent != enclosing:
            search_parents.append(enclosing.parent)

    for sp in search_parents:
        try:
            with os.scandir(sp) as it:
                for entry in it:
                    if not entry.name.endswith("-ops"):
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        _add_if_dir(Path(entry.path) / "runs")
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _count_astra_receipts(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
    max_age_s: float = 86400.0,
    extra_dirs: Sequence[Path | str] | None = None,
) -> int:
    """Count validated, recent local Astra audit receipts across ``.ops``, nested ``.ops/runs``, ``extra_dirs``, and sibling ``*-ops/runs``."""
    now = float(now_ts) if now_ts is not None else time.time()
    scan_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    def _add_tree(root: Path, *, max_depth: int) -> None:
        for d in _collect_bounded_dirs(root, max_depth=max_depth, max_dirs=_ASTRA_SCAN_MAX_DIRS):
            if len(seen_dirs) >= _ASTRA_SCAN_MAX_DIRS:
                return
            try:
                resolved = d.resolve()
            except OSError:
                continue
            if resolved not in seen_dirs:
                seen_dirs.add(resolved)
                scan_dirs.append(d)

    if ops_dir.is_dir():
        _add_tree(ops_dir, max_depth=0)
        runs_subdir = ops_dir / "runs"
        if runs_subdir.is_dir():
            _add_tree(runs_subdir, max_depth=_ASTRA_SCAN_MAX_DEPTH)

    if extra_dirs:
        for raw_dir in extra_dirs:
            if not raw_dir:
                continue
            p = Path(raw_dir).expanduser()
            if p.is_dir():
                _add_tree(p, max_depth=_ASTRA_SCAN_MAX_DEPTH)

    for sibling_runs in _discover_sibling_ops_runs_dirs(ops_dir):
        _add_tree(sibling_runs, max_depth=_ASTRA_SCAN_MAX_DEPTH)

    if not scan_dirs:
        return 0

    seen_files: set[Path] = set()
    count = 0

    for scan_dir in scan_dirs:
        try:
            for path in scan_dir.glob("astra_audit*.json"):
                if not path.is_file():
                    continue
                try:
                    resolved_file = path.resolve()
                except OSError:
                    continue
                if resolved_file in seen_files:
                    continue
                seen_files.add(resolved_file)
                data = _read_json_object(path)
                if data is not None and _is_valid_astra_receipt_obj(data, now_ts=now, max_age_s=max_age_s):
                    count += 1
        except OSError:
            pass

        try:
            for path in scan_dir.glob("*astra*.jsonl"):
                if not path.is_file():
                    continue
                try:
                    resolved_file = path.resolve()
                except OSError:
                    continue
                if resolved_file in seen_files:
                    continue
                seen_files.add(resolved_file)
                for rec in _read_jsonl_objects(path):
                    if _is_valid_astra_receipt_obj(rec, now_ts=now, max_age_s=max_age_s):
                        count += 1
        except OSError:
            pass

        try:
            for path in scan_dir.glob("merge_train*.json"):
                if not path.is_file():
                    continue
                try:
                    resolved_file = path.resolve()
                except OSError:
                    continue
                if resolved_file in seen_files:
                    continue
                seen_files.add(resolved_file)
                data = _read_json_object(path)
                if data is not None:
                    res = data.get("astra_audit_result")
                    if isinstance(res, Mapping) and _is_valid_astra_receipt_obj(
                        res, now_ts=now, max_age_s=max_age_s
                    ):
                        count += 1
        except OSError:
            pass

    return count


def _resolve_proportional_effort_state(overlay: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(proportional_active, explicitly_non_proportional)`` from config overlay."""
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    models_cfg = overlay.get("models") if isinstance(overlay.get("models"), Mapping) else {}
    prop_cfg = overlay.get("proportional_effort")
    gear_shifting_cfg = overlay.get("gear_shifting")
    jev_gates_cfg = overlay.get("jev_gates")

    # Explicit opt-out takes precedence over heuristics.
    if gear_state.get("proportional_effort") is False:
        return False, True
    if isinstance(prop_cfg, bool) and prop_cfg is False:
        return False, True
    if isinstance(prop_cfg, Mapping) and prop_cfg.get("enabled") is False:
        return False, True
    if str(models_cfg.get("peer_sniper_effort") or "").strip().lower() == "fixed":
        return False, True

    # Positive signals that proportional --effort auto routing is active.
    if str(models_cfg.get("peer_sniper_effort") or "").strip().lower() == "auto":
        return True, False
    if gear_state.get("proportional_effort") is True or gear_state.get("auto_effort") is True:
        return True, False
    if str(gear_state.get("mode") or "").strip().lower() in {"auto", "proportional"}:
        return True, False
    if isinstance(prop_cfg, bool) and prop_cfg is True:
        return True, False
    if isinstance(prop_cfg, Mapping) and prop_cfg.get("enabled") is True:
        return True, False
    if isinstance(gear_shifting_cfg, Mapping) and (
        gear_shifting_cfg.get("enabled") is True
        or str(gear_shifting_cfg.get("mode") or "").strip().lower() in {"auto", "proportional"}
    ):
        return True, False
    if isinstance(jev_gates_cfg, Mapping) and (
        jev_gates_cfg.get("enabled") is True
        or str(jev_gates_cfg.get("effort") or jev_gates_cfg.get("mode") or "").strip().lower() == "auto"
    ):
        return True, False

    return False, False


def _is_ephemeral_worktree(repo_root: Path, ops_dir: Path) -> bool:
    """Return True for a linked git worktree (``.git`` file) with no local Astra history files."""
    if not (repo_root / ".git").is_file():
        return False
    if not ops_dir.is_dir():
        return True
    for pattern in ("astra_audit*.json", "*astra*.jsonl", "merge_train*.json"):
        try:
            if any(p.is_file() for p in ops_dir.glob(pattern)):
                return False
        except OSError:
            continue
    return True


def _resolve_extra_astra_dirs(overlay: Mapping[str, Any]) -> list[Path]:
    """Extract configured runtime ops directories (e.g. ``paths.ops_runtime_dir``)."""
    paths_cfg = overlay.get("paths")
    if not isinstance(paths_cfg, Mapping):
        return []
    raw = paths_cfg.get("ops_runtime_dir")
    if not isinstance(raw, str) or not raw.strip():
        return []
    runtime_dir = Path(raw.strip()).expanduser()
    extras: list[Path] = [runtime_dir]
    runs_sub = runtime_dir / "runs"
    if runs_sub.is_dir():
        extras.append(runs_sub)
    return extras


def _check_astra_coverage(
    ops_dir: Path,
    active_gear: str,
    *,
    extra_dirs: Sequence[Path | str] | None = None,
    proportional_effort: bool = False,
    explicitly_non_proportional: bool = False,
    ephemeral_worktree: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Require Astra audit receipts only when active gear is in ``HIGH_EFFORT_GEARS``."""
    if active_gear not in HIGH_EFFORT_GEARS:
        return (
            {
                "status": "ok",
                "active_gear": active_gear,
                "required": False,
                "receipt_count": 0,
                "proportional_effort": proportional_effort,
                "ephemeral_worktree": ephemeral_worktree,
            },
            [],
        )

    receipt_count = _count_astra_receipts(ops_dir, extra_dirs=extra_dirs)
    if receipt_count == 0:
        if (not explicitly_non_proportional) and (proportional_effort or ephemeral_worktree):
            reason = (
                "proportional --effort auto routing active"
                if proportional_effort
                else "clean ephemeral worktree without local Astra history"
            )
            alarm = {
                "code": "ASTRA_COVERAGE_ADVISORY",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"No recent Astra audit receipts found for high-effort gear '{active_gear}' "
                    f"({reason})."
                ),
            }
            return (
                {
                    "status": "advisory",
                    "active_gear": active_gear,
                    "required": False,
                    "receipt_count": 0,
                    "proportional_effort": proportional_effort,
                    "ephemeral_worktree": ephemeral_worktree,
                },
                [alarm],
            )
        alarm = {
            "code": "SUBSYSTEM_DORMANT",
            "severity": "alarm",
            "detail": f"No Astra audit receipts found for high-effort gear '{active_gear}'.",
        }
        return (
            {
                "status": "alarm",
                "active_gear": active_gear,
                "required": True,
                "receipt_count": 0,
                "proportional_effort": proportional_effort,
                "ephemeral_worktree": ephemeral_worktree,
            },
            [alarm],
        )

    return (
        {
            "status": "ok",
            "active_gear": active_gear,
            "required": True,
            "receipt_count": receipt_count,
            "proportional_effort": proportional_effort,
            "ephemeral_worktree": ephemeral_worktree,
        },
        [],
    )


def _check_compiled_code_guards(repo_root: Path) -> dict[str, Any]:
    """Query ``rsi_propose.get_compiled_guards_vitals`` with a safe fallback."""
    scripts_dir = str(Path(__file__).resolve().parent)
    added_path = False
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
        added_path = True
    try:
        import rsi_propose  # noqa: PLC0415

        getter = getattr(rsi_propose, "get_compiled_guards_vitals")
        result = getter(repo_root=repo_root)
        if isinstance(result, Mapping):
            out = dict(result)
            out.setdefault("status", "healthy")
            return out
        return {
            "status": "pending",
            "active_count": 0,
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
            "detail": "rsi_propose.get_compiled_guards_vitals returned non-mapping result.",
        }
    except (ImportError, AttributeError) as exc:
        return {
            "status": "pending",
            "active_count": 0,
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
            "detail": f"rsi_propose.get_compiled_guards_vitals unavailable ({type(exc).__name__}).",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "active_count": 0,
            "quarantined_count": 0,
            "expired_count": 0,
            "built_in_guards": [],
            "detail": f"rsi_propose.get_compiled_guards_vitals failed ({type(exc).__name__}: {exc}).",
        }
    finally:
        if added_path and scripts_dir in sys.path:
            try:
                sys.path.remove(scripts_dir)
            except ValueError:
                pass


def _derive_health_state(
    *,
    jev_cfg: Mapping[str, Any],
    jev_live_check: Mapping[str, Any],
    astra_check: Mapping[str, Any],
    config_keys_check: Mapping[str, Any],
    observer: Mapping[str, Any],
) -> str:
    """Derive a single canonical health state from ``HEALTH_STATES``."""
    obs_state = str(observer.get("health_state", "no_opportunity"))
    if obs_state == "telemetry_unknown":
        return "telemetry_unknown"
    if obs_state == "degraded":
        return "degraded"

    any_required = bool(jev_live_check.get("required")) or bool(astra_check.get("required"))
    if jev_cfg.get("enabled") is False and not any_required:
        return "disabled"

    if (
        jev_live_check.get("status") == "alarm"
        or astra_check.get("status") == "alarm"
        or config_keys_check.get("status") == "alarm"
    ):
        return "degraded"

    if jev_live_check.get("required") and int(jev_live_check.get("receipt_count", 0)) == 0:
        return "degraded"

    if not any_required:
        if obs_state == "healthy":
            return "healthy"
        return "disabled" if jev_cfg.get("enabled") is False else "no_opportunity"

    if obs_state == "healthy":
        return "healthy"
    if int(jev_live_check.get("receipt_count", 0)) > 0 or int(astra_check.get("receipt_count", 0)) > 0:
        return "healthy"
    return "no_opportunity"


def run_vitals(
    *,
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Run all Meta-RSI vitals checks and return a structured report dict."""
    t0 = time.perf_counter()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    ops_dir = root / ".ops"

    overlay = load_raw_jev_overlay(repo_root=root, config_path=config_path)
    jev_cfg = overlay.get("jev") if isinstance(overlay.get("jev"), Mapping) else {}
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    github_cfg = overlay.get("github") if isinstance(overlay.get("github"), Mapping) else {}

    active_gear = _resolve_active_gear(gear_state)

    alarms: list[dict[str, str]] = []

    config_keys_check, config_keys_alarms = _check_config_keys(jev_cfg)
    alarms.extend(config_keys_alarms)

    jev_live_check, jev_live_alarms = _check_jev_live(ops_dir, jev_cfg, active_gear)
    alarms.extend(jev_live_alarms)

    showcase_check, showcase_alarms = _check_showcase_sync(root, fast_local_only=fast_local_only)
    alarms.extend(showcase_alarms)

    backlog_check, backlog_alarms = _check_backlog_queue(ops_dir, github_cfg)
    alarms.extend(backlog_alarms)

    extra_astra_dirs = _resolve_extra_astra_dirs(overlay)
    proportional_active, explicitly_non_proportional = _resolve_proportional_effort_state(overlay)
    ephemeral_worktree = _is_ephemeral_worktree(root, ops_dir)
    astra_check, astra_alarms = _check_astra_coverage(
        ops_dir,
        active_gear,
        extra_dirs=extra_astra_dirs,
        proportional_effort=proportional_active,
        explicitly_non_proportional=explicitly_non_proportional,
        ephemeral_worktree=ephemeral_worktree,
    )
    alarms.extend(astra_alarms)

    compiled_guards_check = _check_compiled_code_guards(root)

    observer = reconcile_observer_events(ops_dir=ops_dir)
    if observer["health_state"] == "degraded" and observer["missed_count"] > 0:
        alarms.append(
            {
                "code": "OBSERVER_MISSED_EVENT",
                "severity": "alarm",
                "detail": (
                    f"{observer['missed_count']} expected observer event(s) passed deadline "
                    f"without independent witness."
                ),
            }
        )
    elif observer["health_state"] == "telemetry_unknown":
        alarms.append(
            {
                "code": "TELEMETRY_UNKNOWN",
                "severity": "warning",
                "detail": "Upstream observer heartbeat is missing or stale; telemetry state unknown.",
            }
        )

    health_state = _derive_health_state(
        jev_cfg=jev_cfg,
        jev_live_check=jev_live_check,
        astra_check=astra_check,
        config_keys_check=config_keys_check,
        observer=observer,
    )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "status": "alarm" if alarms else "ok",
        "health_state": health_state,
        "alarms": alarms,
        "checks": {
            "jev_live": jev_live_check,
            "config_keys": config_keys_check,
            "showcase_sync": showcase_check,
            "backlog_queue": backlog_check,
            "astra_coverage": astra_check,
            "compiled_code_guards": compiled_guards_check,
        },
        "causal_chain": observer["causal_chain"],
        "traffic_counts": observer["traffic_counts"],
        "observer": observer,
        "intervention_ledger_count": len(HUMAN_INTERVENTION_LEDGER),
        "elapsed_ms": elapsed_ms,
    }


def _has_failing_alarm(alarms: Any, *, strict_advisory: bool = False) -> bool:
    """Return True if ``alarms`` contains a gate-failing entry."""
    if not isinstance(alarms, list):
        return False
    for item in alarms:
        if not isinstance(item, Mapping):
            continue
        severity = str(item.get("severity", "warning")).strip().lower()
        if strict_advisory or severity != _ADVISORY_SEVERITY:
            return True
    return False


def format_vitals_banner(report: Mapping[str, Any]) -> str:
    """Render a compact ``[META-RSI VITALS]`` banner, or ``''`` when there are no alarms."""
    alarms = report.get("alarms")
    if not isinstance(alarms, list) or not alarms:
        return ""

    lines = ["[META-RSI VITALS]"]
    for item in alarms:
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("code", "ALARM"))
        severity = str(item.get("severity", "warning")).upper()
        detail = str(item.get("detail", "")).strip()
        lines.append(f"- [{severity}] {code}: {detail}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="org_vitals.py",
        description="Meta-RSI organizational vitals and anti-dormancy checker.",
    )
    parser.add_argument(
        "--assert-live",
        action="store_true",
        help="Exit 1 if any non-advisory vitals alarm is present.",
    )
    parser.add_argument(
        "--strict-advisory",
        action="store_true",
        help="With --assert-live, also treat advisory findings as failures.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit the full structured JSON report to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Target repository root to inspect (defaults to cwd).",
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help="Explicit JSON config file path (overrides default overlay search).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Exit codes: 0 ok/inspection, 1 --assert-live alarm, 2 invalid args."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    report = run_vitals(
        repo_root=args.repo_root,
        config_path=args.config_path,
        fast_local_only=False,
    )

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        banner = format_vitals_banner(report)
        if banner:
            print(banner)
        else:
            print("META-RSI VITALS: OK (no alarms)")

    if args.assert_live and _has_failing_alarm(
        report.get("alarms"),
        strict_advisory=bool(args.strict_advisory),
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
