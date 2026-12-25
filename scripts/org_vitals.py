#!/usr/bin/env python3
"""Meta-RSI organizational vitals and anti-dormancy detector.

Pure Python 3.10+ stdlib. Fully repo-agnostic: inspects only the supplied
``--repo-root`` and user-level configuration overlays. Never reads, logs, or
echoes ``JEV_API_KEY`` or any secret values.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
    spec = importlib.util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter", base_dir=Path(__file__).resolve().parent
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, *, stream: Any = None, **_kwargs: Any) -> None:
                (stream or sys.stdout).write(
                    json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
                )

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
        "route_model",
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
    {
        "id": "serial_coordinator_churn_and_waterfall_blindness",
        "human_evidence": "RSI and vitals missed serial coordinator churn, hollow 1->1->1 telephone chains, sequential launch waterfalls, and L3 solo builders.",
        "org_observable_source": "scripts/org_vitals.py:check_topology_parallelism + _check_topology_parallelism + run_vitals",
        "detector_test": "tests/test_rsi_antiserial_self_awareness.py::test_vitals_flags_serial_coordinator_churn_and_hollow_chain",
    },
)

_FEAT_FIX_RE = re.compile(r"^(feat|fix)(\([^)]*\))?!?:", re.IGNORECASE)
_TOP_LEVEL_SECTIONS: tuple[str, ...] = (
    "jev",
    "cul",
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
OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED = 100
BOARD_AUDIT_CACHE_SCHEMA = "board_audit_cache.v1"
BOARD_AUDIT_CACHE_RELPATH = Path(".ops") / "board_audit_cache.json"

ALARM_REMEDIATION_HINTS: dict[str, str] = {
    "HOLLOW_TELEPHONE_CHAIN": (
        "Collapse the 1->1->1 chain: use `fractalpus bus launch-sniper` for <4-file work "
        "or fan out >=2 disjoint children/leaf subagents at the terminal coordinator."
    ),
    "COORDINATOR_SERIAL_CHURN": (
        "Delegate execution via `fractalpus bus launch --manifest <MANIFEST.json>` "
        "and keep coordinators under 30 steps/wave."
    ),
    "SERIAL_WATERFALL_WAVE": (
        "Launch disjoint lanes concurrently in one manifest batch instead of sequentially "
        "and stream-merge green PRs."
    ),
    "L3_SOLO_BUILDER": (
        "Delegate atomic leaf slices (impl/test/docs/verifier) inside L3 via `invoke_subagent` "
        "or `/swarm` and record `l3_subagents_count >= 1` in DONE.json."
    ),
    "CONFIG_KEY_TYPO": (
        "Rename or remove the unknown key in `.ops/fractalpus.json` or user config overlay "
        "so it matches `KNOWN_LIVE_HOOK_KEYS`."
    ),
    "SUBSYSTEM_DORMANT": (
        "Enable the subsystem in config and verify recent live receipts under `.ops/`."
    ),
    "EXPIRED_CONSTRAINT": (
        "Review and renew or remove the expired constraint in `fractalpus.config.json` / `.ops/fractalpus.json`."
    ),
    "SUPERSEDED_CONSTRAINT": (
        "Remove or archive the superseded constraint in `fractalpus.config.json` / `.ops/fractalpus.json`."
    ),
    "SHOWCASE_STALE": (
        "Refresh the showcase/docs summary to reflect the latest merged `feat:`/`fix:` commits."
    ),
    "BACKLOG_STARVED": (
        "Seed ready creative `feature` tickets for peer/local queues via `fractalpus board`."
    ),
    "ASTRA_COVERAGE_ADVISORY": (
        "Run a scoped peer sniper pass (`scripts/invoke_astra_portable.py`) on high-risk PRs "
        "and persist the receipt under `.ops/`."
    ),
    "CUL_ALL_ABSTAINED": (
        "Inspect CUL preconditions/policy thresholds and verify an owned target window is visible."
    ),
    "CUL_NO_LIVE_SUCCESS": (
        "Check recent CUL outcome logs under `.ops/` for action errors and rerun the live probe."
    ),
    "PLUGIN_VERSION_DRIFT": (
        "Sync the installed Fractalpus plugin with the repo version using `fractalpus upgrade`."
    ),
    "COMPOUNDING_HOOKS_UNWIRED": (
        "Wire the missing hook entries in the plugin/repo hook config and rerun `org_vitals.py`."
    ),
    "BORAX_P0_STUB_DETECTED": (
        "Replace placeholder stubs in production code with real implementations or explicit errors."
    ),
    "ORGAN_ACTIVATION_FAILED": (
        "Run `python -m fractalpus.organ_activation_audit --strict --json` to inspect failing "
        "organs (SHADOW_ONLY/FLAG_GATED/BYPASSED/HALF_WIRED) and restore active default wiring."
    ),
    "ORGAN_DORMANT": (
        "Exercise the dormant organ through its default live path or inspect `.ops/` receipts "
        "to confirm recent runtime execution."
    ),
    "REGISTRY_WORKTREE_HYGIENE": (
        "Prune stale registry entries and remove orphaned worktrees with `git worktree remove`."
    ),
    "OBSERVER_MISSED_EVENT": (
        "Inspect `.ops/observer_expected.jsonl` vs `.ops/observer_witnessed.jsonl` and restore "
        "the missing witness path."
    ),
    "TELEMETRY_UNKNOWN": (
        "Verify the upstream observer heartbeat is running and writing recent timestamps to `.ops/`."
    ),
    "BOARD_STALE_IN_PROGRESS": (
        "Run `python scripts/gh_board.py audit --json` and move or refresh stale `in_progress` "
        "issues (or add `board:protect` if intentionally parked)."
    ),
    "BOARD_MEGA_EPIC_STARVED": (
        "Seed next-generation child issues under starved persistent mega-epics via "
        "`fractalpus board create --epic <N>` (never close persistent mega-epics just "
        "because old child PRs referenced them)."
    ),
    "RED_PR_STALLED": (
        "Inspect the failing check log via `ci_failure_triage.py`, fix the root-cause "
        "failure in the PR worktree, re-run targeted tests, and push to unblock the PR."
    ),
    "GREEN_PR_STARVED": (
        "Check release hold and merge-train lock status (`fractalpus train lock-status`), "
        "clear stale locks or wake the merge-train coordinator, and land the green PR."
    ),
    "STALLED_LANE_OR_SNIPER": (
        "Check the stalled lane/sniper transcript and durable bus inbox; nudge, rotate, "
        "or retire the shift card so work does not stall silently."
    ),
    "REPEATED_FAILURE_FAMILY": (
        "A failure family recurred across multiple PRs; apply the synthesized systemic "
        "cure proposal (shared helper, pre-push hook, or guard test) before retrying."
    ),
}


def get_remediation_hint(code: str) -> str:
    """Return an actionable remediation hint for ``code``, or ``''`` if unknown."""
    return ALARM_REMEDIATION_HINTS.get(str(code or "").strip(), "")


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
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    return raw


def _read_jsonl_objects(
    path: Path,
    *,
    max_tail_bytes: int | None = 256 * 1024,
) -> list[dict[str, Any]]:
    """Read valid JSON object lines from a JSONL file (missing/corrupt lines ignored).

    By default, bounds reads to the trailing ``max_tail_bytes`` (256 KiB) and
    discards a partial first line when seeking mid-file. Pass
    ``max_tail_bytes=None`` to read the entire file.
    """
    records: list[dict[str, Any]] = []
    try:
        if not path.is_file():
            return records
        if max_tail_bytes is not None:
            if max_tail_bytes <= 0:
                return records
            file_size = path.stat().st_size
            if file_size > max_tail_bytes:
                with path.open("rb") as handle:
                    handle.seek(file_size - max_tail_bytes)
                    raw = handle.read()
                if b"\n" in raw:
                    raw = raw.split(b"\n", 1)[1]
                else:
                    return records
                lines: Sequence[str] = raw.decode("utf-8", errors="replace").splitlines()
            else:
                with path.open("r", encoding="utf-8", errors="replace") as handle:
                    lines = handle.read().splitlines()
        else:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                lines = handle.read().splitlines()
        for line in lines:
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
    recovery_window: int = OBSERVER_RECOVERY_CONSECUTIVE_WITNESSED,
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
                "trailing_consecutive_witnessed": 0,
                "historical_missed_count": 0,
                "recovered_from_missed": False,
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
            "trailing_consecutive_witnessed": 0,
            "historical_missed_count": 0,
            "recovered_from_missed": False,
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
    resolved_outcomes: list[tuple[float, int, bool]] = []

    for seq_idx, (key, exp) in enumerate(expected_by_key.items()):
        bucket = _normalize_traffic_bucket(exp.get("source"))
        traffic_counts[bucket] += 1

        rec_ts_raw = exp.get("recorded_at")
        deadline_raw = exp.get("deadline", exp.get("deadline_ts"))
        if isinstance(rec_ts_raw, (int, float)) and not isinstance(rec_ts_raw, bool):
            sort_ts = float(rec_ts_raw)
        elif isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
            sort_ts = float(deadline_raw)
        else:
            sort_ts = 0.0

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
                resolved_outcomes.append((sort_ts, seq_idx, True))
                continue

        if isinstance(deadline_raw, (int, float)) and not isinstance(deadline_raw, bool):
            deadline_ts = float(deadline_raw)
        else:
            rec_ts = exp.get("recorded_at")
            ds_raw = exp.get("deadline_s", 60.0)
            base_ts = float(rec_ts) if isinstance(rec_ts, (int, float)) and not isinstance(rec_ts, bool) else now
            ds = float(ds_raw) if isinstance(ds_raw, (int, float)) and not isinstance(ds_raw, bool) else 60.0
            deadline_ts = base_ts + ds

        if now > deadline_ts:
            resolved_outcomes.append((sort_ts, seq_idx, False))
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

    resolved_outcomes.sort(key=lambda item: (item[0], item[1]))
    trailing_consecutive_witnessed = 0
    for _, _, was_witnessed in reversed(resolved_outcomes):
        if was_witnessed:
            trailing_consecutive_witnessed += 1
        else:
            break
    effective_recovery_window = max(1, int(recovery_window))
    if missed_events and trailing_consecutive_witnessed >= effective_recovery_window:
        historical_missed_count = len(missed_events)
        missed_events = []
        recovered_from_missed = True
    else:
        historical_missed_count = 0
        recovered_from_missed = False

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
        "trailing_consecutive_witnessed": trailing_consecutive_witnessed,
        "historical_missed_count": historical_missed_count,
        "recovered_from_missed": recovered_from_missed,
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


_REAL_PATH_HOME = Path.home


def _resolve_home_dir() -> Path:
    """Resolve user home, honoring monkeypatched Path.home(), then HOME, then USERPROFILE."""
    if getattr(Path.home, "__func__", None) is not getattr(_REAL_PATH_HOME, "__func__", None):
        return Path.home()
    home_env = os.environ.get("HOME", "").strip()
    if home_env:
        return Path(home_env).expanduser()
    userprofile_env = os.environ.get("USERPROFILE", "").strip()
    if userprofile_env:
        return Path(userprofile_env).expanduser()
    return Path.home()


def _resolve_fractalpus_plugin_dir(plugins_dir: Path | str | None = None) -> Path:
    """Resolve the Fractalpus plugin directory without host fallback when explicit."""
    if plugins_dir is not None:
        base = Path(plugins_dir).expanduser()
        if (base / "plugin.json").is_file() or base.name.lower() == "fractalpus":
            return base
        return base / "fractalpus"
    return _resolve_home_dir() / ".gemini" / "config" / "plugins" / "fractalpus"


def _config_candidate_paths(
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
) -> list[Path]:
    """Return config paths in increasing precedence order (aligned with ``config_loader``)."""
    if config_path is not None:
        return [Path(config_path).expanduser()]
    home = _resolve_home_dir()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        paths = [Path(user_env).expanduser()]
    else:
        xdg_env = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_env:
            paths = [
                Path(xdg_env) / "fractalpus" / "config.json",
                home / ".fractalpus" / "config.json",
            ]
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
    "ts_utc",
    "timestamp",
    "timestamp_utc",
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
        "fixture",
        "jev_file",
        "deterministic_fallback",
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
    result_obj = rec.get("result") if isinstance(rec.get("result"), Mapping) else {}
    nested_status = str(result_obj.get("jev_status") or result_obj.get("status") or "").strip().lower()
    if nested_status in _INVALID_JEV_STATUSES:
        return False
    source = str(rec.get("source") or "").strip().lower()
    if source in _INVALID_JEV_SOURCES:
        return False
    ranking_source = str(rec.get("ranking_source") or "").strip().lower()
    if ranking_source in _INVALID_JEV_SOURCES:
        return False
    schema_version = str(rec.get("schema_version") or "").strip()
    is_jev_event = bool(event) and (event.startswith("jev") or "jev_" in event)
    has_jev_provenance = (
        source == "jev"
        or ranking_source == "jev_live"
        or rec.get("llm_used") is True
        or rec.get("live") is True
        or is_jev_event
        or schema_version == "3.0.0"
    )
    if not has_jev_provenance:
        return False
    if (
        source == "jev"
        or ranking_source == "jev_live"
        or rec.get("llm_used") is True
        or rec.get("live") is True
        or schema_version == "3.0.0"
    ):
        return True
    return (
        is_jev_event
        and (
            not status
            or status in _VALID_JEV_STATUSES
            or nested_status in _VALID_JEV_STATUSES
        )
    )


def _count_jev_live_receipts(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
    max_age_s: float = 86400.0,
) -> int:
    """Count validated, recent hosted Jev API live traffic receipts recorded under ``.ops``."""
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
    *,
    cold_day1_repo: bool = False,
    ephemeral_worktree: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Check whether enabled hosted Jev API engines have recorded any live traffic receipts under ``.ops``."""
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
        if cold_day1_repo:
            return (
                {
                    "status": "no_opportunity",
                    "active_gear": active_gear,
                    "required": False,
                    "enabled_hooks": enabled_hooks,
                    "receipt_count": 0,
                    "ephemeral_worktree": ephemeral_worktree,
                    "reason": "cold_day1_repo",
                },
                [],
            )
        hooks_summary = ", ".join(enabled_hooks) if enabled_hooks else "none"
        if ephemeral_worktree:
            alarm = {
                "code": "JEV_COVERAGE_ADVISORY",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"Zero hosted Jev API live receipts recorded under .ops while active "
                    f"(gear={active_gear}, enabled_hooks=[{hooks_summary}]) "
                    f"(clean ephemeral worktree without .ops Jev receipt history)."
                ),
            }
            return (
                {
                    "status": "advisory",
                    "active_gear": active_gear,
                    "required": False,
                    "enabled_hooks": enabled_hooks,
                    "receipt_count": 0,
                    "ephemeral_worktree": True,
                    "reason": "ephemeral_worktree",
                },
                [alarm],
            )
        alarm = {
            "code": "SUBSYSTEM_DORMANT",
            "severity": "alarm",
            "detail": (
                f"Zero hosted Jev API live receipts recorded under .ops while active "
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
                "ephemeral_worktree": ephemeral_worktree,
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


_VALID_PORTABLE_ASTRA_MODES: frozenset[str] = frozenset({"audit", "review", "challenger"})


def _is_portable_astra_receipt_obj(data: Mapping[str, Any]) -> bool:
    """Return True when ``data`` matches a successful ``invoke_astra_portable.py`` receipt."""
    exit_code = data.get("exit_code")
    if isinstance(exit_code, bool) or exit_code != 0:
        return False
    mode = str(data.get("mode") or "").strip().lower()
    if mode not in _VALID_PORTABLE_ASTRA_MODES:
        return False
    model = str(data.get("model") or "").strip()
    if not model:
        return False
    if data.get("error") is not None:
        return False
    output_bytes = data.get("output_bytes")
    if isinstance(output_bytes, bool) or not isinstance(output_bytes, int) or output_bytes <= 0:
        return False
    output_sha256 = data.get("output_sha256")
    return isinstance(output_sha256, str) and bool(output_sha256.strip())


def _has_receipt_timestamp(rec: Mapping[str, Any]) -> bool:
    return any(field in rec and rec.get(field) is not None for field in _RECEIPT_TS_FIELDS)


def _is_valid_astra_receipt_obj(
    data: Mapping[str, Any],
    *,
    now_ts: float,
    max_age_s: float,
    file_mtime: float | None = None,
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
    if (
        status in _VALID_DONE_AUDIT_STATUSES
        or verdict in _VALID_ASTRA_VERDICTS
        or has_positive_passes
    ):
        return True

    if _is_portable_astra_receipt_obj(data):
        if _has_receipt_timestamp(data):
            return True
        return file_mtime is not None and (float(now_ts) - float(file_mtime)) <= float(max_age_s)

    return False


_ASTRA_SCAN_MAX_DEPTH = 4
_ASTRA_SCAN_MAX_DIRS = 200


def _collect_bounded_dirs(root: Path, *, max_depth: int = _ASTRA_SCAN_MAX_DEPTH, max_dirs: int = _ASTRA_SCAN_MAX_DIRS) -> list[Path]:
    """Return ``root`` and bounded nested subdirectories (newest-first breadth-first, fast)."""
    if not root.is_dir():
        return []
    from collections import deque

    try:
        resolved_root = root.resolve()
    except OSError:
        resolved_root = root
    result: list[Path] = []
    queue: deque[tuple[Path, int]] = deque([(resolved_root, 0)])
    seen: set[str] = set()
    while queue and len(result) < max_dirs:
        current, depth = queue.popleft()
        key = os.path.normcase(str(current))
        if key in seen:
            continue
        seen.add(key)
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
    """Discover repo-owned ``<repo>-ops/runs`` directories (plus enclosing ``*-ops/runs`` for linked worktrees)."""
    try:
        repo_root = ops_dir.parent.resolve()
    except OSError:
        repo_root = ops_dir.parent
    parent = repo_root.parent
    if not parent.is_dir() or parent == repo_root:
        return []
    found: list[Path] = []
    seen: set[str] = set()

    def _add_if_dir(candidate: Path) -> None:
        if not candidate.is_dir():
            return
        try:
            key = os.path.normcase(str(candidate.resolve()))
        except OSError:
            return
        if key not in seen:
            seen.add(key)
            found.append(candidate)

    # Strictly repo-owned sibling `<root.name>-ops/runs` (case-insensitive on Windows).
    if repo_root.name:
        _add_if_dir(parent / f"{repo_root.name}-ops" / "runs")

    # Linked worktrees at `<repo>-ops/worktrees/<wt>` inherit only their own enclosing `<repo>-ops/runs`.
    parent_name = parent.name.lower() if os.name == "nt" else parent.name
    if parent_name == "worktrees" and parent.parent.is_dir() and parent.parent != parent:
        enclosing = parent.parent
        enclosing_name = enclosing.name.lower() if os.name == "nt" else enclosing.name
        if enclosing_name.endswith("-ops"):
            _add_if_dir(enclosing / "runs")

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
    seen_dirs: set[str] = set()

    def _add_tree(root: Path, *, max_depth: int) -> None:
        for d in _collect_bounded_dirs(root, max_depth=max_depth, max_dirs=_ASTRA_SCAN_MAX_DIRS):
            if len(seen_dirs) >= _ASTRA_SCAN_MAX_DIRS:
                return
            dkey = os.path.normcase(str(d))
            if dkey not in seen_dirs:
                seen_dirs.add(dkey)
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

    seen_files: set[str] = set()
    count = 0

    for scan_dir in scan_dirs:
        try:
            with os.scandir(scan_dir) as it:
                for entry in it:
                    name_low = entry.name.lower()
                    is_astra_json = name_low.endswith(".json") and (
                        name_low.startswith("astra_") or name_low == "astra.json"
                    )
                    is_astra_jsonl = "astra" in name_low and name_low.endswith(".jsonl")
                    is_merge_train = name_low.startswith("merge_train") and name_low.endswith(".json")
                    if not (is_astra_json or is_astra_jsonl or is_merge_train):
                        continue
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        file_mtime = entry.stat(follow_symlinks=False).st_mtime
                    except OSError:
                        continue
                    fkey = os.path.normcase(entry.path)
                    if fkey in seen_files:
                        continue
                    seen_files.add(fkey)
                    path = Path(entry.path)
                    if is_astra_json:
                        data = _read_json_object(path)
                        if data is not None and _is_valid_astra_receipt_obj(
                            data,
                            now_ts=now,
                            max_age_s=max_age_s,
                            file_mtime=file_mtime,
                        ):
                            count += 1
                    elif is_astra_jsonl:
                        for rec in _read_jsonl_objects(path):
                            if _is_valid_astra_receipt_obj(rec, now_ts=now, max_age_s=max_age_s):
                                count += 1
                    elif is_merge_train:
                        data = _read_json_object(path)
                        if data is not None:
                            res = data.get("astra_audit_result")
                            if isinstance(res, Mapping) and _is_valid_astra_receipt_obj(
                                res, now_ts=now, max_age_s=max_age_s
                            ):
                                count += 1
        except OSError:
            continue

    return count


def _resolve_proportional_effort_state(overlay: Mapping[str, Any]) -> tuple[bool, bool]:
    """Return ``(proportional_active, explicitly_non_proportional)`` from config overlay."""
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    models_cfg = overlay.get("models") if isinstance(overlay.get("models"), Mapping) else {}
    prop_cfg = overlay.get("proportional_effort")
    gear_shifting_cfg = overlay.get("gear_shifting")
    jev_cfg = overlay.get("jev")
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
    if isinstance(jev_cfg, Mapping) and (
        jev_cfg.get("enabled") is True
        or str(jev_cfg.get("effort") or jev_cfg.get("mode") or "").strip().lower() == "auto"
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
    runs_sub = runtime_dir / "runs"
    if runs_sub.is_dir():
        return [runs_sub, runtime_dir]
    return [runtime_dir]


def _check_astra_coverage(
    ops_dir: Path,
    active_gear: str,
    *,
    extra_dirs: Sequence[Path | str] | None = None,
    proportional_effort: bool = False,
    explicitly_non_proportional: bool = False,
    ephemeral_worktree: bool = False,
    cold_day1_repo: bool = False,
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
        if cold_day1_repo:
            return (
                {
                    "status": "no_opportunity",
                    "active_gear": active_gear,
                    "required": False,
                    "receipt_count": 0,
                    "proportional_effort": proportional_effort,
                    "ephemeral_worktree": ephemeral_worktree,
                    "reason": "cold_day1_repo",
                },
                [],
            )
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


def _import_sibling_script(name: str) -> Any:
    """Import a sibling script from the same directory, even under ``python -I``."""
    if name in sys.modules:
        return sys.modules[name]
    base_dir = Path(__file__).resolve().parent
    load_sibling_module = _load_sibling_loader().load_sibling_module
    script_path = base_dir / f"{name}.py"
    if script_path.is_file():
        return load_sibling_module(name, base_dir=base_dir)
    return importlib.import_module(name)


def _check_compiled_code_guards(repo_root: Path) -> dict[str, Any]:
    """Query ``rsi_propose.get_compiled_guards_vitals`` with a safe fallback."""
    try:
        rsi_propose = _import_sibling_script("rsi_propose")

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


_TOPO_TS_KEYS: tuple[str, ...] = (
    "launch_utc",
    "started_utc",
    "created_utc",
    "completed_utc",
    "finished_utc",
)
_TOPO_NON_BUILDER_ROLES: frozenset[str] = frozenset(
    {"verifier", "chief_of_staff", "scout", "sniper"}
)
_TOPO_COORDINATOR_TIERS: frozenset[str] = frozenset({"L0", "L1", "L2"})
_TOPO_TOUCHED_LIST_KEYS: tuple[str, ...] = (
    "files_changed",
    "touched_files",
    "changed_files",
    "owned_files",
    "modified_files",
)
_TOPO_TOUCHED_COUNT_KEYS: tuple[str, ...] = (
    "files_changed_count",
    "touched_files_count",
)
_COLD_RECEIPT_PATTERNS: tuple[str, ...] = (
    "routing_ledger.jsonl",
    "jev_*.jsonl",
    "done_audit_dedup.jsonl",
    "astra_audit*.json",
    "*astra*.jsonl",
    "merge_train*.json",
)


def _parse_iso_utc(raw: Any) -> float | None:
    """Safely parse an ISO-8601 UTC timestamp string (supporting trailing ``Z``)."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _safe_int(raw: Any) -> int | None:
    """Convert ``raw`` to int, rejecting booleans and unparseable values."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _is_retired_record(record: Mapping[str, Any]) -> bool:
    """Return True if a topology record marks a retired, archived, or inactive node."""
    if record.get("retired") is True or record.get("archived") is True or record.get("active") is False:
        return True
    status = str(record.get("status") or "").strip().lower()
    return status == "retired"


def _is_sniper_record(record: Mapping[str, Any]) -> bool:
    """Return True if a record is explicitly marked as a sniper slot/role."""
    if record.get("is_sniper") is True or record.get("sniper") is True:
        return True
    role = str(record.get("role") or "").strip().lower()
    mode = str(record.get("mode") or "").strip().lower()
    slot = str(record.get("slot") or record.get("name") or "").strip().lower()
    return role == "sniper" or mode == "sniper" or "sniper" in slot


def _has_real_leaf_fanout(
    rec: Mapping[str, Any] | None,
    cur_children: set[str],
) -> bool:
    """Return True only when the chain terminus fans out in parallel (>= 2 leaf subagents)."""
    if len(cur_children) >= 2:
        return True
    if not isinstance(rec, Mapping):
        return False
    for key in ("l3_subagents_count", "subagents_spawned", "subagent_spawns"):
        val = _safe_int(rec.get(key))
        if val is not None and val >= 2:
            return True
    return False


def _normalize_level(raw: Any) -> str:
    text = str(raw or "").strip().upper()
    if text in {"L0", "L1", "L2", "L3", "L4"}:
        return text
    return ""


def _record_cid(record: Mapping[str, Any]) -> str:
    for key in ("cid", "conversation_id", "agent_id"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    return ""


def _record_slot(record: Mapping[str, Any]) -> str:
    for key in ("slot", "name", "role", "id"):
        val = str(record.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_child_refs(record: Mapping[str, Any]) -> list[str]:
    refs: list[str] = []
    for key in ("children", "child_cids", "lanes"):
        raw = record.get(key)
        if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip():
                refs.append(item.strip())
            elif isinstance(item, Mapping):
                cid = _record_cid(item) or _record_slot(item)
                if cid:
                    refs.append(cid)
    return refs


def _extract_touched_files_count(record: Mapping[str, Any]) -> int:
    best = 0
    for key in _TOPO_TOUCHED_LIST_KEYS:
        raw = record.get(key)
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            best = max(best, len(raw))
    for key in _TOPO_TOUCHED_COUNT_KEYS:
        val = _safe_int(record.get(key))
        if val is not None:
            best = max(best, val)
    return best


_TOPO_CHILD_COUNT_KEYS = (
    "child_count",
    "children_count",
    "subagents_count",
    "fanout_width",
    "spawned_children",
)
_TOPO_CHILD_REF_KEYS = ("children", "child_cids", "lanes")


def _extract_child_count(record: Mapping[str, Any]) -> int | None:
    """Return explicit child count telemetry, or ``None`` when no child telemetry keys exist."""
    for key in _TOPO_CHILD_COUNT_KEYS:
        raw = record.get(key)
        val = _safe_int(raw)
        if val is not None:
            return val
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            return len(raw)
    if any(
        key in record
        and isinstance(record.get(key), Sequence)
        and not isinstance(record.get(key), (str, bytes))
        for key in _TOPO_CHILD_REF_KEYS
    ):
        return len(_extract_child_refs(record))
    return None


def _iter_bounded_json_files(
    roots: Sequence[Path],
    *,
    max_depth: int = 4,
    max_dirs: int = 200,
    max_files: int = 400,
    deadline: float | None = None,
    budget_hit: list[bool] | None = None,
) -> list[Path]:
    """Bounded BFS scan returning deduplicated JSON file paths without per-entry ``resolve()`` calls."""
    from collections import deque

    seen_dirs: set[str] = set()
    seen_files: set[str] = set()
    results: list[Path] = []
    queue: deque[tuple[Path, int]] = deque()
    for r in roots:
        if deadline is not None and time.perf_counter() >= deadline:
            if budget_hit is not None:
                budget_hit[0] = True
            return results
        if not r.is_dir():
            continue
        try:
            queue.append((r.resolve(), 0))
        except OSError:
            queue.append((r, 0))
    dirs_visited = 0

    while queue and dirs_visited < max_dirs and len(results) < max_files:
        if deadline is not None and time.perf_counter() >= deadline:
            if budget_hit is not None:
                budget_hit[0] = True
            break
        cur_dir, depth = queue.popleft()
        dir_key = os.path.normcase(str(cur_dir))
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        dirs_visited += 1

        subdirs: list[Path] = []
        files: list[Path] = []
        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    if deadline is not None and time.perf_counter() >= deadline:
                        if budget_hit is not None:
                            budget_hit[0] = True
                        return results
                    if len(results) + len(files) >= max_files and depth >= max_depth:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                subdirs.append(Path(entry.path))
                        elif entry.name.lower().endswith(".json") and entry.is_file(follow_symlinks=False):
                            files.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue

        if files:
            files.sort(key=lambda p: p.name.lower())
            for f in files:
                if len(results) >= max_files:
                    break
                fkey = os.path.normcase(str(f))
                if fkey not in seen_files:
                    seen_files.add(fkey)
                    results.append(f)

        if depth < max_depth and subdirs:
            subdirs.sort(key=lambda p: p.name.lower())
            for sd in subdirs:
                queue.append((sd, depth + 1))
    return results


def _classify_topology_artifact(path: Path, shift_root_prefixes: Sequence[str]) -> str:
    name_low = path.name.lower()
    if name_low == "done.json":
        return "done"
    if name_low.startswith("manifest") and name_low.endswith(".json"):
        return "manifest"
    if shift_root_prefixes:
        norm_path = os.path.normcase(str(path))
        for prefix in shift_root_prefixes:
            if norm_path.startswith(prefix):
                return "shift"
    if "shifts" in {p.lower() for p in path.parts}:
        return "shift"
    return "other"


def _check_topology_parallelism(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
    max_depth: int = 4,
    max_dirs: int = 200,
    max_files: int = 400,
    max_elapsed_ms: float = 70.0,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Bounded local scan for anti-serial topology and coordinator churn alarms."""
    t0 = time.perf_counter()
    deadline = t0 + max(0.0, float(max_elapsed_ms)) / 1000.0
    budget_hit = [False]

    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    target_ops = Path(ops_dir).expanduser() if ops_dir is not None else (root / ".ops")

    explicit_mode = shifts_dir is not None or runs_dir is not None or bool(extra_dirs)
    scan_roots: list[Path] = []
    shift_roots: list[Path] = []

    if explicit_mode:
        if shifts_dir is not None:
            p = Path(shifts_dir).expanduser()
            scan_roots.append(p)
            shift_roots.append(p)
        if runs_dir is not None:
            scan_roots.append(Path(runs_dir).expanduser())
        if extra_dirs:
            for ed in extra_dirs:
                scan_roots.append(Path(ed).expanduser())
    else:
        default_shifts = target_ops / "shifts"
        if default_shifts.is_dir():
            scan_roots.append(default_shifts)
            shift_roots.append(default_shifts)
        default_runs = target_ops / "runs"
        if default_runs.is_dir():
            scan_roots.append(default_runs)
        for sib in _discover_sibling_ops_runs_dirs(target_ops):
            scan_roots.append(sib)

    shift_root_prefixes: list[str] = []
    for sr in shift_roots:
        try:
            sr_str = os.path.normcase(str(sr.resolve()))
        except OSError:
            continue
        if not sr_str.endswith(os.sep):
            sr_str += os.sep
        shift_root_prefixes.append(sr_str)

    candidate_files = _iter_bounded_json_files(
        scan_roots,
        max_depth=max_depth,
        max_dirs=max_dirs,
        max_files=max_files,
        deadline=deadline,
        budget_hit=budget_hit,
    )
    if not explicit_mode and not budget_hit[0] and target_ops.is_dir():
        seen_keys = {os.path.normcase(str(cf)) for cf in candidate_files}
        for tf in _iter_bounded_json_files(
            [target_ops],
            max_depth=0,
            max_dirs=1,
            max_files=max_files,
            deadline=deadline,
            budget_hit=budget_hit,
        ):
            tkey = os.path.normcase(str(tf))
            if tkey not in seen_keys:
                seen_keys.add(tkey)
                candidate_files.append(tf)

    alarm_counts: dict[str, int] = {
        "COORDINATOR_SERIAL_CHURN": 0,
        "HOLLOW_TELEPHONE_CHAIN": 0,
        "SERIAL_WATERFALL_WAVE": 0,
        "L3_SOLO_BUILDER": 0,
        "EXPIRED_CONSTRAINT": 0,
        "SUPERSEDED_CONSTRAINT": 0,
    }
    findings: list[dict[str, Any]] = []
    alarms: list[dict[str, str]] = []

    artifacts_scanned = 0
    manifests_scanned = 0
    shifts_scanned = 0
    done_scanned = 0

    records: list[dict[str, Any]] = []
    node_by_id: dict[str, dict[str, Any]] = {}
    retired_node_ids: set[str] = set()
    children_by_parent: dict[str, set[str]] = {}
    manifest_items: list[tuple[Path, dict[str, Any]]] = []

    def _register_node(rec: Mapping[str, Any], source_path: Path) -> None:
        node_id = _record_cid(rec) or _record_slot(rec)
        if _is_retired_record(rec):
            if node_id:
                retired_node_ids.add(node_id)
                node_by_id.pop(node_id, None)
            return
        if node_id and node_id in retired_node_ids:
            return
        if node_id:
            if node_id not in node_by_id:
                node_by_id[node_id] = dict(rec)
            parent = str(
                rec.get("parent_cid") or rec.get("parent_conversation_id") or ""
            ).strip()
            if parent and parent not in retired_node_ids:
                children_by_parent.setdefault(parent, set()).add(node_id)
            for cref in _extract_child_refs(rec):
                if cref not in retired_node_ids:
                    children_by_parent.setdefault(node_id, set()).add(cref)
        records.append({**dict(rec), "_source_path": str(source_path)})

    for path in candidate_files:
        if time.perf_counter() >= deadline:
            budget_hit[0] = True
            break
        kind = _classify_topology_artifact(path, shift_root_prefixes)
        if kind == "other":
            continue
        obj = _read_json_object(path)
        if obj is None:
            continue
        artifacts_scanned += 1
        if kind == "manifest":
            manifests_scanned += 1
            manifest_items.append((path, obj))
            raw_lanes = obj.get("lanes")
            if isinstance(raw_lanes, Sequence) and not isinstance(raw_lanes, (str, bytes)):
                for lane in raw_lanes:
                    if isinstance(lane, Mapping):
                        _register_node(lane, path)
            _register_node(obj, path)
        elif kind == "shift":
            shifts_scanned += 1
            _register_node(obj, path)
        elif kind == "done":
            done_scanned += 1
            _register_node(obj, path)

    partial_coverage = bool(budget_hit[0])
    if artifacts_scanned == 0:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return (
            {
                "status": "no_opportunity",
                "artifacts_scanned": 0,
                "manifests_scanned": 0,
                "shifts_scanned": 0,
                "done_scanned": 0,
                "alarm_counts": alarm_counts,
                "findings": [],
                "partial_coverage": partial_coverage,
                "elapsed_ms": elapsed_ms,
            },
            [],
        )

    def _emit_alarm(code: str, detail: str, finding: dict[str, Any]) -> None:
        alarm_counts[code] = alarm_counts.get(code, 0) + 1
        findings.append({"code": code, **finding})
        alarms.append({"code": code, "severity": "alarm", "detail": detail})

    # 1. COORDINATOR_SERIAL_CHURN
    seen_churn: set[tuple[str, str, str]] = set()
    for rec in records:
        level = _normalize_level(rec.get("level") or rec.get("tier"))
        if level not in _TOPO_COORDINATOR_TIERS:
            continue
        if _is_sniper_record(rec):
            continue
        steps = _safe_int(rec.get("steps")) or 0
        ops_steps = _safe_int(rec.get("ops_steps")) or 0
        child_count = _extract_child_count(rec)
        if child_count is None:
            continue
        is_churn = (steps > 35 and child_count <= 1) or (
            level == "L1" and ops_steps > 25 and child_count == 0
        )
        if not is_churn:
            continue
        slot = _record_slot(rec)
        cid = _record_cid(rec)
        dedup_key = (slot, cid, level)
        if dedup_key in seen_churn:
            continue
        seen_churn.add(dedup_key)
        _emit_alarm(
            "COORDINATOR_SERIAL_CHURN",
            (
                f"Coordinator serial churn detected (slot={slot}, cid={cid}, "
                f"level={level}, steps={steps}, child_count={child_count})."
            ),
            {
                "slot": slot,
                "cid": cid,
                "level": level,
                "steps": steps,
                "ops_steps": ops_steps,
                "child_count": child_count,
            },
        )

    # 2. HOLLOW_TELEPHONE_CHAIN
    def _is_sprint_or_research_record(rec: Mapping[str, Any] | None) -> bool:
        if not isinstance(rec, Mapping):
            return False
        if _is_sniper_record(rec):
            return True
        tier_mode = str(
            rec.get("execution_tier") or rec.get("tier_mode") or rec.get("mode") or ""
        ).strip().lower()
        if tier_mode in ("sprint", "sniper"):
            return True
        role = str(rec.get("role") or "").strip().lower()
        if role in ("researcher", "investigator", "skeptic"):
            return True
        return False

    seen_chains: set[tuple[str, ...]] = set()
    for node_id, rec in node_by_id.items():
        if (
            node_id in retired_node_ids
            or _is_retired_record(rec)
            or _is_sprint_or_research_record(rec)
        ):
            continue
        level = _normalize_level(rec.get("level") or rec.get("tier"))
        if level not in _TOPO_COORDINATOR_TIERS:
            continue
        direct_children = {
            c for c in children_by_parent.get(node_id, set()) if c not in retired_node_ids
        }
        if len(direct_children) != 1:
            continue
        chain_ids = [node_id]
        chain_tiers = [level]
        widths = [1]
        cur_id = next(iter(direct_children))
        visited = {node_id}
        terminal_rec: Mapping[str, Any] | None = None
        terminal_children: set[str] = set()
        while cur_id not in visited:
            visited.add(cur_id)
            if cur_id in retired_node_ids:
                break
            cur_rec = node_by_id.get(cur_id)
            if (
                cur_rec is None
                or _is_retired_record(cur_rec)
                or _is_sprint_or_research_record(cur_rec)
            ):
                break
            cur_level = _normalize_level(cur_rec.get("level") or cur_rec.get("tier"))
            cur_children = {
                c for c in children_by_parent.get(cur_id, set()) if c not in retired_node_ids
            }
            terminal_rec = cur_rec
            terminal_children = cur_children
            chain_ids.append(cur_id)
            chain_tiers.append(cur_level or "?")
            if len(cur_children) == 1 and cur_level in _TOPO_COORDINATOR_TIERS:
                widths.append(1)
                cur_id = next(iter(cur_children))
            else:
                break
        if len(widths) >= 2:
            if _has_real_leaf_fanout(terminal_rec, terminal_children):
                continue
            key = tuple(chain_ids)
            if key not in seen_chains:
                seen_chains.add(key)
                _emit_alarm(
                    "HOLLOW_TELEPHONE_CHAIN",
                    (
                        f"Hollow telephone chain detected (chain={'->'.join(chain_ids)}, "
                        f"tiers={'->'.join(chain_tiers)}, widths={widths})."
                    ),
                    {
                        "chain": chain_ids,
                        "tiers": chain_tiers,
                        "widths": widths,
                    },
                )

    # 2b. EXPIRED_CONSTRAINT / SUPERSEDED_CONSTRAINT (F-17 provenance)
    now_dt = datetime.now(timezone.utc)
    for cfg_rel in ("fractalpus.config.json", ".ops/fractalpus.json"):
        cfg_path = repo_root / cfg_rel
        if not cfg_path.is_file():
            continue
        try:
            cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(cfg_obj, Mapping):
            continue
        raw_constraints = cfg_obj.get("constraints")
        constraint_items: list[tuple[str, Mapping[str, Any]]] = []
        if isinstance(raw_constraints, list):
            for idx, item in enumerate(raw_constraints):
                if isinstance(item, Mapping):
                    cid = str(item.get("id") or item.get("name") or f"constraints[{idx}]")
                    constraint_items.append((cid, item))
        elif isinstance(raw_constraints, Mapping):
            for cid, item in raw_constraints.items():
                if isinstance(item, Mapping):
                    constraint_items.append((str(cid), item))
        for sec_name, sec_val in cfg_obj.items():
            if isinstance(sec_val, Mapping) and isinstance(sec_val.get("provenance"), Mapping):
                constraint_items.append((str(sec_name), sec_val))
        for cid, item in constraint_items:
            prov = item.get("provenance") if isinstance(item.get("provenance"), Mapping) else item
            if not isinstance(prov, Mapping):
                continue
            superseded_by = str(prov.get("superseded_by") or "").strip()
            if superseded_by:
                _emit_alarm(
                    "SUPERSEDED_CONSTRAINT",
                    f"Constraint '{cid}' in {cfg_rel} is superseded by '{superseded_by}'.",
                    {"constraint": cid, "file": cfg_rel, "superseded_by": superseded_by},
                )
            expiry_raw = str(prov.get("expiry") or "").strip()
            if expiry_raw:
                exp_ts = _parse_iso_utc(expiry_raw)
                if exp_ts is not None and exp_ts < now_dt.timestamp():
                    _emit_alarm(
                        "EXPIRED_CONSTRAINT",
                        f"Constraint '{cid}' in {cfg_rel} expired at {expiry_raw}.",
                        {"constraint": cid, "file": cfg_rel, "expiry": expiry_raw},
                    )

    # 3. SERIAL_WATERFALL_WAVE
    for mpath, mobj in manifest_items:
        raw_lanes = mobj.get("lanes")
        if not isinstance(raw_lanes, Sequence) or isinstance(raw_lanes, (str, bytes)):
            continue
        intervals: list[tuple[float, float]] = []
        for lane in raw_lanes:
            if not isinstance(lane, Mapping):
                continue
            launch_ts = None
            for k in ("launch_utc", "started_utc", "created_utc"):
                launch_ts = _parse_iso_utc(lane.get(k))
                if launch_ts is not None:
                    break
            completed_ts = None
            for k in ("completed_utc", "finished_utc"):
                completed_ts = _parse_iso_utc(lane.get(k))
                if completed_ts is not None:
                    break
            if launch_ts is not None and completed_ts is not None:
                intervals.append((launch_ts, completed_ts))
        if len(intervals) < 2:
            continue
        lane_walls = [max(0.0, c - l) for l, c in intervals]
        min_launch = min(l for l, _ in intervals)
        max_launch = max(l for l, _ in intervals)
        max_completed = max(c for _, c in intervals)
        wave_span_sec = max(0.0, max_completed - min_launch)
        launch_spread_sec = max(0.0, max_launch - min_launch)
        effective_concurrency = (
            (sum(lane_walls) / wave_span_sec) if wave_span_sec > 0 else 0.0
        )
        is_waterfall = (len(intervals) >= 3 and launch_spread_sec > 180.0) or (
            wave_span_sec > 0 and effective_concurrency < 1.25
        )
        if is_waterfall:
            wave_name = str(mobj.get("wave") or mobj.get("name") or mpath.name)
            _emit_alarm(
                "SERIAL_WATERFALL_WAVE",
                (
                    f"Serial waterfall wave detected (wave={wave_name}, lane_count={len(intervals)}, "
                    f"effective_concurrency={effective_concurrency:.2f}, "
                    f"launch_spread_sec={launch_spread_sec:.1f}, "
                    f"wave_span_sec={wave_span_sec:.1f})."
                ),
                {
                    "wave": wave_name,
                    "lane_count": len(intervals),
                    "effective_concurrency": round(effective_concurrency, 3),
                    "launch_spread_sec": round(launch_spread_sec, 3),
                    "wave_span_sec": round(wave_span_sec, 3),
                },
            )

    # 4. L3_SOLO_BUILDER
    seen_solo: set[tuple[str, str]] = set()
    for rec in records:
        if not str(rec.get("_source_path", "")).lower().endswith("done.json"):
            continue
        level = _normalize_level(rec.get("level") or rec.get("tier"))
        if level != "L3":
            continue
        role = str(rec.get("role") or "").strip().lower()
        if role in _TOPO_NON_BUILDER_ROLES:
            continue
        if "l3_subagents_count" not in rec:
            continue
        sub_count = _safe_int(rec.get("l3_subagents_count"))
        if sub_count != 0:
            continue
        touched_count = _extract_touched_files_count(rec)
        if touched_count < 3:
            continue
        slot = _record_slot(rec)
        cid = _record_cid(rec)
        dedup_key = (slot, cid)
        if dedup_key in seen_solo:
            continue
        seen_solo.add(dedup_key)
        _emit_alarm(
            "L3_SOLO_BUILDER",
            (
                f"L3 solo builder detected (slot={slot}, cid={cid}, "
                f"touched_files_count={touched_count}, l3_subagents_count={sub_count})."
            ),
            {
                "slot": slot,
                "cid": cid,
                "touched_files_count": touched_count,
                "l3_subagents_count": sub_count,
            },
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    status = "alarm" if alarms else "ok"
    return (
        {
            "status": status,
            "artifacts_scanned": artifacts_scanned,
            "manifests_scanned": manifests_scanned,
            "shifts_scanned": shifts_scanned,
            "done_scanned": done_scanned,
            "alarm_counts": alarm_counts,
            "findings": findings,
            "partial_coverage": partial_coverage,
            "elapsed_ms": elapsed_ms,
        },
        alarms,
    )


def check_topology_parallelism(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    extra_dirs: Sequence[Path | str] | None = None,
    max_depth: int = 4,
    max_dirs: int = 200,
    max_files: int = 400,
    max_elapsed_ms: float = 70.0,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Public wrapper around :func:`_check_topology_parallelism`."""
    return _check_topology_parallelism(
        repo_root=repo_root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        runs_dir=runs_dir,
        extra_dirs=extra_dirs,
        max_depth=max_depth,
        max_dirs=max_dirs,
        max_files=max_files,
        max_elapsed_ms=max_elapsed_ms,
    )


def _is_cold_day1_repo(root: Path, ops_dir: Path, topo_check: Mapping[str, Any]) -> bool:
    """Return True for a cold Day-1 repository with zero runtime artifacts/receipts."""
    has_marker = (
        (ops_dir / "MISSION.json").is_file()
        or (ops_dir / "CURRENT.md").is_file()
        or (root / ".git").exists()
    )
    if not has_marker:
        return False
    if int(topo_check.get("artifacts_scanned", 0)) != 0:
        return False
    if ops_dir.is_dir():
        for pattern in _COLD_RECEIPT_PATTERNS:
            try:
                if any(ops_dir.glob(pattern)):
                    return False
            except OSError:
                continue
    return True


def _check_cul_outcomes(
    root: Path,
    ops_dir: Path,
    cul_cfg: Mapping[str, Any],
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Summarize CUL outcome JSONL telemetry without emitting false alarms."""
    enabled = bool(cul_cfg.get("enabled") is True)
    outcomes_rel = str(cul_cfg.get("outcomes_log_path") or ".ops/cul_outcomes.jsonl").strip() or ".ops/cul_outcomes.jsonl"
    outcomes_path = Path(outcomes_rel)
    if not outcomes_path.is_absolute():
        outcomes_path = root / outcomes_path

    exists = outcomes_path.is_file()
    records = _read_jsonl_objects(outcomes_path, max_tail_bytes=None) if exists else []
    count = len(records)

    success_count = 0
    non_abstained_success_count = 0
    dirty_rect_hits = 0
    preemption_count = 0
    abstention_count = 0
    latencies: list[float] = []

    for rec in records:
        success_val = rec.get("task_success")
        if success_val is None:
            success_val = rec.get("success")
        abstained = rec.get("abstained") is True
        if success_val is True:
            success_count += 1
            if not abstained:
                non_abstained_success_count += 1
        if rec.get("dirty_rect_hit") is True:
            dirty_rect_hits += 1
        if rec.get("preempted") is True:
            preemption_count += 1
        if abstained:
            abstention_count += 1
        lat = rec.get("action_latency_ms")
        if isinstance(lat, (int, float)) and not isinstance(lat, bool):
            latencies.append(float(lat))

    task_success_rate = round(success_count / count, 4) if count > 0 else None
    dirty_rect_hit_rate = round(dirty_rect_hits / count, 4) if count > 0 else None
    abstention_rate = round(abstention_count / count, 4) if count > 0 else None

    if latencies:
        latencies.sort()
        mid = len(latencies) // 2
        if len(latencies) % 2 == 1:
            latency_p50: float | None = round(latencies[mid], 3)
        else:
            latency_p50 = round((latencies[mid - 1] + latencies[mid]) / 2.0, 3)
    else:
        latency_p50 = None

    alarms: list[dict[str, str]] = []
    if count == 0:
        status = "disabled" if not enabled else "no_opportunity"
    elif non_abstained_success_count >= 1:
        status = "ok"
    else:
        status = "alarm"
        alarms.append(
            {
                "code": "CUL_ALL_ABSTAINED" if abstention_count == count else "CUL_NO_LIVE_SUCCESS",
                "severity": "alarm",
                "detail": (
                    f"CUL outcomes log has {count} row(s) but 0 non-abstained live successes "
                    f"(task_success_rate={task_success_rate}, abstention_rate={abstention_rate})."
                ),
            }
        )
    result: dict[str, Any] = {
        "status": status,
        "enabled": enabled,
        "outcomes_log_path": outcomes_rel,
        "outcomes_log_exists": exists,
        "cul_outcomes_count": count,
        "cul_live_success_count": non_abstained_success_count,
        "cul_task_success_rate": task_success_rate,
        "cul_action_latency_ms_p50": latency_p50,
        "cul_dirty_rect_hit_rate": dirty_rect_hit_rate,
        "cul_preemption_count": preemption_count,
        "cul_abstention_rate": abstention_rate,
    }
    return result, alarms


_SEMVER_RE = re.compile(
    r"^[vV]?(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_PYPROJECT_PROJECT_SECTION_RE = re.compile(
    r"^\[project\][ \t]*\r?\n(.*?)(?=^\[|\Z)",
    re.MULTILINE | re.DOTALL,
)
_PYPROJECT_NAME_RE = re.compile(
    r'^[ \t]*name[ \t]*=[ \t]*(?:"([^"]+)"|\'([^\']+)\')',
    re.MULTILINE,
)
_PYPROJECT_VERSION_RE = re.compile(
    r'^[ \t]*version[ \t]*=[ \t]*(?:"([^"]+)"|\'([^\']+)\')',
    re.MULTILINE,
)


def _parse_semver(raw: str | None) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse a SemVer 2.0.0 string into ``(major, minor, patch, prerelease_tokens)``."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    match = _SEMVER_RE.match(text)
    if match is None:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4)
    tokens = tuple(prerelease.split(".")) if prerelease is not None else ()
    return (major, minor, patch, tokens)


def _compare_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare two parsed SemVer 2.0.0 tuples per §11, returning -1, 0, or 1."""
    core_a = (a[0], a[1], a[2])
    core_b = (b[0], b[1], b[2])
    if core_a < core_b:
        return -1
    if core_a > core_b:
        return 1

    pre_a, pre_b = a[3], b[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1

    for tok_a, tok_b in zip(pre_a, pre_b):
        if tok_a == tok_b:
            continue
        num_a = tok_a.isdigit()
        num_b = tok_b.isdigit()
        if num_a and num_b:
            ia, ib = int(tok_a), int(tok_b)
            return -1 if ia < ib else 1
        if num_a != num_b:
            return -1 if num_a else 1
        return -1 if tok_a < tok_b else 1

    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def _resolve_wheel_version(explicit_version: str | None = None) -> str | None:
    """Resolve the installed ``fractalpus`` wheel version, fail-safe to ``None``."""
    if explicit_version is not None:
        return str(explicit_version).strip() or None
    try:
        import importlib.metadata

        ver = importlib.metadata.version("fractalpus")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except Exception:
        pass
    try:
        import fractalpus  # type: ignore[import-not-found]

        ver = getattr(fractalpus, "__version__", None)
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except Exception:
        pass
    return None


def _resolve_repo_version(repo_root: Path) -> str | None:
    """Resolve ``[project].version`` from ``<repo_root>/pyproject.toml``."""
    pyproject_path = repo_root / "pyproject.toml"
    try:
        raw_bytes = pyproject_path.read_bytes()
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            text = raw_bytes.decode("utf-8-sig")
            section_match = _PYPROJECT_PROJECT_SECTION_RE.search(text)
            if section_match is None:
                return None
            name_match = _PYPROJECT_NAME_RE.search(section_match.group(1))
            if name_match is None:
                return None
            proj_name = (name_match.group(1) or name_match.group(2) or "").strip().lower()
            if proj_name != "fractalpus":
                return None
            ver_match = _PYPROJECT_VERSION_RE.search(section_match.group(1))
            if ver_match is None:
                return None
            ver = (ver_match.group(1) or ver_match.group(2) or "").strip()
            return ver or None
        except Exception:
            return None
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8-sig"))
        project = data.get("project")
        if isinstance(project, Mapping):
            proj_name = project.get("name")
            if not isinstance(proj_name, str) or proj_name.strip().lower() != "fractalpus":
                return None
            ver = project.get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
    except Exception:
        return None
    return None


def check_plugin_version_drift(
    repo_root: Path,
    *,
    plugin_json_path: Path | None = None,
    wheel_version: str | None = None,
    plugins_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Detect whether the installed Fractalpus plugin lags the wheel or repo version."""
    root = Path(repo_root).expanduser()
    target_plugin_json = (
        Path(plugin_json_path).expanduser()
        if plugin_json_path is not None
        else (_resolve_fractalpus_plugin_dir(plugins_dir) / "plugin.json")
    )
    resolved_wheel_ver = _resolve_wheel_version(wheel_version)
    repo_ver = _resolve_repo_version(root)
    plugin_data = _read_json_object(target_plugin_json)
    raw_plugin_ver = plugin_data.get("version") if isinstance(plugin_data, Mapping) else None
    plugin_ver = (
        raw_plugin_ver.strip()
        if isinstance(raw_plugin_ver, str) and raw_plugin_ver.strip()
        else None
    )
    plugin_semver = _parse_semver(plugin_ver)

    if plugin_data is None or plugin_ver is None or plugin_semver is None:
        if plugin_data is None:
            reason = "missing_or_corrupt_plugin_json"
        elif plugin_ver is None:
            reason = "missing_plugin_version"
        else:
            reason = "unparseable_plugin_version"
        return {
            "status": "no_plugin_installed",
            "drift_detected": False,
            "plugin_json_path": str(target_plugin_json),
            "plugin_version": plugin_ver,
            "wheel_version": resolved_wheel_ver,
            "repo_version": repo_ver,
            "target_version": None,
            "target_source": None,
            "remediation": None,
            "reason": reason,
            "alarms": [],
        }

    wheel_semver = _parse_semver(resolved_wheel_ver)
    repo_semver = _parse_semver(repo_ver)

    target_version: str | None = None
    target_source: str | None = None
    target_semver: tuple[int, int, int, tuple[str, ...]] | None = None

    if wheel_semver is not None and repo_semver is not None:
        cmp_val = _compare_semver(wheel_semver, repo_semver)
        if cmp_val > 0:
            target_version, target_source, target_semver = resolved_wheel_ver, "wheel", wheel_semver
        elif cmp_val < 0:
            target_version, target_source, target_semver = repo_ver, "repo", repo_semver
        else:
            target_version, target_source, target_semver = resolved_wheel_ver, "wheel+repo", wheel_semver
    elif wheel_semver is not None:
        target_version, target_source, target_semver = resolved_wheel_ver, "wheel", wheel_semver
    elif repo_semver is not None:
        target_version, target_source, target_semver = repo_ver, "repo", repo_semver

    if target_semver is None or _compare_semver(plugin_semver, target_semver) >= 0:
        return {
            "status": "ok",
            "drift_detected": False,
            "plugin_json_path": str(target_plugin_json),
            "plugin_version": plugin_ver,
            "wheel_version": resolved_wheel_ver,
            "repo_version": repo_ver,
            "target_version": target_version,
            "target_source": target_source,
            "remediation": None,
            "alarms": [],
        }

    remediation = "auto-remediated by hooks/session_start.py or run: fractalpus install --mode copy --force"
    alarm = {
        "code": "PLUGIN_VERSION_DRIFT",
        "severity": _ADVISORY_SEVERITY,
        "detail": (
            f"Installed plugin version ({plugin_ver}) lags {target_source} version "
            f"({target_version}). Remediation: {remediation}"
        ),
        "remediation": remediation,
    }
    return {
        "status": "advisory",
        "drift_detected": True,
        "plugin_json_path": str(target_plugin_json),
        "plugin_version": plugin_ver,
        "wheel_version": resolved_wheel_ver,
        "repo_version": repo_ver,
        "target_version": target_version,
        "target_source": target_source,
        "remediation": remediation,
        "alarms": [alarm],
    }


def _collect_enabled_hook_commands(node: Any, out: list[str]) -> None:
    """Recursively collect ``command`` strings from enabled hook entries."""
    if isinstance(node, Mapping):
        if node.get("enabled") is False:
            return
        cmd = node.get("command")
        if isinstance(cmd, str):
            out.append(cmd)
        for key, value in node.items():
            if key == "command":
                continue
            _collect_enabled_hook_commands(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_enabled_hook_commands(item, out)


def check_compounding_hooks_unwired(
    repo_root: Path,
    *,
    hooks_dir: Path | None = None,
    hooks_json_path: Path | None = None,
    plugins_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Detect ``*_hook.py`` / ``*_guard.py`` files not referenced by enabled ``hooks.json`` commands."""
    root = Path(repo_root).expanduser()
    if hooks_dir is not None or hooks_json_path is not None:
        target_hooks_dir = (
            Path(hooks_dir).expanduser() if hooks_dir is not None else (root / "hooks")
        )
        target_hooks_json = (
            Path(hooks_json_path).expanduser()
            if hooks_json_path is not None
            else (root / "hooks.json")
        )
        no_dir_reason = "no_hooks_dir"
    elif plugins_dir is not None:
        plugin_dir = _resolve_fractalpus_plugin_dir(plugins_dir)
        target_hooks_dir = plugin_dir / "hooks"
        target_hooks_json = plugin_dir / "hooks.json"
        no_dir_reason = "no_plugin_installed"
    elif (root / "hooks").is_dir() and (root / "hooks.json").is_file():
        target_hooks_dir = root / "hooks"
        target_hooks_json = root / "hooks.json"
        no_dir_reason = "no_hooks_dir"
    else:
        plugin_dir = _resolve_fractalpus_plugin_dir(None)
        target_hooks_dir = plugin_dir / "hooks"
        target_hooks_json = plugin_dir / "hooks.json"
        no_dir_reason = "no_plugin_installed"
    hooks_json_exists = target_hooks_json.is_file()

    if not target_hooks_dir.is_dir():
        return {
            "status": "ok",
            "hooks_dir": str(target_hooks_dir),
            "hooks_json_path": str(target_hooks_json),
            "hooks_json_exists": hooks_json_exists,
            "discovered_hooks": [],
            "wired_hooks": [],
            "unwired_hooks": [],
            "remediation": None,
            "reason": no_dir_reason,
            "alarms": [],
        }

    discovered_hooks = sorted(
        entry.name
        for entry in target_hooks_dir.iterdir()
        if entry.is_file()
        and not entry.name.startswith("_")
        and (entry.name.endswith("_hook.py") or entry.name.endswith("_guard.py"))
    )

    hooks_data = _read_json_object(target_hooks_json)
    commands: list[str] = []
    if isinstance(hooks_data, Mapping):
        for value in hooks_data.values():
            if isinstance(value, Mapping) and value.get("enabled") is False:
                continue
            _collect_enabled_hook_commands(value, commands)

    wired_hooks: list[str] = []
    unwired_hooks: list[str] = []
    for name in discovered_hooks:
        pat = re.compile(rf"(?:^|[/\\ \t'\"]){re.escape(name)}(?:$|[\s'\"])")
        if any(pat.search(cmd) for cmd in commands):
            wired_hooks.append(name)
        else:
            unwired_hooks.append(name)

    if unwired_hooks:
        remediation = (
            "Register each unwired hook in hooks.json under the appropriate lifecycle event "
            "(or remove/rename obsolete files)."
        )
        alarm = {
            "code": "COMPOUNDING_HOOKS_UNWIRED",
            "severity": _ADVISORY_SEVERITY,
            "detail": (
                f"Unwired hook file(s) in {target_hooks_dir.name}/ not referenced in "
                f"{target_hooks_json.name}: {', '.join(unwired_hooks)}. "
                f"Remediation: {remediation}"
            ),
            "remediation": remediation,
        }
        return {
            "status": "advisory",
            "hooks_dir": str(target_hooks_dir),
            "hooks_json_path": str(target_hooks_json),
            "hooks_json_exists": hooks_json_exists,
            "discovered_hooks": discovered_hooks,
            "wired_hooks": wired_hooks,
            "unwired_hooks": unwired_hooks,
            "remediation": remediation,
            "alarms": [alarm],
        }

    return {
        "status": "ok",
        "hooks_dir": str(target_hooks_dir),
        "hooks_json_path": str(target_hooks_json),
        "hooks_json_exists": hooks_json_exists,
        "discovered_hooks": discovered_hooks,
        "wired_hooks": wired_hooks,
        "unwired_hooks": unwired_hooks,
        "remediation": None,
        "alarms": [],
    }


def _derive_health_state(
    *,
    jev_cfg: Mapping[str, Any],
    jev_live_check: Mapping[str, Any],
    astra_check: Mapping[str, Any] | None = None,
    config_keys_check: Mapping[str, Any],
    observer: Mapping[str, Any],
    topology_check: Mapping[str, Any] | None = None,
    cul_check: Mapping[str, Any] | None = None,
) -> str:
    """Derive a single canonical health state from ``HEALTH_STATES``."""
    obs_state = str(observer.get("health_state", "no_opportunity"))
    if obs_state == "telemetry_unknown":
        return "telemetry_unknown"
    if obs_state == "degraded":
        return "degraded"

    if isinstance(topology_check, Mapping) and topology_check.get("status") == "alarm":
        return "degraded"
    if isinstance(cul_check, Mapping) and cul_check.get("status") == "alarm":
        return "degraded"

    astra_map = astra_check if isinstance(astra_check, Mapping) else {}
    any_required = bool(jev_live_check.get("required")) or bool(astra_map.get("required"))
    if jev_cfg.get("enabled") is False and not any_required:
        return "disabled"

    if (
        jev_live_check.get("status") == "alarm"
        or astra_map.get("status") == "alarm"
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
    if int(jev_live_check.get("receipt_count", 0)) > 0 or int(astra_map.get("receipt_count", 0)) > 0:
        return "healthy"
    return "no_opportunity"


def _check_organ_activation(
    root: Path,
    *,
    fast_local_only: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Run runtime organ-activation audit and return (check_dict, alarms)."""
    if fast_local_only:
        return (
            {
                "status": "skipped",
                "available": True,
                "ok": True,
                "reason": "fast_local_only",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    root_cfg_exists = (root / "fractalpus.config.json").is_file()
    ops_cfg_path = root / ".ops" / "fractalpus.json"
    ops_cfg_exists = ops_cfg_path.is_file()
    if not root_cfg_exists and not ops_cfg_exists:
        return (
            {
                "status": "skipped",
                "available": True,
                "ok": True,
                "reason": "fractalpus.config.json not present",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    if ops_cfg_exists:
        try:
            ops_cfg = json.loads(ops_cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ops_cfg = None
        if isinstance(ops_cfg, Mapping):
            oa_cfg = ops_cfg.get("organ_activation_audit")
            if oa_cfg is False or (
                isinstance(oa_cfg, Mapping)
                and (
                    oa_cfg.get("enabled") is False
                    or oa_cfg.get("retired") is True
                    or str(oa_cfg.get("status") or "").strip().lower() in {"disabled", "retired"}
                )
            ):
                return (
                    {
                        "status": "skipped",
                        "available": True,
                        "ok": True,
                        "reason": "disabled_in_config",
                        "summary": {},
                        "failing_organs": [],
                        "dormant_organs": [],
                    },
                    [],
                )
            if not root_cfg_exists and not any(
                k in ops_cfg for k in ("adaptive_routing", "shift_budgets", "models")
            ):
                return (
                    {
                        "status": "skipped",
                        "available": True,
                        "ok": True,
                        "reason": "not_full_fractalpus_config",
                        "summary": {},
                        "failing_organs": [],
                        "dormant_organs": [],
                    },
                    [],
                )

    organ_activation_audit: Any | None = None
    _local_pkg_dir = Path(__file__).resolve().parent.parent / "fractalpus"
    _local_pkg_init = _local_pkg_dir / "__init__.py"
    if _local_pkg_init.is_file() and (_local_pkg_dir / "organ_activation_audit.py").is_file():
        _existing_pkg = sys.modules.get("fractalpus")
        _existing_file = getattr(_existing_pkg, "__file__", None) if _existing_pkg is not None else None
        _matches_local = False
        if _existing_file:
            try:
                _matches_local = Path(_existing_file).resolve() == _local_pkg_init.resolve()
            except OSError:
                _matches_local = False
        elif _existing_pkg is None:
            _pkg_spec = importlib.util.find_spec("fractalpus")
            if _pkg_spec is not None and _pkg_spec.origin:
                try:
                    _matches_local = Path(_pkg_spec.origin).resolve() == _local_pkg_init.resolve()
                except OSError:
                    _matches_local = False
        if not _matches_local:
            for _k in list(sys.modules.keys()):
                if _k == "fractalpus" or _k.startswith("fractalpus."):
                    sys.modules.pop(_k, None)
            _local_spec = importlib.util.spec_from_file_location(
                "fractalpus",
                _local_pkg_init,
                submodule_search_locations=[str(_local_pkg_dir)],
            )
            if _local_spec is not None and _local_spec.loader is not None:
                _local_pkg_mod = importlib.util.module_from_spec(_local_spec)
                sys.modules["fractalpus"] = _local_pkg_mod
                try:
                    _local_spec.loader.exec_module(_local_pkg_mod)
                except BaseException:
                    sys.modules.pop("fractalpus", None)
                    raise
    try:
        from fractalpus import organ_activation_audit as _mod

        organ_activation_audit = _mod
    except ImportError:
        organ_activation_audit = _load_sibling_loader().try_load_sibling_module(
            "organ_activation_audit",
            base_dir=_local_pkg_dir,
            cache_name="fractalpus.organ_activation_audit",
        )

    if organ_activation_audit is None:
        return (
            {
                "status": "unavailable",
                "ok": None,
                "error": "fractalpus.organ_activation_audit unavailable",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    try:
        report = organ_activation_audit.run_organ_activation_audit(
            repo_root=root,
            include_downstream_init=False,
        )
    except Exception as exc:
        return (
            {
                "status": "error",
                "ok": None,
                "error": f"{type(exc).__name__}: {exc}",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    failing_verdicts = getattr(
        organ_activation_audit,
        "FAILING_VERDICTS",
        frozenset({"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}),
    )
    failing_organs: list[str] = []
    dormant_organs: list[str] = []
    alarms: list[dict[str, str]] = []

    raw_organs = report.get("organs")
    if isinstance(raw_organs, Sequence) and not isinstance(raw_organs, (str, bytes)):
        for organ in raw_organs:
            if not isinstance(organ, Mapping):
                continue
            organ_id = str(organ.get("id") or "unknown").strip()
            verdict = str(organ.get("verdict") or "").strip().upper()
            reason = str(organ.get("reason") or "").strip()
            suffix = f": {reason}" if reason else ""
            if verdict in failing_verdicts:
                failing_organs.append(organ_id)
                alarms.append(
                    {
                        "code": "ORGAN_ACTIVATION_FAILED",
                        "severity": "alarm",
                        "detail": f"Organ '{organ_id}' verdict={verdict}{suffix}",
                    }
                )
            elif verdict == "DORMANT":
                dormant_organs.append(organ_id)
                alarms.append(
                    {
                        "code": "ORGAN_DORMANT",
                        "severity": _ADVISORY_SEVERITY,
                        "detail": f"Organ '{organ_id}' verdict=DORMANT{suffix}",
                    }
                )

    raw_failing = report.get("failing_organs")
    if isinstance(raw_failing, Sequence) and not isinstance(raw_failing, (str, bytes)):
        for item in raw_failing:
            organ_id = str(item or "").strip()
            if not organ_id or organ_id in failing_organs:
                continue
            failing_organs.append(organ_id)
            alarms.append(
                {
                    "code": "ORGAN_ACTIVATION_FAILED",
                    "severity": "alarm",
                    "detail": f"Organ '{organ_id}' failed runtime activation audit",
                }
            )

    has_failing_alarm = any(a.get("code") == "ORGAN_ACTIVATION_FAILED" for a in alarms)
    if not report.get("ok", True) and not has_failing_alarm:
        alarms.append(
            {
                "code": "ORGAN_ACTIVATION_FAILED",
                "severity": "alarm",
                "detail": "Organ runtime activation audit reported ok=False",
            }
        )
        has_failing_alarm = True

    summary = dict(report.get("summary") or {}) if isinstance(report.get("summary"), Mapping) else {}
    status = "alarm" if (failing_organs or has_failing_alarm) else ("warning" if dormant_organs else "ok")
    check: dict[str, Any] = {
        "status": status,
        "ok": False if (failing_organs or has_failing_alarm) else bool(report.get("ok", True)),
        "summary": summary,
        "failing_organs": failing_organs,
        "dormant_organs": dormant_organs,
    }
    return check, alarms


def _check_borax_stub_audit(root: Path) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Run Borax anti-stub and wiring audit and return (check_dict, alarms)."""
    _borax_stub_audit = _import_sibling_script("borax_stub_audit")

    try:
        report = _borax_stub_audit.run_borax_stub_audit(root)
    except Exception as exc:
        return (
            {
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "total_modules": 0,
                "wired_live": 0,
                "dead_shelfware": 0,
                "p0_count": 0,
                "p1_count": 0,
                "alarms_by_class": {},
            },
            [],
        )

    summary = dict(report.summary)
    p0_count = int(summary.get("p0_count", 0))
    p1_count = int(summary.get("p1_count", 0))
    check = {
        "status": "alarm" if p0_count > 0 else "ok",
        "total_modules": int(summary.get("total_modules", 0)),
        "wired_live": int(summary.get("wired_live", 0)),
        "dead_shelfware": int(summary.get("dead_shelfware", 0)),
        "p0_count": p0_count,
        "p1_count": p1_count,
        "alarms_by_class": dict(summary.get("alarms_by_class", {})),
    }
    alarms: list[dict[str, str]] = []
    if p0_count > 0:
        alarms.append(
            {
                "code": "BORAX_P0_STUB_DETECTED",
                "severity": "critical",
                "detail": (
                    f"Borax stub audit detected {p0_count} P0 stub/wiring alarm(s) "
                    f"({p1_count} P1, {check['dead_shelfware']}/{check['total_modules']} dead shelfware)."
                ),
            }
        )
    return check, alarms


def _parse_numeric_ts(value: Any) -> float | None:
    """Return a float timestamp if ``value`` is a non-bool int/float, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _check_registry_entry_staleness(
    entry_id: str,
    entry: Mapping[str, Any],
    *,
    rel_path: str,
    now: float,
    max_stale_age_s: float,
) -> dict[str, Any] | None:
    """Return a stale finding dict if ``entry`` has an expired timestamp field."""
    ts_keys = ("heartbeat_ts", "last_heartbeat_ts", "last_seen_ts", "updated_at", "recorded_at", "ts")
    ts_val: float | None = None
    for key in ts_keys:
        if key in entry:
            ts_val = _parse_numeric_ts(entry.get(key))
            if ts_val is not None:
                break
    if ts_val is None:
        return None
    age_s = now - ts_val
    if age_s > max_stale_age_s:
        return {
            "kind": "stale_registry_entry",
            "path": rel_path,
            "entry": entry_id,
            "age_s": round(age_s, 1),
            "detail": (
                f"Registry entry {entry_id!r} in {rel_path} is stale "
                f"({round(age_s, 1)}s > {max_stale_age_s}s)."
            ),
        }
    return None


def check_registry_worktree_hygiene(
    repo_root: Path | str | None = None,
    *,
    max_stale_age_s: float = 86400.0,
    now_ts: float | None = None,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Advisory, fail-open check for stale ``.ops/*registry*.json`` entries and orphaned git worktrees."""
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    ops_dir = root / ".ops"
    now = float(now_ts) if now_ts is not None else time.time()
    max_age = float(max_stale_age_s)

    findings: list[dict[str, Any]] = []
    stale_count = 0
    corrupt_count = 0
    orphaned_count = 0
    git_skipped = bool(fast_local_only)

    try:
        if ops_dir.is_dir():
            for reg_path in sorted(ops_dir.glob("*registry*.json")):
                if not reg_path.is_file():
                    continue
                rel_path = f".ops/{reg_path.name}"
                try:
                    payload = json.loads(reg_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, TypeError) as exc:
                    corrupt_count += 1
                    findings.append(
                        {
                            "kind": "corrupt_registry",
                            "path": rel_path,
                            "detail": f"Unreadable or corrupt registry JSON {rel_path}: {type(exc).__name__}.",
                        }
                    )
                    continue

                if isinstance(payload, dict):
                    container = payload.get("entries")
                    if isinstance(container, dict):
                        items: list[tuple[str, Any]] = [
                            (str(k), v) for k, v in container.items()
                        ]
                    elif isinstance(container, list):
                        items = [
                            (str(v.get("id") or v.get("name") or i), v)
                            for i, v in enumerate(container)
                            if isinstance(v, Mapping)
                        ]
                    else:
                        top_finding = _check_registry_entry_staleness(
                            reg_path.stem,
                            payload,
                            rel_path=rel_path,
                            now=now,
                            max_stale_age_s=max_age,
                        )
                        if top_finding is not None:
                            stale_count += 1
                            findings.append(top_finding)
                            items = []
                        else:
                            items = [
                                (str(k), v)
                                for k, v in payload.items()
                                if isinstance(v, Mapping)
                            ]
                    for entry_id, entry_val in items:
                        if not isinstance(entry_val, Mapping):
                            continue
                        finding = _check_registry_entry_staleness(
                            entry_id,
                            entry_val,
                            rel_path=rel_path,
                            now=now,
                            max_stale_age_s=max_age,
                        )
                        if finding is not None:
                            stale_count += 1
                            findings.append(finding)
                elif isinstance(payload, list):
                    for i, entry_val in enumerate(payload):
                        if not isinstance(entry_val, Mapping):
                            continue
                        entry_id = str(entry_val.get("id") or entry_val.get("name") or i)
                        finding = _check_registry_entry_staleness(
                            entry_id,
                            entry_val,
                            rel_path=rel_path,
                            now=now,
                            max_stale_age_s=max_age,
                        )
                        if finding is not None:
                            stale_count += 1
                            findings.append(finding)
    except OSError:
        pass

    if not fast_local_only:
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "worktree", "list", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
            )
            if proc.returncode != 0:
                git_skipped = True
            else:
                current_wt: str | None = None
                current_prunable = False
                lines = proc.stdout.splitlines() + [""]
                for line in lines:
                    if not line.strip():
                        if current_wt is not None:
                            wt_path = Path(current_wt)
                            if current_prunable or not wt_path.exists():
                                orphaned_count += 1
                                reason = "prunable" if current_prunable else "missing on disk"
                                findings.append(
                                    {
                                        "kind": "orphaned_worktree",
                                        "path": current_wt,
                                        "detail": f"Orphaned git worktree ({reason}): {current_wt}.",
                                    }
                                )
                        current_wt = None
                        current_prunable = False
                    elif line.startswith("worktree "):
                        current_wt = line[len("worktree ") :].strip()
                    elif line.startswith("prunable"):
                        current_prunable = True
        except (OSError, subprocess.TimeoutExpired, ValueError):
            git_skipped = True

    alarms: list[dict[str, str]] = []
    if findings:
        alarms.append(
            {
                "code": "REGISTRY_WORKTREE_HYGIENE",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"Hygiene advisory: {stale_count} stale registry entry(ies), "
                    f"{corrupt_count} corrupt registry file(s), "
                    f"{orphaned_count} orphaned worktree(s)."
                ),
            }
        )

    return {
        "status": _ADVISORY_SEVERITY if findings else "ok",
        "severity": _ADVISORY_SEVERITY,
        "stale_registry_count": stale_count,
        "corrupt_registry_count": corrupt_count,
        "orphaned_worktree_count": orphaned_count,
        "git_skipped": git_skipped,
        "findings": findings,
        "alarms": alarms,
    }


JEV_OUTCOMES_FILENAME = "jev_outcomes.jsonl"
JEV_THRESHOLDS_FILENAME = "jev_thresholds.json"
CANONICAL_JEV_LABELS: tuple[str, ...] = (
    "reread_spool_occurred",
    "defect_confirmed_fixed",
    "audit_false_positive",
    "merge_regression",
)
_CALIBRATION_ADVISORY_MIN_N = 10
_CALIBRATION_AUTOTUNE_MIN_N = 20
_CALIBRATION_IMPROVEMENT_MIN = 0.02
_CALIBRATION_REQUIRED_WINDOWS = 2
_CALIBRATION_MAX_STEP_DELTA = 0.05
_CALIBRATION_THRESHOLD_MIN = 0.25
_CALIBRATION_THRESHOLD_MAX = 0.85
_CALIBRATION_ROLLBACK_DEGRADATION = 0.05
_CALIBRATION_ROLLBACK_WINDOW = 20
_CALIBRATION_DEFAULT_THRESHOLD = 0.50
_CALIBRATION_EXPIRY_DAYS = 30
_CALIBRATION_MAX_QUARANTINE_SAMPLES = 20


def _import_evolve_calibration() -> tuple[Any, Any, Any]:
    """Import ``brier_score``, ``ece_10bin``, ``CalibrationStore`` robustly."""
    mod: Any = None
    try:
        mod = importlib.import_module("fractalpus.evolve_calibration")
    except ImportError:
        repo_root = Path(__file__).resolve().parent.parent
        mod_path = repo_root / "fractalpus" / "evolve_calibration.py"
        if mod_path.is_file():
            try:
                spec = importlib.util.spec_from_file_location(
                    "fractalpus._evolve_calibration_fallback", mod_path
                )
                if spec is not None and spec.loader is not None:
                    loaded = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(loaded)
                    mod = loaded
            except Exception:
                mod = None
    brier_fn = getattr(mod, "brier_score", None) if mod is not None else None
    ece_fn = getattr(mod, "ece_10bin", None) if mod is not None else None
    store_cls = getattr(mod, "CalibrationStore", None) if mod is not None else None
    return brier_fn, ece_fn, store_cls


def _fallback_brier_score(probs: Sequence[float], labels: Sequence[int]) -> float:
    """Mean squared error between predicted probabilities and binary labels."""
    if not probs or len(probs) != len(labels):
        return 0.0
    return sum((float(p) - float(y)) ** 2 for p, y in zip(probs, labels)) / len(probs)


def _fallback_ece_10bin(
    probs: Sequence[float],
    labels: Sequence[int],
) -> tuple[float, list[dict[str, Any]]]:
    """Compute 10-bin Expected Calibration Error and reliability diagram bins."""
    n = len(probs)
    bins: list[dict[str, Any]] = []
    for b in range(10):
        lo = b / 10.0
        hi = (b + 1) / 10.0
        if b == 9:
            idxs = [i for i, p in enumerate(probs) if lo <= p <= hi]
        else:
            idxs = [i for i, p in enumerate(probs) if lo <= p < hi]
        count = len(idxs)
        if count == 0:
            bins.append(
                {
                    "bin": b,
                    "low": round(lo, 2),
                    "high": round(hi, 2),
                    "count": 0,
                    "avg_prob": None,
                    "avg_label": None,
                    "gap": 0.0,
                }
            )
        else:
            avg_p = sum(probs[i] for i in idxs) / count
            avg_y = sum(labels[i] for i in idxs) / count
            bins.append(
                {
                    "bin": b,
                    "low": round(lo, 2),
                    "high": round(hi, 2),
                    "count": count,
                    "avg_prob": round(avg_p, 6),
                    "avg_label": round(avg_y, 6),
                    "gap": round(abs(avg_p - avg_y), 6),
                }
            )
    ece = sum((b["count"] / n) * b["gap"] for b in bins) if n > 0 else 0.0
    return round(ece, 6), bins


def _normalize_ece_result(
    raw: Any,
    probs: Sequence[float],
    labels: Sequence[int],
) -> tuple[float, list[dict[str, Any]]]:
    """Normalize ``ece_10bin`` output whether float, ``(ece, bins)`` tuple, or dict."""
    if isinstance(raw, tuple) and len(raw) == 2:
        ece_val, bins_val = raw
        if (
            not isinstance(ece_val, bool)
            and isinstance(ece_val, (int, float))
            and math.isfinite(float(ece_val))
        ):
            return round(float(ece_val), 6), (
                list(bins_val) if isinstance(bins_val, Sequence) else []
            )
    if isinstance(raw, Mapping):
        ece_val = raw.get("ece", 0.0)
        bins_val = raw.get("bins", [])
        if (
            not isinstance(ece_val, bool)
            and isinstance(ece_val, (int, float))
            and math.isfinite(float(ece_val))
        ):
            return round(float(ece_val), 6), (
                list(bins_val) if isinstance(bins_val, Sequence) else []
            )
    if (
        not isinstance(raw, bool)
        and isinstance(raw, (int, float))
        and math.isfinite(float(raw))
    ):
        _, bins_val = _fallback_ece_10bin(probs, labels)
        return round(float(raw), 6), bins_val
    return _fallback_ece_10bin(probs, labels)


def _validate_outcome_probability(raw: Any) -> tuple[float | None, str | None]:
    """Validate predicted probability; reject ``bool`` FIRST, then NaN/Inf/non-numeric/out-of-range."""
    if isinstance(raw, bool):
        return None, "probability_is_bool"
    if not isinstance(raw, (int, float)):
        return None, f"probability_non_numeric:{type(raw).__name__}"
    try:
        val = float(raw)
    except OverflowError:
        return None, "probability_overflow"
    if not math.isfinite(val):
        return None, f"probability_non_finite:{val}"
    if val < 0.0 or val > 1.0:
        return None, f"probability_out_of_range:{val}"
    return val, None


def _validate_outcome_label(raw: Any) -> tuple[int | None, str | None]:
    """Validate ground-truth binary label ``y_true`` in ``{0, 1}`` (rejecting ``bool``)."""
    if isinstance(raw, bool):
        return None, "y_true_is_bool"
    if not isinstance(raw, (int, float)):
        return None, f"y_true_non_numeric:{type(raw).__name__}"
    try:
        val = float(raw)
    except OverflowError:
        return None, "y_true_overflow"
    if not math.isfinite(val):
        return None, f"y_true_non_finite:{val}"
    if val not in (0.0, 1.0):
        return None, f"y_true_not_binary:{raw}"
    return int(val), None


def _suggest_calibrated_threshold(
    probs: Sequence[float],
    labels: Sequence[int],
) -> float:
    """Select threshold in ``[0.25, 0.85]`` maximizing Youden's J (ties -> nearest 0.50)."""
    best_t = _CALIBRATION_DEFAULT_THRESHOLD
    best_j = -1.0
    pos_total = sum(labels)
    neg_total = len(labels) - pos_total
    if pos_total == 0 or neg_total == 0:
        return best_t
    step = 0.05
    cand = _CALIBRATION_THRESHOLD_MIN
    while cand <= _CALIBRATION_THRESHOLD_MAX + 1e-9:
        t = round(cand, 2)
        tp = sum(1 for p, y in zip(probs, labels) if p >= t and y == 1)
        fp = sum(1 for p, y in zip(probs, labels) if p >= t and y == 0)
        tpr = tp / pos_total
        fpr = fp / neg_total
        j = tpr - fpr
        if j > best_j + 1e-9 or (
            abs(j - best_j) <= 1e-9
            and abs(t - _CALIBRATION_DEFAULT_THRESHOLD)
            < abs(best_t - _CALIBRATION_DEFAULT_THRESHOLD)
        ):
            best_j = j
            best_t = t
        cand += step
    return max(_CALIBRATION_THRESHOLD_MIN, min(_CALIBRATION_THRESHOLD_MAX, best_t))


def _check_jev_calibration(
    ops_dir: Path,
    *,
    now_ts: float | None = None,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Evaluate Jev outcome calibration over ``.ops/jev_outcomes.jsonl`` (schema v3.0.0)."""
    brier_fn, ece_fn, _store_cls = _import_evolve_calibration()
    compute_brier = brier_fn if callable(brier_fn) else _fallback_brier_score
    evolve_imported = callable(brier_fn) and callable(ece_fn)

    outcomes_path = ops_dir / JEV_OUTCOMES_FILENAME
    thresholds_path = ops_dir / JEV_THRESHOLDS_FILENAME
    exists = outcomes_path.is_file()
    rows = _read_jsonl_objects(outcomes_path) if exists else []

    now_val = float(now_ts) if now_ts is not None else time.time()
    expiry_iso = (
        datetime.fromtimestamp(now_val, tz=timezone.utc)
        + timedelta(days=_CALIBRATION_EXPIRY_DAYS)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    valid_count = 0
    quarantined_count = 0
    quarantined_samples: list[dict[str, Any]] = []
    grouped: dict[tuple[str, str], tuple[list[float], list[int]]] = {}

    for idx, rec in enumerate(rows):
        raw_p = rec.get("p")
        if "p" not in rec:
            for alt_key in ("prob", "predicted_prob", "confidence"):
                if alt_key in rec:
                    raw_p = rec.get(alt_key)
                    break
        p_val, p_err = _validate_outcome_probability(raw_p)
        if p_err is not None or p_val is None:
            quarantined_count += 1
            if len(quarantined_samples) < _CALIBRATION_MAX_QUARANTINE_SAMPLES:
                quarantined_samples.append(
                    {
                        "row_index": idx,
                        "status": "SUSPICIOUS",
                        "reason": p_err or "invalid_probability",
                    }
                )
            continue

        raw_y = rec.get("y_true")
        y_val, y_err = _validate_outcome_label(raw_y)
        if y_err is not None or y_val is None:
            quarantined_count += 1
            if len(quarantined_samples) < _CALIBRATION_MAX_QUARANTINE_SAMPLES:
                quarantined_samples.append(
                    {
                        "row_index": idx,
                        "status": "SUSPICIOUS",
                        "reason": y_err or "invalid_y_true",
                    }
                )
            continue

        caller_scope = (
            str(rec.get("caller_scope") or rec.get("scope") or "default").strip()
            or "default"
        )
        label_type = (
            str(rec.get("label_type") or rec.get("label_name") or "unknown").strip()
            or "unknown"
        )
        key = (caller_scope, label_type)
        bucket = grouped.setdefault(key, ([], []))
        bucket[0].append(p_val)
        bucket[1].append(y_val)
        valid_count += 1

    existing_thresholds_doc = _read_json_object(thresholds_path) or {}
    raw_entries = existing_thresholds_doc.get("thresholds")
    threshold_entries: dict[str, dict[str, Any]] = (
        {
            str(k): dict(v)
            for k, v in raw_entries.items()
            if isinstance(v, Mapping)
        }
        if isinstance(raw_entries, Mapping)
        else {}
    )

    groups_out: dict[str, dict[str, Any]] = {}
    advisories: list[dict[str, Any]] = []
    tuned_keys: list[str] = []
    rolled_back_keys: list[str] = []
    thresholds_dirty = False
    alarms: list[dict[str, str]] = []

    for (caller_scope, label_type), (probs, labels) in sorted(grouped.items()):
        n = len(probs)
        key_str = f"{caller_scope}:{label_type}"
        try:
            raw_brier = compute_brier(probs, labels)
            brier = round(float(raw_brier), 6)
        except Exception:
            brier = round(_fallback_brier_score(probs, labels), 6)

        if callable(ece_fn):
            try:
                raw_ece = ece_fn(probs, labels)
                ece, reliability_bins = _normalize_ece_result(raw_ece, probs, labels)
            except Exception:
                ece, reliability_bins = _fallback_ece_10bin(probs, labels)
        else:
            ece, reliability_bins = _fallback_ece_10bin(probs, labels)

        suggested = _suggest_calibrated_threshold(probs, labels)
        advisory_eligible = n >= _CALIBRATION_ADVISORY_MIN_N
        autotune_eligible = n >= _CALIBRATION_AUTOTUNE_MIN_N

        existing = dict(threshold_entries.get(key_str, {}))
        current_threshold = existing.get("threshold", _CALIBRATION_DEFAULT_THRESHOLD)
        if (
            isinstance(current_threshold, bool)
            or not isinstance(current_threshold, (int, float))
            or not math.isfinite(float(current_threshold))
        ):
            current_threshold = _CALIBRATION_DEFAULT_THRESHOLD
        current_threshold = max(
            _CALIBRATION_THRESHOLD_MIN,
            min(_CALIBRATION_THRESHOLD_MAX, float(current_threshold)),
        )
        baseline_threshold = existing.get("baseline_threshold", current_threshold)
        if (
            isinstance(baseline_threshold, bool)
            or not isinstance(baseline_threshold, (int, float))
            or not math.isfinite(float(baseline_threshold))
        ):
            baseline_threshold = current_threshold
        baseline_threshold = max(
            _CALIBRATION_THRESHOLD_MIN,
            min(_CALIBRATION_THRESHOLD_MAX, float(baseline_threshold)),
        )

        tuned = bool(existing.get("tuned", False))
        rolled_back = False

        if advisory_eligible:
            advisories.append(
                {
                    "key": key_str,
                    "caller_scope": caller_scope,
                    "label_type": label_type,
                    "n": n,
                    "brier_score": brier,
                    "ece": ece,
                    "current_threshold": round(current_threshold, 4),
                    "suggested_threshold": round(suggested, 4),
                }
            )

        if autotune_eligible:
            tuned_at_n_raw = existing.get("tuned_at_n")
            post_base_raw = existing.get("post_tune_baseline_brier")
            # Auto-rollback if rolling Brier degrades > 0.05 over the next 20 outcomes.
            if (
                tuned
                and not isinstance(tuned_at_n_raw, bool)
                and isinstance(tuned_at_n_raw, (int, float))
                and not isinstance(post_base_raw, bool)
                and isinstance(post_base_raw, (int, float))
                and n >= int(tuned_at_n_raw) + _CALIBRATION_ROLLBACK_WINDOW
            ):
                start_idx = int(tuned_at_n_raw)
                end_idx = start_idx + _CALIBRATION_ROLLBACK_WINDOW
                post_brier = _fallback_brier_score(
                    probs[start_idx:end_idx],
                    labels[start_idx:end_idx],
                )
                degradation = post_brier - float(post_base_raw)
                if degradation > _CALIBRATION_ROLLBACK_DEGRADATION:
                    rolled_back = True
                    tuned = False
                    threshold_entries[key_str] = {
                        "threshold": round(baseline_threshold, 4),
                        "baseline_threshold": round(baseline_threshold, 4),
                        "tuned": False,
                        "rolled_back": True,
                        "consecutive_improved_windows": 0,
                        "last_window_brier": round(post_brier, 6),
                        "provenance": {
                            "reason": (
                                f"auto_rollback: rolling Brier degraded "
                                f"{degradation:.4f} > {_CALIBRATION_ROLLBACK_DEGRADATION} "
                                f"over {_CALIBRATION_ROLLBACK_WINDOW} outcomes"
                            ),
                            "expiry": expiry_iso,
                            "superseded_by": None,
                        },
                    }
                    rolled_back_keys.append(key_str)
                    thresholds_dirty = True
                    current_threshold = baseline_threshold

            if not rolled_back:
                half = _CALIBRATION_AUTOTUNE_MIN_N // 2
                prev_win_probs = probs[-(2 * half) : -half]
                prev_win_labels = labels[-(2 * half) : -half]
                curr_win_probs = probs[-half:]
                curr_win_labels = labels[-half:]
                prev_brier = _fallback_brier_score(prev_win_probs, prev_win_labels)
                curr_brier = _fallback_brier_score(curr_win_probs, curr_win_labels)
                improvement = prev_brier - curr_brier

                consec_raw = existing.get("consecutive_improved_windows", 0)
                consec = (
                    int(consec_raw)
                    if isinstance(consec_raw, int) and not isinstance(consec_raw, bool)
                    else 0
                )
                if improvement >= _CALIBRATION_IMPROVEMENT_MIN:
                    consec += 1
                else:
                    consec = 0

                if consec >= _CALIBRATION_REQUIRED_WINDOWS:
                    delta = max(
                        -_CALIBRATION_MAX_STEP_DELTA,
                        min(_CALIBRATION_MAX_STEP_DELTA, suggested - current_threshold),
                    )
                    new_threshold = round(
                        max(
                            _CALIBRATION_THRESHOLD_MIN,
                            min(_CALIBRATION_THRESHOLD_MAX, current_threshold + delta),
                        ),
                        4,
                    )
                    threshold_entries[key_str] = {
                        "threshold": new_threshold,
                        "baseline_threshold": round(baseline_threshold, 4),
                        "tuned": True,
                        "rolled_back": False,
                        "tuned_at_n": n,
                        "post_tune_baseline_brier": round(curr_brier, 6),
                        "consecutive_improved_windows": consec,
                        "last_window_brier": round(curr_brier, 6),
                        "provenance": {
                            "reason": (
                                f"auto_tuned: Brier improved {improvement:.4f} >= "
                                f"{_CALIBRATION_IMPROVEMENT_MIN} across {consec} "
                                f"consecutive windows (delta={new_threshold - current_threshold:+.4f})"
                            ),
                            "expiry": expiry_iso,
                            "superseded_by": None,
                        },
                    }
                    tuned_keys.append(key_str)
                    thresholds_dirty = True
                    current_threshold = new_threshold
                    tuned = True
                elif key_str in threshold_entries:
                    updated_entry = dict(threshold_entries[key_str])
                    updated_entry["consecutive_improved_windows"] = consec
                    updated_entry["last_window_brier"] = round(curr_brier, 6)
                    threshold_entries[key_str] = updated_entry

        groups_out[key_str] = {
            "caller_scope": caller_scope,
            "label_type": label_type,
            "is_canonical_label": label_type in CANONICAL_JEV_LABELS,
            "n": n,
            "brier_score": brier,
            "ece": ece,
            "reliability_diagram": reliability_bins,
            "advisory_eligible": advisory_eligible,
            "autotune_eligible": autotune_eligible,
            "current_threshold": round(current_threshold, 4),
            "suggested_threshold": round(suggested, 4),
            "tuned": tuned,
            "rolled_back": rolled_back,
        }

    if thresholds_dirty:
        payload = {
            "schema_version": "3.0.0",
            "updated_at": datetime.fromtimestamp(now_val, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
            "thresholds": dict(sorted(threshold_entries.items())),
        }
        try:
            thresholds_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = thresholds_path.with_name(
                f".{thresholds_path.name}.{os.getpid()}.tmp"
            )
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, thresholds_path)
        except OSError:
            thresholds_dirty = False

    if not exists or len(rows) == 0:
        status = "no_opportunity"
    elif quarantined_count > 0:
        status = "advisory"
    elif advisories:
        status = "advisory"
    else:
        status = "ok"

    return (
        {
            "status": status,
            "schema_version": "3.0.0",
            "outcomes_path": str(outcomes_path),
            "outcomes_exists": exists,
            "thresholds_path": str(thresholds_path),
            "total_rows": len(rows),
            "valid_count": valid_count,
            "quarantined_count": quarantined_count,
            "quarantine_status": "SUSPICIOUS" if quarantined_count > 0 else "CLEAN",
            "quarantined_samples": quarantined_samples,
            "canonical_labels": list(CANONICAL_JEV_LABELS),
            "groups": groups_out,
            "advisories": advisories,
            "tuned_keys": tuned_keys,
            "rolled_back_keys": rolled_back_keys,
            "thresholds_updated": thresholds_dirty,
            "evolve_calibration_imported": evolve_imported,
        },
        alarms,
    )


def _load_ci_failure_triage() -> Any | None:
    """Load sibling ``scripts/ci_failure_triage.py`` without mutating ``sys.path``."""
    return _load_sibling_loader().try_load_sibling_module(
        "ci_failure_triage",
        base_dir=Path(__file__).resolve().parent,
    )


def _load_train_state() -> Any | None:
    """Load ``fractalpus.train_state`` without clobbering ``sys.modules``."""
    existing = sys.modules.get("fractalpus.train_state")
    if existing is not None:
        return existing
    try:
        return importlib.import_module("fractalpus.train_state")
    except Exception:
        return _load_sibling_loader().try_load_sibling_module(
            "train_state",
            base_dir=Path(__file__).resolve().parent.parent / "fractalpus",
            cache_name="fractalpus.train_state",
        )


def _atomic_write_json_file(target_path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON to ``target_path`` using mkstemp + fsync + os.replace."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target_path.parent),
        prefix=f".{target_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp_path), str(target_path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _append_jsonl_fsync(target_path: Path, record: Mapping[str, Any]) -> None:
    """Append one JSONL line to ``target_path`` with flush + fsync."""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with target_path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


_INACTIVE_SHIFT_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "done", "completed"}
)
_PR_FAILING_CONCLUSIONS: frozenset[str] = frozenset(
    {
        "FAILURE",
        "TIMED_OUT",
        "CANCELLED",
        "ACTION_REQUIRED",
        "STARTUP_FAILURE",
        "ERROR",
        "STALE",
    }
)
_PR_PASSING_CONCLUSIONS: frozenset[str] = frozenset(
    {"SUCCESS", "NEUTRAL", "SKIPPED"}
)
_PR_FAILING_STATES: frozenset[str] = frozenset({"FAILURE", "ERROR"})
_PR_PASSING_STATES: frozenset[str] = frozenset({"SUCCESS"})
_PR_TICKET_RE = re.compile(r"#(\d+)\b")
_MERGE_TRAIN_ROLE_RE = re.compile(r"merge[-_\s]?train|\btrain\b", re.IGNORECASE)
_GH_RUN_ID_RE = re.compile(r"/runs/(\d+)")
_OWNER_LEVEL_PRIORITY: dict[str, int] = {"L2": 0, "L1": 1, "L3": 2, "L4": 3, "L0": 4}
_RADAR_ALERTS_FILENAME = "friction_radar_alerts.jsonl"


def _normalize_match_token(raw: Any) -> str:
    """Normalize branch/slug/slot strings for separator-insensitive matching."""
    text = str(raw or "").strip().lower()
    if not text:
        return ""
    return re.sub(r"[-_/\\]+", "-", text).strip("-")


def _parse_any_ts(raw: Any) -> float | None:
    """Parse an ISO-8601 string or epoch numeric value into a UTC timestamp."""
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        ts = _parse_iso_utc(raw)
        if ts is not None:
            return ts
        try:
            val = float(raw.strip())
            return val if math.isfinite(val) else None
        except ValueError:
            return None
    return None


def _load_shift_cards_for_radar(
    repo_root: Path | str,
    shifts_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Load active shift cards for Friction Radar without touching host state in tests.

    When ``shifts_dir`` is explicitly provided, scans ONLY that directory.
    Otherwise scans ``<repo_root>/.ops/shifts`` plus any ``paths.shifts_dir`` or
    ``paths.ops_runtime_dir/shifts`` configured in ``<repo_root>/.ops/fractalpus.json``.
    """
    root = Path(repo_root).expanduser()
    candidate_dirs: list[Path] = []
    if shifts_dir is not None:
        candidate_dirs.append(Path(shifts_dir).expanduser())
    else:
        candidate_dirs.append(root / ".ops" / "shifts")
        cfg = _read_json_object(root / ".ops" / "fractalpus.json")
        paths_cfg = cfg.get("paths") if isinstance(cfg, Mapping) and isinstance(cfg.get("paths"), Mapping) else {}
        raw_shifts_dir = str(paths_cfg.get("shifts_dir") or "").strip()
        if raw_shifts_dir:
            p = Path(raw_shifts_dir).expanduser()
            candidate_dirs.append(p if p.is_absolute() else (root / p))
        raw_runtime_dir = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_runtime_dir:
            p = Path(raw_runtime_dir).expanduser()
            base = p if p.is_absolute() else (root / p)
            candidate_dirs.append(base / "shifts")

    seen_dirs: set[str] = set()
    seen_cards: set[str] = set()
    cards: list[dict[str, Any]] = []

    for directory in candidate_dirs:
        if not directory.is_dir():
            continue
        try:
            dir_key = os.path.normcase(str(directory.resolve()))
        except OSError:
            dir_key = os.path.normcase(str(directory))
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)

        card_paths: list[Path] = []
        try:
            for entry in sorted(directory.iterdir(), key=lambda p: p.name):
                if entry.name.startswith("."):
                    continue
                if entry.is_file() and entry.suffix.lower() == ".json":
                    if entry.name.lower() == "done.json":
                        continue
                    card_paths.append(entry)
                elif entry.is_dir():
                    for sub in sorted(entry.iterdir(), key=lambda p: p.name):
                        if sub.name.startswith(".") or not sub.is_file():
                            continue
                        if sub.suffix.lower() == ".json" and sub.name.lower() != "done.json":
                            card_paths.append(sub)
        except OSError:
            continue

        for card_path in card_paths:
            try:
                ckey = os.path.normcase(str(card_path.resolve()))
            except OSError:
                ckey = os.path.normcase(str(card_path))
            if ckey in seen_cards:
                continue
            seen_cards.add(ckey)

            rec = _read_json_object(card_path)
            if rec is None:
                continue
            if _is_retired_record(rec):
                continue
            status = str(rec.get("status") or "").strip().lower()
            if status in _INACTIVE_SHIFT_STATUSES:
                continue
            if rec.get("retired") is True or rec.get("archived") is True:
                continue
            done_sentinel = str(rec.get("done_sentinel") or "").strip()
            if done_sentinel:
                sp = Path(done_sentinel).expanduser()
                if sp.exists() or (not sp.is_absolute() and (root / sp).exists()):
                    continue
            if card_path.parent != directory and (card_path.parent / "DONE.json").is_file():
                continue
            output_dir_raw = str(rec.get("output_dir") or "").strip()
            if output_dir_raw:
                out_dir = Path(output_dir_raw).expanduser()
                if not out_dir.is_absolute():
                    out_dir = root / out_dir
                if (out_dir / "DONE.json").is_file():
                    continue

            try:
                mtime = float(card_path.stat().st_mtime)
            except OSError:
                mtime = 0.0
            card_copy = dict(rec)
            card_copy["_card_path"] = str(card_path)
            card_copy["_card_mtime"] = mtime
            cards.append(card_copy)

    return cards


def _resolve_pr_owner_cid(
    pr_data: Mapping[str, Any],
    shift_cards: Sequence[Mapping[str, Any]],
    l0_cid: str = "",
) -> str:
    """Resolve the owning L2/L1 conversation_id for a PR, falling back to ``l0_cid``."""
    pr_num = _safe_int(pr_data.get("number"))
    if pr_num is None:
        pr_num = _safe_int(pr_data.get("pr_number"))

    ticket_nums: set[int] = set()
    for field in ("title", "body"):
        text = str(pr_data.get(field) or "")
        for m in _PR_TICKET_RE.finditer(text):
            try:
                ticket_nums.add(int(m.group(1)))
            except ValueError:
                continue

    head_ref = str(pr_data.get("headRefName") or pr_data.get("branch") or "").strip()
    head_norm = _normalize_match_token(head_ref)
    head_slug = _normalize_match_token(head_ref.split("/")[-1]) if head_ref else ""
    pr_slot_norm = _normalize_match_token(pr_data.get("slot"))

    best_rank: tuple[int, int] | None = None
    best_cid = ""

    for card in shift_cards:
        cid = _record_cid(card)
        if not cid:
            continue
        level = _normalize_level(card.get("level") or card.get("tier"))
        level_rank = _OWNER_LEVEL_PRIORITY.get(level, 3)

        match_priority: int | None = None
        card_pr = _safe_int(card.get("pr_number"))
        if pr_num is not None and card_pr is not None and card_pr == pr_num:
            match_priority = 0

        if match_priority is None and ticket_nums:
            for issue_key in ("ticket_issue", "issue"):
                card_issue = _safe_int(card.get(issue_key))
                if card_issue is not None and card_issue in ticket_nums:
                    match_priority = 1
                    break

        card_slot_norm = _normalize_match_token(card.get("slot"))
        if match_priority is None and pr_slot_norm and card_slot_norm == pr_slot_norm:
            match_priority = 2

        if match_priority is None and (head_slug or head_norm):
            candidates: list[str] = []
            if card_slot_norm:
                candidates.append(card_slot_norm)
            for key in ("title", "brief_file", "workspace_root"):
                raw_val = str(card.get(key) or "").strip()
                if not raw_val:
                    continue
                if key in ("brief_file", "workspace_root"):
                    candidates.append(_normalize_match_token(Path(raw_val).stem))
                candidates.append(_normalize_match_token(raw_val))

            for slug in (head_slug, head_norm):
                if not slug or len(slug) < 4:
                    continue
                if any(cand and (slug in cand or (len(cand) >= 4 and cand in slug)) for cand in candidates):
                    match_priority = 3
                    break

        if match_priority is not None:
            rank = (match_priority, level_rank)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_cid = cid

    return best_cid or str(l0_cid or "").strip()


def _resolve_role_cids(
    repo_root: Path | str,
    shift_cards: Sequence[Mapping[str, Any]],
) -> dict[str, str]:
    """Resolve active ``l0_cid`` and ``merge_train_cid`` from MISSION.json and shift cards."""
    root = Path(repo_root).expanduser()
    l0_cid = ""
    mission = _read_json_object(root / ".ops" / "MISSION.json")
    if isinstance(mission, Mapping):
        active_wave = mission.get("active_wave")
        if isinstance(active_wave, Mapping):
            l0_cid = str(active_wave.get("l0_coordinator") or "").strip()
        if not l0_cid:
            l0_cid = str(mission.get("l0_coordinator") or "").strip()

    if not l0_cid:
        for card in shift_cards:
            if _normalize_level(card.get("level") or card.get("tier")) == "L0":
                cid = _record_cid(card)
                if cid:
                    l0_cid = cid
                    break

    merge_train_cid = ""
    for card in shift_cards:
        cid = _record_cid(card)
        if not cid:
            continue
        haystack = f"{card.get('slot') or ''} {card.get('title') or ''}"
        if _MERGE_TRAIN_ROLE_RE.search(haystack):
            merge_train_cid = cid
            break

    return {"l0_cid": l0_cid, "merge_train_cid": merge_train_cid}


def _emit_durable_bus_alert(
    inbox_dir: Path | str,
    target_cid: str,
    message: str,
    *,
    idempotency_key: str,
) -> dict[str, Any]:
    """Atomically emit a durable bus inbox sentinel matching org_bus schema."""
    clean_cid = str(target_cid or "").strip()
    if not clean_cid:
        raise ValueError("target_cid must be a non-empty string.")
    idem_key = str(idempotency_key or "").strip()
    target_dir = Path(inbox_dir).expanduser()
    target_dir.mkdir(parents=True, exist_ok=True)

    if idem_key:
        for existing in sorted(target_dir.glob("*.json")):
            if not existing.is_file():
                continue
            edata = _read_json_object(existing)
            if not isinstance(edata, Mapping):
                continue
            if str(edata.get("conversation_id") or "").strip() != clean_cid:
                continue
            if str(edata.get("idempotency_key") or "").strip() == idem_key:
                return {
                    "emitted": False,
                    "deduplicated": True,
                    "path": str(existing),
                    "conversation_id": clean_cid,
                    "idempotency_key": idem_key,
                }

    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"
    ts_ns = time.time_ns()
    rand_hex = os.urandom(4).hex()
    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    sentinel_path = target_dir / f"{safe_cid}_{ts_ns}_{rand_hex}.json"
    payload: dict[str, Any] = {
        "message_id": f"msg_{ts_ns}_{rand_hex}",
        "conversation_id": clean_cid,
        "message": str(message),
        "ts_utc": now_iso,
        "transport": "durable_inbox",
        "http_status": None,
        "error": "friction_radar_alert",
        "status": "queued",
        "idempotency_key": idem_key,
    }
    _atomic_write_json_file(sentinel_path, payload)
    return {
        "emitted": True,
        "deduplicated": False,
        "path": str(sentinel_path),
        "conversation_id": clean_cid,
        "idempotency_key": idem_key,
    }


def _extract_rollup_nodes(pr: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Unwrap ``statusCheckRollup`` from either a list or GraphQL ``{'nodes': [...]}`` dict."""
    rollup = pr.get("statusCheckRollup")
    if isinstance(rollup, Mapping):
        nodes = rollup.get("nodes")
    else:
        nodes = rollup
    if not isinstance(nodes, Sequence) or isinstance(nodes, (str, bytes)):
        return []
    return [item for item in nodes if isinstance(item, Mapping)]


def _classify_pr_checks(pr: Mapping[str, Any]) -> tuple[int, int, int]:
    """Return ``(passing, failing, pending)`` counts from PR ``statusCheckRollup``."""
    rollup = _extract_rollup_nodes(pr)
    if not rollup:
        return (0, 0, 0)
    passing = 0
    failing = 0
    pending = 0
    for item in rollup:
        conclusion = str(item.get("conclusion") or "").strip().upper()
        state = str(item.get("state") or "").strip().upper()
        status = str(item.get("status") or "").strip().upper()
        if conclusion in _PR_FAILING_CONCLUSIONS or state in _PR_FAILING_STATES:
            failing += 1
        elif conclusion in _PR_PASSING_CONCLUSIONS or state in _PR_PASSING_STATES:
            passing += 1
        elif status == "COMPLETED" and conclusion == "SUCCESS":
            passing += 1
        else:
            pending += 1
    return (passing, failing, pending)


def _extract_pr_last_activity_ts(pr: Mapping[str, Any]) -> float | None:
    """Return the latest commit/check/update UTC timestamp from a PR dict."""
    timestamps: list[float] = []
    for key in ("committedDate", "updatedAt", "completedAt", "headCommitDate", "head_commit_date"):
        ts = _parse_any_ts(pr.get(key))
        if ts is not None:
            timestamps.append(ts)

    commits = pr.get("commits")
    if isinstance(commits, Sequence) and not isinstance(commits, (str, bytes)):
        for commit in commits:
            if not isinstance(commit, Mapping):
                continue
            ts = _parse_any_ts(commit.get("committedDate"))
            if ts is None and isinstance(commit.get("commit"), Mapping):
                ts = _parse_any_ts(commit["commit"].get("committedDate"))
            if ts is not None:
                timestamps.append(ts)

    for chk in _extract_rollup_nodes(pr):
        for key in ("completedAt", "startedAt", "updatedAt"):
            ts = _parse_any_ts(chk.get(key))
            if ts is not None:
                timestamps.append(ts)

    return max(timestamps) if timestamps else None


def _detect_starvation_blocker_local(ops_dir: Path, *, now_ts: float) -> str:
    """Determine merge starvation blocker via train_state or local file fallback."""
    train_mod = _load_train_state()
    if train_mod is not None:
        detector = getattr(train_mod, "detect_merge_starvation_blocker", None)
        if callable(detector):
            try:
                res = detector(ops_dir)
                if isinstance(res, str) and res.strip():
                    return res.strip()
                if isinstance(res, Mapping):
                    blocker = str(
                        res.get("blocker_type") or res.get("blocker") or res.get("reason") or ""
                    ).strip()
                    if blocker:
                        return blocker
            except Exception:
                pass

    for hold_name in ("release_hold.json", "release_hold", "RELEASE_HOLD"):
        hold_path = ops_dir / hold_name
        if not hold_path.is_file():
            continue
        if hold_path.suffix.lower() == ".json":
            data = _read_json_object(hold_path)
            if isinstance(data, Mapping) and data.get("active") is False:
                continue
        return "release_hold"

    locks_dir = ops_dir / "locks"
    if locks_dir.is_dir():
        inspect_fn = getattr(train_mod, "inspect_train_lock", None) if train_mod is not None else None
        for lock_path in sorted(locks_dir.glob("train_*.lock")):
            if not lock_path.is_file():
                continue
            ldata = _read_json_object(lock_path)
            if ldata is None:
                return "train_lock_stale"
            scope = str(ldata.get("scope") or "default").strip() or "default"
            if callable(inspect_fn):
                try:
                    status = inspect_fn(ops_dir, scope=scope, now=now_ts)
                    if isinstance(status, Mapping) and status.get("held"):
                        return "train_lock_stale" if status.get("stale") else "train_lock_held"
                except Exception:
                    pass
            hb_ts = _parse_any_ts(ldata.get("heartbeat_utc") or ldata.get("acquired_utc"))
            ttl_raw = ldata.get("ttl_seconds", 180)
            ttl = float(ttl_raw) if isinstance(ttl_raw, (int, float)) and not isinstance(ttl_raw, bool) else 180.0
            if hb_ts is not None and (now_ts - hb_ts) > (ttl + 30.0):
                return "train_lock_stale"
            return "train_lock_held"

    return "idle_train"


def _fetch_open_prs_gh(repo: str | None = None, *, timeout: float = 20.0) -> list[dict[str, Any]]:
    """Fetch open PRs via ``gh pr list``, returning [] on error or timeout."""
    cmd = [
        "gh",
        "pr",
        "list",
        "--state",
        "open",
        "--json",
        "number,title,body,isDraft,headRefName,headRefOid,mergeable,mergeStateStatus,updatedAt,statusCheckRollup,commits",
        "--limit",
        "50",
    ]
    if repo:
        cmd.extend(["--repo", str(repo)])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0 or not (proc.stdout or "").strip():
            return []
        raw = json.loads(proc.stdout)
        if isinstance(raw, list):
            return [dict(item) for item in raw if isinstance(item, Mapping)]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return []
    return []


def _fetch_failed_log_gh(
    pr: Mapping[str, Any],
    *,
    repo: str | None = None,
    timeout: float = 15.0,
) -> str:
    """Fetch failed CI log text via ``gh run view --log-failed`` (best-effort)."""
    rollup = _extract_rollup_nodes(pr)
    if not rollup:
        return ""
    run_id = ""
    for item in rollup:
        conclusion = str(item.get("conclusion") or "").strip().upper()
        state = str(item.get("state") or "").strip().upper()
        if conclusion not in _PR_FAILING_CONCLUSIONS and state not in _PR_FAILING_STATES:
            continue
        url = str(item.get("detailsUrl") or item.get("targetUrl") or "")
        match = _GH_RUN_ID_RE.search(url)
        if match:
            run_id = match.group(1)
            break
    if not run_id:
        return ""
    cmd = ["gh", "run", "view", run_id, "--log-failed"]
    if repo:
        cmd.extend(["--repo", str(repo)])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return ""
    return ""


def _compute_lane_last_activity_ts(card: Mapping[str, Any], repo_root: Path) -> float:
    """Return latest activity timestamp for an active shift card."""
    candidates: list[float] = []
    for key in ("updated_utc", "launch_utc", "created_utc", "last_activity_ts"):
        ts = _parse_any_ts(card.get(key))
        if ts is not None:
            candidates.append(ts)
    card_mtime = card.get("_card_mtime")
    if isinstance(card_mtime, (int, float)) and not isinstance(card_mtime, bool) and float(card_mtime) > 0:
        candidates.append(float(card_mtime))

    try:
        root_norm = os.path.normcase(str(repo_root.resolve()))
    except OSError:
        root_norm = os.path.normcase(str(repo_root))

    ws_raw = str(card.get("workspace_root") or "").strip()
    if ws_raw:
        ws_path = Path(ws_raw).expanduser()
        if ws_path.exists():
            try:
                ws_norm = os.path.normcase(str(ws_path.resolve()))
            except OSError:
                ws_norm = os.path.normcase(str(ws_path))
            if ws_norm != root_norm:
                try:
                    candidates.append(float(ws_path.stat().st_mtime))
                except OSError:
                    pass

    transcript_raw = str(card.get("transcript_path") or "").strip()
    if transcript_raw:
        tp = Path(transcript_raw).expanduser()
        if tp.is_file():
            try:
                candidates.append(float(tp.stat().st_mtime))
            except OSError:
                pass

    return max(candidates) if candidates else 0.0


def run_friction_radar(
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
    shifts_dir: Path | str | None = None,
    inbox_dir: Path | str | None = None,
    prs: Sequence[Mapping[str, Any]] | None = None,
    pr_logs: Mapping[int, str] | None = None,
    fetch_live_prs: bool = False,
    repo: str | None = None,
    emit_alerts: bool = True,
    now_ts: float | None = None,
    red_pr_threshold_s: float = 120.0,
    green_pr_threshold_s: float = 300.0,
    lane_stall_threshold_s: float = 300.0,
    family_threshold: int = 2,
    family_window_hours: float = 24.0,
) -> dict[str, Any]:
    """Run the 4-class Friction Radar and optionally emit durable bus alerts."""
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    resolved_ops_dir = Path(ops_dir).expanduser() if ops_dir is not None else (root / ".ops")
    resolved_inbox_dir = (
        Path(inbox_dir).expanduser() if inbox_dir is not None else (resolved_ops_dir / "bus_inbox")
    )
    now = float(now_ts) if now_ts is not None else time.time()
    now_iso = datetime.fromtimestamp(now, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    alerts_path = resolved_ops_dir / _RADAR_ALERTS_FILENAME

    pr_list: list[Mapping[str, Any]]
    if prs is not None:
        pr_list = [p for p in prs if isinstance(p, Mapping)]
    elif fetch_live_prs:
        pr_list = _fetch_open_prs_gh(repo=repo)
    else:
        pr_list = []

    shift_cards = _load_shift_cards_for_radar(root, shifts_dir=shifts_dir)
    role_cids = _resolve_role_cids(root, shift_cards)
    triage_mod = _load_ci_failure_triage()

    red_pr_stalled: list[dict[str, Any]] = []
    green_pr_starved: list[dict[str, Any]] = []
    stalled_lanes: list[dict[str, Any]] = []
    repeated_failure_families: list[dict[str, Any]] = []
    systemic_cures: list[dict[str, Any]] = []
    emitted_alerts: list[dict[str, Any]] = []
    alarms: list[dict[str, str]] = []

    def _record_alert(
        *,
        friction_class: str,
        severity: str,
        target_cid: str,
        pr_number: int | None,
        lane_id: str | None,
        detail: str,
        systemic_cure_needed: bool = False,
        cure_proposal: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        alert_record: dict[str, Any] = {
            "schema_version": "1.0",
            "alert_id": f"fr_{time.time_ns()}_{os.urandom(4).hex()}",
            "friction_class": friction_class,
            "severity": severity,
            "target_cid": target_cid,
            "pr_number": pr_number,
            "lane_id": lane_id,
            "detail": detail,
            "systemic_cure_needed": bool(systemic_cure_needed),
            "cure_proposal": dict(cure_proposal) if isinstance(cure_proposal, Mapping) else None,
            "emitted_utc": now_iso,
        }
        if emit_alerts:
            _append_jsonl_fsync(alerts_path, alert_record)
        return alert_record

    # Class 1 & Class 2: Open non-draft PR checks.
    for pr in pr_list:
        if pr.get("isDraft") is True:
            continue
        pr_num = _safe_int(pr.get("number"))
        if pr_num is None:
            pr_num = _safe_int(pr.get("pr_number"))
        head_sha = str(pr.get("headRefOid") or pr.get("head_sha") or "").strip()
        branch = str(pr.get("headRefName") or pr.get("branch") or "").strip()
        passing_count, failing_count, pending_count = _classify_pr_checks(pr)
        last_ts = _extract_pr_last_activity_ts(pr)
        age_s = (now - last_ts) if last_ts is not None else 0.0

        # Class 1: RED_PR_STALLED
        if failing_count >= 1 and last_ts is not None and age_s > float(red_pr_threshold_s):
            log_text = ""
            if isinstance(pr_logs, Mapping) and pr_num is not None:
                if pr_num in pr_logs:
                    log_text = str(pr_logs[pr_num] or "")
                elif str(pr_num) in pr_logs:
                    log_text = str(pr_logs[str(pr_num)] or "")  # type: ignore[index]
            if not log_text and fetch_live_prs:
                log_text = _fetch_failed_log_gh(pr, repo=repo)

            triage: dict[str, Any]
            triage_fn = getattr(triage_mod, "triage_pr_failure", None) if triage_mod is not None else None
            if callable(triage_fn):
                triage = dict(triage_fn(dict(pr), failed_log_text=log_text))
            else:
                triage = {
                    "family_id": "unknown_failure",
                    "failure_class": "unknown",
                    "primary_check": "",
                    "anchors": [],
                    "symptom": f"PR #{pr_num} has {failing_count} failing check(s).",
                    "fingerprint": f"red_pr:{pr_num}:{head_sha}",
                    "pr_number": pr_num,
                    "head_sha": head_sha,
                    "branch": branch,
                }

            owner_cid = _resolve_pr_owner_cid(pr, shift_cards, l0_cid=role_cids["l0_cid"])
            record_fn = (
                getattr(triage_mod, "record_friction_family_occurrence", None)
                if triage_mod is not None
                else None
            )
            if emit_alerts and callable(record_fn):
                record_fn(
                    root,
                    {
                        "family_id": triage.get("family_id", "unknown_failure"),
                        "pr_number": pr_num,
                        "head_sha": head_sha,
                        "branch": branch,
                        "check_name": triage.get("primary_check", ""),
                        "anchors": triage.get("anchors", []),
                        "symptom": triage.get("symptom", ""),
                        "owner_cid": owner_cid,
                        "observed_utc": now_iso,
                        "fingerprint": triage.get("fingerprint", ""),
                    },
                )

            family_id = str(triage.get("family_id") or "unknown_failure")
            detail = (
                f"RED_PR_STALLED: PR #{pr_num} ({branch or 'unknown'}) stalled "
                f"{int(age_s)}s with {failing_count} failing check(s) (family={family_id})."
            )
            _record_alert(
                friction_class="RED_PR_STALLED",
                severity="alarm",
                target_cid=owner_cid,
                pr_number=pr_num,
                lane_id=branch or None,
                detail=detail,
            )
            alarms.append(
                {
                    "code": "RED_PR_STALLED",
                    "severity": "alarm",
                    "detail": detail,
                    "remediation": get_remediation_hint("RED_PR_STALLED"),
                }
            )
            red_entry = {
                "pr_number": pr_num,
                "branch": branch,
                "head_sha": head_sha,
                "age_s": round(age_s, 3),
                "failing_checks": failing_count,
                "owner_cid": owner_cid,
                "triage": triage,
                "detail": detail,
            }
            red_pr_stalled.append(red_entry)

            if emit_alerts and owner_cid:
                res = _emit_durable_bus_alert(
                    resolved_inbox_dir,
                    owner_cid,
                    detail,
                    idempotency_key=f"red_pr:{pr_num}:{head_sha}",
                )
                if res.get("emitted"):
                    emitted_alerts.append(res)
            continue

        # Class 2: GREEN_PR_STARVED
        merge_state = str(pr.get("mergeStateStatus") or "").strip().upper()
        mergeable = str(pr.get("mergeable") or "").strip().upper()
        merge_ready = (merge_state in ("CLEAN", "HAS_HOOKS")) or (
            mergeable == "MERGEABLE" and merge_state != "DIRTY"
        )
        all_checks_pass = passing_count >= 1 and failing_count == 0 and pending_count == 0
        if merge_ready and all_checks_pass and last_ts is not None and age_s > float(green_pr_threshold_s):
            blocker = _detect_starvation_blocker_local(resolved_ops_dir, now_ts=now)
            detail = (
                f"MERGE_STARVATION: PR #{pr_num} ({branch or 'unknown'}) is green and "
                f"merge-ready but unmerged for {int(age_s)}s (blocker={blocker})."
            )
            primary_target = role_cids["merge_train_cid"] or role_cids["l0_cid"]
            _record_alert(
                friction_class="GREEN_PR_STARVED",
                severity="alarm",
                target_cid=primary_target,
                pr_number=pr_num,
                lane_id=branch or None,
                detail=detail,
            )
            alarms.append(
                {
                    "code": "GREEN_PR_STARVED",
                    "severity": "alarm",
                    "detail": detail,
                    "remediation": get_remediation_hint("GREEN_PR_STARVED"),
                }
            )
            green_pr_starved.append(
                {
                    "pr_number": pr_num,
                    "branch": branch,
                    "head_sha": head_sha,
                    "age_s": round(age_s, 3),
                    "blocker": blocker,
                    "merge_train_cid": role_cids["merge_train_cid"],
                    "l0_cid": role_cids["l0_cid"],
                    "detail": detail,
                }
            )
            if emit_alerts:
                idem_key = f"green_pr:{pr_num}:{head_sha}:{blocker}"
                recipients: list[str] = []
                if role_cids["merge_train_cid"]:
                    recipients.append(role_cids["merge_train_cid"])
                if role_cids["l0_cid"] and role_cids["l0_cid"] != role_cids["merge_train_cid"]:
                    recipients.append(role_cids["l0_cid"])
                for recipient in recipients:
                    res = _emit_durable_bus_alert(
                        resolved_inbox_dir,
                        recipient,
                        detail,
                        idempotency_key=idem_key,
                    )
                    if res.get("emitted"):
                        emitted_alerts.append(res)

    # Class 3: STALLED_LANE_OR_SNIPER
    active_parents: set[str] = set()
    for card in shift_cards:
        parent_id = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        if parent_id:
            active_parents.add(parent_id)

    bucket_s = max(60.0, float(lane_stall_threshold_s))
    for card in shift_cards:
        cid = _record_cid(card)
        if not cid or cid in active_parents:
            continue
        last_activity_ts = _compute_lane_last_activity_ts(card, root)
        if last_activity_ts <= 0.0:
            continue
        idle_s = now - last_activity_ts
        if idle_s <= float(lane_stall_threshold_s):
            continue
        parent_cid = str(card.get("parent_conversation_id") or card.get("parent_cid") or "").strip()
        lane_id = str(card.get("slot") or card.get("name") or cid).strip()
        detail = (
            f"STALLED_LANE_OR_SNIPER: lane '{lane_id}' ({cid}) has zero active children "
            f"and has been idle for {int(idle_s)}s."
        )
        _record_alert(
            friction_class="STALLED_LANE_OR_SNIPER",
            severity="warning",
            target_cid=parent_cid,
            pr_number=_safe_int(card.get("pr_number")),
            lane_id=lane_id,
            detail=detail,
        )
        alarms.append(
            {
                "code": "STALLED_LANE_OR_SNIPER",
                "severity": "warning",
                "detail": detail,
                "remediation": get_remediation_hint("STALLED_LANE_OR_SNIPER"),
            }
        )
        stalled_lanes.append(
            {
                "conversation_id": cid,
                "lane_id": lane_id,
                "parent_cid": parent_cid,
                "idle_s": round(idle_s, 3),
                "detail": detail,
            }
        )
        if emit_alerts and parent_cid:
            res = _emit_durable_bus_alert(
                resolved_inbox_dir,
                parent_cid,
                detail,
                idempotency_key=f"stalled_lane:{cid}:{int(idle_s // bucket_s)}",
            )
            if res.get("emitted"):
                emitted_alerts.append(res)

    # Class 4: REPEATED_FAILURE_FAMILY
    synth_fn = (
        getattr(triage_mod, "synthesize_systemic_cure_proposals", None)
        if triage_mod is not None
        else None
    )
    if callable(synth_fn):
        proposals = synth_fn(
            root,
            min_occurrences=family_threshold,
            window_hours=family_window_hours,
            now_ts=now,
        )
        if isinstance(proposals, Sequence):
            for raw_proposal in proposals:
                if not isinstance(raw_proposal, Mapping):
                    continue
                proposal = dict(raw_proposal)
                systemic_cures.append(proposal)
                occ_count = _safe_int(proposal.get("occurrence_count")) or 0
                if occ_count < int(family_threshold):
                    continue
                family_id = str(proposal.get("family_id") or "unknown_failure").strip()
                target_cid = role_cids["l0_cid"] or "l0_rsi"
                detail = (
                    f"REPEATED_FAILURE_FAMILY: family '{family_id}' recurred "
                    f"{occ_count} time(s) within {family_window_hours:g}h; systemic cure needed."
                )
                _record_alert(
                    friction_class="REPEATED_FAILURE_FAMILY",
                    severity="alarm",
                    target_cid=target_cid,
                    pr_number=None,
                    lane_id=family_id,
                    detail=detail,
                    systemic_cure_needed=True,
                    cure_proposal=proposal,
                )
                alarms.append(
                    {
                        "code": "REPEATED_FAILURE_FAMILY",
                        "severity": "alarm",
                        "detail": detail,
                        "remediation": get_remediation_hint("REPEATED_FAILURE_FAMILY"),
                    }
                )
                repeated_failure_families.append(proposal)
                if emit_alerts:
                    res = _emit_durable_bus_alert(
                        resolved_inbox_dir,
                        target_cid,
                        detail,
                        idempotency_key=f"repeated_family:{family_id}:{occ_count}",
                    )
                    if res.get("emitted"):
                        emitted_alerts.append(res)

    return {
        "schema_version": "1.0",
        "status": "alarm" if alarms else "ok",
        "counts": {
            "red_pr_stalled": len(red_pr_stalled),
            "green_pr_starved": len(green_pr_starved),
            "stalled_lanes": len(stalled_lanes),
            "repeated_failure_families": len(repeated_failure_families),
            "emitted_alerts": len(emitted_alerts),
        },
        "red_pr_stalled": red_pr_stalled,
        "green_pr_starved": green_pr_starved,
        "stalled_lanes": stalled_lanes,
        "repeated_failure_families": repeated_failure_families,
        "systemic_cures": systemic_cures,
        "emitted_alerts": emitted_alerts,
        "alarms": alarms,
    }


def run_vitals(
    *,
    repo_root: Path | str | None = None,
    config_path: Path | str | None = None,
    fast_local_only: bool = False,
    shifts_dir: Path | str | None = None,
    runs_dir: Path | str | None = None,
    plugins_dir: Path | str | None = None,
    include_friction_radar: bool = False,
) -> dict[str, Any]:
    """Run all Meta-RSI vitals checks and return a structured report dict."""
    t0 = time.perf_counter()
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    ops_dir = root / ".ops"

    overlay = load_raw_jev_overlay(repo_root=root, config_path=config_path)
    jev_raw = overlay.get("jev")
    jev_gates_raw = overlay.get("jev_gates")
    if isinstance(jev_raw, Mapping) and jev_raw:
        jev_cfg = jev_raw
    elif isinstance(jev_gates_raw, Mapping):
        jev_cfg = jev_gates_raw
    else:
        jev_cfg = {}
    cul_cfg = overlay.get("cul") if isinstance(overlay.get("cul"), Mapping) else {}
    gear_state = overlay.get("gear_state") if isinstance(overlay.get("gear_state"), Mapping) else {}
    github_cfg = overlay.get("github") if isinstance(overlay.get("github"), Mapping) else {}

    active_gear = _resolve_active_gear(gear_state)

    alarms: list[dict[str, str]] = []

    topo_check, topo_alarms = check_topology_parallelism(
        repo_root=root,
        ops_dir=ops_dir,
        shifts_dir=shifts_dir,
        runs_dir=runs_dir,
    )
    alarms.extend(topo_alarms)
    cold_day1_repo = _is_cold_day1_repo(root, ops_dir, topo_check)

    config_keys_check, config_keys_alarms = _check_config_keys(jev_cfg)
    alarms.extend(config_keys_alarms)

    ephemeral_worktree = _is_ephemeral_worktree(root, ops_dir)
    jev_live_check, jev_live_alarms = _check_jev_live(
        ops_dir,
        jev_cfg,
        active_gear,
        cold_day1_repo=cold_day1_repo,
        ephemeral_worktree=ephemeral_worktree,
    )
    alarms.extend(jev_live_alarms)

    showcase_check, showcase_alarms = _check_showcase_sync(root, fast_local_only=fast_local_only)
    alarms.extend(showcase_alarms)

    backlog_check, backlog_alarms = _check_backlog_queue(ops_dir, github_cfg)
    alarms.extend(backlog_alarms)

    jev_calibration_check, jev_calibration_alarms = _check_jev_calibration(ops_dir)
    alarms.extend(jev_calibration_alarms)

    compiled_guards_check = _check_compiled_code_guards(root)

    cul_check, cul_alarms = _check_cul_outcomes(root, ops_dir, cul_cfg)
    alarms.extend(cul_alarms)

    plugin_version_check = check_plugin_version_drift(root, plugins_dir=plugins_dir)
    alarms.extend(plugin_version_check.get("alarms", []))

    compounding_hooks_check = check_compounding_hooks_unwired(root, plugins_dir=plugins_dir)
    alarms.extend(compounding_hooks_check.get("alarms", []))

    borax_stub_audit_check, borax_stub_alarms = _check_borax_stub_audit(root)
    alarms.extend(borax_stub_alarms)

    organ_activation_check, organ_activation_alarms = _check_organ_activation(
        root,
        fast_local_only=fast_local_only,
    )
    alarms.extend(organ_activation_alarms)

    hygiene_check = check_registry_worktree_hygiene(
        root,
        fast_local_only=fast_local_only,
    )
    alarms.extend(hygiene_check.get("alarms", []))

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

    friction_radar_report: dict[str, Any] | None = None
    if include_friction_radar:
        friction_radar_report = run_friction_radar(
            repo_root=root,
            ops_dir=ops_dir,
            shifts_dir=shifts_dir,
            fetch_live_prs=False,
            emit_alerts=False,
        )
        alarms.extend(friction_radar_report.get("alarms", []))
    elif (ops_dir / "friction_families.jsonl").is_file():
        triage_mod = _load_ci_failure_triage()
        synth_fn = (
            getattr(triage_mod, "synthesize_systemic_cure_proposals", None)
            if triage_mod is not None
            else None
        )
        if callable(synth_fn):
            proposals = synth_fn(root)
            if isinstance(proposals, Sequence):
                for prop in proposals:
                    if not isinstance(prop, Mapping):
                        continue
                    fid = str(prop.get("family_id") or "unknown_failure").strip()
                    occ = _safe_int(prop.get("occurrence_count")) or 0
                    alarms.append(
                        {
                            "code": "REPEATED_FAILURE_FAMILY",
                            "severity": "alarm",
                            "detail": (
                                f"REPEATED_FAILURE_FAMILY: family '{fid}' recurred "
                                f"{occ} time(s); systemic cure needed."
                            ),
                        }
                    )

    health_state = _derive_health_state(
        jev_cfg=jev_cfg,
        jev_live_check=jev_live_check,
        config_keys_check=config_keys_check,
        observer=observer,
        topology_check=topo_check,
        cul_check=cul_check,
    )

    remediation_hints: dict[str, str] = {}
    enriched_alarms: list[dict[str, str]] = []
    for item in alarms:
        alarm_copy = dict(item)
        code = str(alarm_copy.get("code", "")).strip()
        hint = str(alarm_copy.get("remediation") or get_remediation_hint(code)).strip()
        if hint:
            alarm_copy["remediation"] = hint
            if code and code not in remediation_hints:
                remediation_hints[code] = hint
        enriched_alarms.append(alarm_copy)
    alarms = enriched_alarms

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    report: dict[str, Any] = {
        "status": "alarm" if _has_failing_alarm(alarms) else "ok",
        "health_state": health_state,
        "alarms": alarms,
        "remediation_hints": dict(sorted(remediation_hints.items())),
        "checks": {
            "jev_live": jev_live_check,
            "jev_calibration": jev_calibration_check,
            "config_keys": config_keys_check,
            "showcase_sync": showcase_check,
            "backlog_queue": backlog_check,
            "compiled_code_guards": compiled_guards_check,
            "topology_parallelism": topo_check,
            "cul_outcomes": cul_check,
            "plugin_version_drift": plugin_version_check,
            "compounding_hooks_unwired": compounding_hooks_check,
            "borax_stub_audit": borax_stub_audit_check,
            "organ_activation": organ_activation_check,
            "registry_worktree_hygiene": hygiene_check,
            "astra_coverage": {
                "status": "disabled",
                "required": False,
                "retired": True,
                "reason": "v3.0.0_external_astra_purged",
            },
        },
        "jev_calibration": jev_calibration_check,
        "borax_stub_audit": borax_stub_audit_check,
        "organ_activation": organ_activation_check,
        "cul": cul_check,
        "cul_outcomes_count": cul_check["cul_outcomes_count"],
        "cul_task_success_rate": cul_check["cul_task_success_rate"],
        "cul_action_latency_ms_p50": cul_check["cul_action_latency_ms_p50"],
        "cul_dirty_rect_hit_rate": cul_check["cul_dirty_rect_hit_rate"],
        "cul_preemption_count": cul_check["cul_preemption_count"],
        "cul_abstention_rate": cul_check["cul_abstention_rate"],
        "causal_chain": observer["causal_chain"],
        "traffic_counts": observer["traffic_counts"],
        "observer": observer,
        "intervention_ledger_count": len(HUMAN_INTERVENTION_LEDGER),
        "elapsed_ms": elapsed_ms,
    }
    if friction_radar_report is not None:
        report["friction_radar"] = friction_radar_report
    return report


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


_WARNING_SEVERITIES: frozenset[str] = frozenset(
    {"warning", "alarm", "error", "critical", "degraded"}
)


def filter_report_warnings(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``report`` keeping only warning/degraded/alarm entries."""
    filtered_report = dict(report)
    raw_alarms = report.get("alarms")
    alarms = raw_alarms if isinstance(raw_alarms, list) else []
    filtered_alarms = [
        item
        for item in alarms
        if isinstance(item, Mapping)
        and str(item.get("severity", "warning")).strip().lower() in _WARNING_SEVERITIES
    ]
    filtered_codes = {
        str(item.get("code", "")).strip()
        for item in filtered_alarms
        if str(item.get("code", "")).strip()
    }
    raw_hints = report.get("remediation_hints")
    if isinstance(raw_hints, Mapping):
        filtered_hints = {
            k: v
            for k, v in raw_hints.items()
            if str(k).strip() in filtered_codes
        }
    else:
        filtered_hints = {}

    filtered_report["alarms"] = filtered_alarms
    filtered_report["remediation_hints"] = filtered_hints
    filtered_report["status"] = "alarm" if filtered_alarms else "ok"
    return filtered_report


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
        hint = str(item.get("remediation") or get_remediation_hint(code)).strip()
        if hint:
            lines.append(f"  -> Fix: {hint}")
    return "\n".join(lines)


def _escape_md_cell(value: Any) -> str:
    """Escape a value for safe single-line embedding in a Markdown table cell."""
    text = " ".join(str(value or "").splitlines()).strip()
    return text.replace("|", "\\|")


def format_vitals_markdown(report: Mapping[str, Any]) -> str:
    """Render a deterministic, single-screen Markdown vitals dashboard table."""
    status = str(report.get("status", "ok")).strip().upper() or "OK"
    health_state = str(report.get("health_state", "unknown")).strip() or "unknown"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []

    lines = [
        "## Meta-RSI Vitals",
        "",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| Status | `{_escape_md_cell(status)}` |",
        f"| Health State | `{_escape_md_cell(health_state)}` |",
        f"| Active Alarms | `{len(alarms)}` |",
    ]
    if report.get("elapsed_ms") is not None:
        lines.append(f"| Elapsed | `{_escape_md_cell(report.get('elapsed_ms'))} ms` |")

    lines.append("")
    if not alarms:
        lines.append("No active alarms.")
        return "\n".join(lines)

    lines.extend(
        [
            "| Severity | Code | Detail | Remediation |",
            "| :--- | :--- | :--- | :--- |",
        ]
    )
    for item in alarms:
        code = str(item.get("code", "ALARM")).strip() or "ALARM"
        severity = str(item.get("severity", "warning")).strip().upper() or "WARNING"
        detail = _escape_md_cell(item.get("detail", ""))
        hint = _escape_md_cell(item.get("remediation") or get_remediation_hint(code) or "-")
        lines.append(
            f"| `{_escape_md_cell(severity)}` | `{_escape_md_cell(code)}` | {detail} | {hint} |"
        )
    return "\n".join(lines)


def format_vitals_table(report: Mapping[str, Any]) -> str:
    """Render a compact aligned ASCII table summary for terminal output."""
    status = str(report.get("status", "ok")).strip().upper() or "OK"
    health_state = str(report.get("health_state", "unknown")).strip() or "unknown"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []

    def _sanitize(value: Any) -> str:
        return " ".join(str(value or "").splitlines()).strip()

    parts = [
        "META-RSI VITALS",
        f"Status: {status}",
        f"Health: {health_state}",
        f"Alarms: {len(alarms)}",
    ]
    if report.get("elapsed_ms") is not None:
        parts.append(f"Elapsed: {_sanitize(report.get('elapsed_ms'))} ms")
    header = " | ".join(parts)

    if not alarms:
        return f"{header}\nNo active alarms."

    headers = ("SEVERITY", "CODE", "DETAIL", "REMEDIATION")
    rows: list[tuple[str, str, str, str]] = []
    for item in alarms:
        code = _sanitize(item.get("code", "ALARM")) or "ALARM"
        severity = (_sanitize(item.get("severity", "warning")) or "warning").upper()
        detail = _sanitize(item.get("detail", ""))
        hint = _sanitize(item.get("remediation") or get_remediation_hint(code) or "-") or "-"
        rows.append((severity, code, detail, hint))

    widths = [
        max(len(headers[i]), *(len(row[i]) for row in rows))
        for i in range(len(headers))
    ]
    table_header = "  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))).rstrip()
    table_sep = "  ".join("-" * w for w in widths).rstrip()
    table_rows = [
        "  ".join(row[i].ljust(widths[i]) for i in range(len(headers))).rstrip()
        for row in rows
    ]
    return "\n".join([header, "", table_header, table_sep, *table_rows])


def format_vitals_oneline(report: Mapping[str, Any]) -> str:
    """Render a compact single-line KPI summary for hooks, headers, and CI logs."""
    def _sanitize(value: Any) -> str:
        return " ".join(str(value or "").splitlines()).strip()

    status = _sanitize(report.get("status", "ok")).upper() or "OK"
    health_state = _sanitize(report.get("health_state", "unknown")) or "unknown"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []
    codes = sorted({
        _sanitize(a.get("code", ""))
        for a in alarms
        if _sanitize(a.get("code", ""))
    })

    parts = [
        f"vitals={status}",
        f"alarms={len(alarms)}",
        f"health={health_state}",
    ]
    if codes:
        parts.append(f"codes={','.join(codes)}")
    if report.get("elapsed_ms") is not None:
        parts.append(f"elapsed={_sanitize(report.get('elapsed_ms'))}ms")
    return " ".join(parts)


def format_vitals_json_summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a compact deterministic JSON KPI summary for shift handoffs."""
    status = str(report.get("status", "ok")).strip().lower() or "ok"
    raw_alarms = report.get("alarms")
    alarms = [a for a in raw_alarms if isinstance(a, Mapping)] if isinstance(raw_alarms, list) else []
    alarm_codes = sorted({str(a.get("code", "")).strip() for a in alarms if str(a.get("code", "")).strip()})

    raw_hints = report.get("remediation_hints")
    hints_map = raw_hints if isinstance(raw_hints, Mapping) else {}
    remediation_codes: set[str] = set()
    for code, hint in hints_map.items():
        code_str = str(code or "").strip()
        if code_str and str(hint or "").strip():
            remediation_codes.add(code_str)
    for alarm in alarms:
        code_str = str(alarm.get("code", "")).strip()
        if not code_str:
            continue
        hint = str(alarm.get("remediation") or get_remediation_hint(code_str)).strip()
        if hint:
            remediation_codes.add(code_str)

    if not alarms:
        recommended_action = "continue"
    elif _has_failing_alarm(alarms, strict_advisory=False):
        recommended_action = "remediate"
    else:
        recommended_action = "review_advisories"

    return {
        "alarm_codes": alarm_codes,
        "alarm_count": len(alarms),
        "recommended_action": recommended_action,
        "remediation_count": len(remediation_codes),
        "status": status,
    }


def compute_baseline_diff(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
) -> dict[str, Any]:
    """Compute a structured diff between ``current`` and ``baseline`` vitals reports."""

    def _extract_alarms(report: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        raw = report.get("alarms")
        if not isinstance(raw, list):
            return []
        return [item for item in raw if isinstance(item, Mapping)]

    def _extract_codes(alarms: list[Mapping[str, Any]]) -> set[str]:
        codes: set[str] = set()
        for item in alarms:
            code = str(item.get("code") or "").strip()
            if code:
                codes.add(code)
        return codes

    def _extract_health(report: Mapping[str, Any]) -> str:
        raw = str(report.get("health_state") or "").strip()
        return raw if raw else "unknown"

    baseline_alarms = _extract_alarms(baseline)
    current_alarms = _extract_alarms(current)
    baseline_codes = _extract_codes(baseline_alarms)
    current_codes = _extract_codes(current_alarms)

    baseline_health = _extract_health(baseline)
    current_health = _extract_health(current)
    health_changed = current_health != baseline_health
    health_transition = (
        f"{baseline_health} -> {current_health}" if health_changed else "unchanged"
    )

    cur_elapsed = current.get("elapsed_ms")
    base_elapsed = baseline.get("elapsed_ms")
    elapsed_ms_delta: float | int | None
    if (
        isinstance(cur_elapsed, (int, float))
        and not isinstance(cur_elapsed, bool)
        and isinstance(base_elapsed, (int, float))
        and not isinstance(base_elapsed, bool)
    ):
        raw_delta = cur_elapsed - base_elapsed
        elapsed_ms_delta = round(raw_delta, 3) if isinstance(raw_delta, float) else int(raw_delta)
    else:
        elapsed_ms_delta = None

    return {
        "alarm_count_delta": len(current_alarms) - len(baseline_alarms),
        "baseline_alarm_count": len(baseline_alarms),
        "current_alarm_count": len(current_alarms),
        "baseline_health_state": baseline_health,
        "current_health_state": current_health,
        "health_state_transition": health_transition,
        "health_changed": health_changed,
        "elapsed_ms_delta": elapsed_ms_delta,
        "added_alarm_codes": sorted(current_codes - baseline_codes),
        "resolved_alarm_codes": sorted(baseline_codes - current_codes),
    }


def format_baseline_diff(diff: Mapping[str, Any]) -> str:
    """Format a ``compute_baseline_diff`` mapping as a compact single-line summary."""
    delta = int(diff.get("alarm_count_delta", 0))
    base_count = int(diff.get("baseline_alarm_count", 0))
    cur_count = int(diff.get("current_alarm_count", 0))
    if diff.get("health_changed"):
        base_health = str(diff.get("baseline_health_state") or "unknown").strip() or "unknown"
        cur_health = str(diff.get("current_health_state") or "unknown").strip() or "unknown"
        health_part = f"health={base_health}->{cur_health}"
    else:
        health_part = "health=unchanged"

    raw_added = diff.get("added_alarm_codes")
    added = [str(c).strip() for c in raw_added if str(c).strip()] if isinstance(raw_added, list) else []
    raw_resolved = diff.get("resolved_alarm_codes")
    resolved = [str(c).strip() for c in raw_resolved if str(c).strip()] if isinstance(raw_resolved, list) else []

    parts = [
        "baseline-diff:",
        f"alarms={delta:+d} ({base_count}->{cur_count})",
        health_part,
        f"added={','.join(added) if added else '-'}",
        f"resolved={','.join(resolved) if resolved else '-'}",
    ]
    elapsed_delta = diff.get("elapsed_ms_delta")
    if isinstance(elapsed_delta, (int, float)) and not isinstance(elapsed_delta, bool):
        parts.append(f"elapsed={elapsed_delta:+g}ms")
    return " ".join(parts)


def _parse_board_audit_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize a ``gh_board.py audit --json`` payload into the cache schema."""
    summary = data.get("summary") if isinstance(data.get("summary"), Mapping) else {}
    by_kind = summary.get("by_kind") if isinstance(summary.get("by_kind"), Mapping) else {}
    findings = data.get("findings") if isinstance(data.get("findings"), list) else []

    def _is_mega_epic_finding(item: Mapping[str, Any]) -> bool:
        raw_labels = item.get("labels")
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                name = str(lbl.get("name") if isinstance(lbl, Mapping) else lbl).strip().lower()
                if name in {"type:mega-epic", "type:epic"}:
                    return True
        title = str(item.get("title") or "").strip().upper()
        return title.startswith("[MEGA")

    def _count_kind(kind: str, *, skip_protected: bool = False) -> int:
        raw_count = by_kind.get(kind)
        if isinstance(raw_count, int) and not isinstance(raw_count, bool):
            return max(0, raw_count)
        count = 0
        for item in findings:
            if not isinstance(item, Mapping):
                continue
            if str(item.get("kind") or "").strip() != kind:
                continue
            if skip_protected and bool(item.get("protected")):
                continue
            count += 1
        return count

    stale_in_progress = _count_kind("stale_in_progress", skip_protected=True)
    starved_mega_epics = _count_kind("mega_epic_starvation")
    mega_epic_close_readiness = _count_kind("mega_epic_close_readiness")
    mega_epic_unlinked_epic = _count_kind("mega_epic_unlinked_epic")

    # Persistent type:mega-epic containers with 0 open sub-issues are starved for
    # next-generation sub-issues, not close candidates when old child PRs referenced them.
    suppressed_mega_epic_closes = 0
    reclassified_starved = 0
    if findings:
        for item in findings:
            if not isinstance(item, Mapping):
                continue
            if not _is_mega_epic_finding(item):
                continue
            kind = str(item.get("kind") or "").strip()
            if kind == "merged_pr_unclosed_issue":
                suppressed_mega_epic_closes += 1
            elif kind == "mega_epic_close_readiness":
                reclassified_starved += 1
        if reclassified_starved:
            mega_epic_close_readiness = max(0, mega_epic_close_readiness - reclassified_starved)
            starved_mega_epics += reclassified_starved

    raw_total = summary.get("total_findings")
    if isinstance(raw_total, int) and not isinstance(raw_total, bool):
        total_findings = max(0, raw_total)
    elif findings:
        total_findings = len(findings)
    else:
        total_findings = (
            stale_in_progress
            + starved_mega_epics
            + mega_epic_close_readiness
            + mega_epic_unlinked_epic
        )

    now = time.time()
    return {
        "schema": BOARD_AUDIT_CACHE_SCHEMA,
        "generated_at": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        "generated_at_epoch": now,
        "stale_in_progress": stale_in_progress,
        "starved_mega_epics": starved_mega_epics,
        "mega_epic_close_readiness": mega_epic_close_readiness,
        "mega_epic_unlinked_epic": mega_epic_unlinked_epic,
        "suppressed_mega_epic_closes": suppressed_mega_epic_closes,
        "total_findings": total_findings,
        "source": "org_vitals",
    }


def check_board_drift(
    repo_root: Path | str,
    *,
    run_audit: bool = False,
    cache_path: Path | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Read or refresh ``.ops/board_audit_cache.json`` and emit drift alarms."""
    root = Path(repo_root)
    target_cache = cache_path if cache_path is not None else (root / BOARD_AUDIT_CACHE_RELPATH)
    cache_data: dict[str, Any] | None = None
    refreshed = False

    if run_audit:
        gh_board_script = Path(__file__).resolve().parent / "gh_board.py"
        try:
            proc = subprocess.run(
                [sys.executable, str(gh_board_script), "audit", "--json"],
                cwd=str(root),
                timeout=timeout,
                check=False,
                capture_output=True,
                text=True,
            )
            stdout = (proc.stdout or "").strip()
            if stdout:
                raw = json.loads(stdout)
                if isinstance(raw, dict) and (proc.returncode == 0 or "findings" in raw or "summary" in raw):
                    cache_data = _parse_board_audit_payload(raw)
                    target_cache.parent.mkdir(parents=True, exist_ok=True)
                    tmp_path = target_cache.with_name(f".{target_cache.name}.{os.getpid()}.tmp")
                    tmp_path.write_text(
                        json.dumps(cache_data, indent=2, sort_keys=True) + "\n",
                        encoding="utf-8",
                    )
                    os.replace(tmp_path, target_cache)
                    refreshed = True
        except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
            cache_data = None

    if cache_data is None:
        cache_data = _read_json_object(target_cache)

    alarms: list[dict[str, Any]] = []
    if isinstance(cache_data, Mapping):
        stale = int(cache_data.get("stale_in_progress") or 0)
        starved = int(cache_data.get("starved_mega_epics") or 0)
        if stale > 0:
            alarms.append(
                {
                    "code": "BOARD_STALE_IN_PROGRESS",
                    "severity": _ADVISORY_SEVERITY,
                    "message": f"{stale} non-protected stale in_progress issue(s) detected on board.",
                    "remediation": get_remediation_hint("BOARD_STALE_IN_PROGRESS"),
                }
            )
        if starved > 0:
            alarms.append(
                {
                    "code": "BOARD_MEGA_EPIC_STARVED",
                    "severity": _ADVISORY_SEVERITY,
                    "message": f"{starved} starved mega-epic(s) detected on board.",
                    "remediation": get_remediation_hint("BOARD_MEGA_EPIC_STARVED"),
                }
            )

    return {
        "schema": BOARD_AUDIT_CACHE_SCHEMA,
        "cache_path": str(target_cache),
        "refreshed": refreshed,
        "cache": cache_data,
        "alarms": alarms,
    }


def _append_step_summary(target: Path, markdown: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")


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
        "--fail-on-alarm",
        action="store_true",
        help="Exit 2 if any vitals alarm is present (0 when healthy).",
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
        "--json-summary",
        action="store_true",
        help="Emit a compact deterministic JSON KPI summary for shift handoffs.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Emit compact single-line summary output.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "markdown", "table", "oneline"),
        default=None,
        help="Output format (text, json, markdown, table, or oneline). Defaults to text (or json if --json is set).",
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
    parser.add_argument(
        "--plugins-dir",
        dest="plugins_dir",
        default=None,
        help="Explicit plugins directory (parent containing fractalpus/ or plugin root); disables fallback to ~/.gemini/config/plugins/fractalpus.",
    )
    parser.add_argument(
        "--only-warnings",
        action="store_true",
        help="Filter displayed output to warning/alarm/error/critical/degraded entries only (does not alter exit-code gates).",
    )
    parser.add_argument(
        "--step-summary",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Append Markdown vitals summary to PATH (default: GITHUB_STEP_SUMMARY env var; clean no-op if unset/empty).",
    )
    parser.add_argument(
        "--baseline-diff",
        default=None,
        metavar="PATH",
        help="Compare current vitals against a baseline JSON report at PATH.",
    )
    parser.add_argument(
        "--check-board",
        action="store_true",
        help="Run board audit, update .ops/board_audit_cache.json, and report stale/starved drift alarms.",
    )
    parser.add_argument(
        "--friction-radar",
        action="store_true",
        help="Run the 4-class Friction Radar (RED_PR_STALLED, GREEN_PR_STARVED, STALLED_LANE_OR_SNIPER, REPEATED_FAILURE_FAMILY).",
    )
    parser.add_argument(
        "--prs-json",
        default=None,
        metavar="PATH",
        help="Load open PR fixtures from a JSON file (list or {'prs': [...]}) for --friction-radar.",
    )
    parser.add_argument(
        "--friction-live",
        action="store_true",
        help="Fetch open PRs live via `gh pr list` during --friction-radar.",
    )
    parser.add_argument(
        "--no-emit-alerts",
        action="store_true",
        help="Suppress durable bus inbox alert emission during --friction-radar.",
    )
    parser.add_argument(
        "--red-pr-threshold",
        type=float,
        default=120.0,
        help="Age threshold in seconds for RED_PR_STALLED (default: 120.0).",
    )
    parser.add_argument(
        "--green-pr-threshold",
        type=float,
        default=300.0,
        help="Age threshold in seconds for GREEN_PR_STARVED (default: 300.0).",
    )
    parser.add_argument(
        "--lane-stall-threshold",
        type=float,
        default=300.0,
        help="Idle threshold in seconds for STALLED_LANE_OR_SNIPER (default: 300.0).",
    )
    parser.add_argument(
        "--family-threshold",
        type=int,
        default=2,
        help="Minimum recurrence count for REPEATED_FAILURE_FAMILY (default: 2).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point. Exit codes: 0 ok/inspection, 1 --assert-live alarm, 2 --fail-on-alarm or invalid args."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    baseline: dict[str, Any] | None = None
    if args.baseline_diff is not None:
        baseline = _read_json_object(Path(args.baseline_diff))
        if baseline is None:
            print(
                f"org_vitals: error: unable to read baseline JSON object from {args.baseline_diff}",
                file=sys.stderr,
            )
            return 2

    report = run_vitals(
        repo_root=args.repo_root,
        config_path=args.config_path,
        fast_local_only=False,
        plugins_dir=args.plugins_dir,
    )

    if args.check_board:
        drift = check_board_drift(args.repo_root or Path.cwd(), run_audit=True)
        report["board_drift"] = drift
        drift_alarms = drift.get("alarms")
        if isinstance(drift_alarms, list) and drift_alarms:
            existing_alarms = report.get("alarms")
            if isinstance(existing_alarms, list):
                existing_alarms.extend(drift_alarms)
            else:
                report["alarms"] = list(drift_alarms)

    if args.friction_radar:
        loaded_prs: list[dict[str, Any]] | None = None
        if args.prs_json is not None:
            prs_path = Path(args.prs_json)
            try:
                raw_prs = json.loads(prs_path.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, TypeError):
                print(
                    f"org_vitals: error: unable to read PRs JSON from {args.prs_json}",
                    file=sys.stderr,
                )
                return 2
            if isinstance(raw_prs, list):
                loaded_prs = [dict(p) for p in raw_prs if isinstance(p, Mapping)]
            elif isinstance(raw_prs, Mapping) and isinstance(raw_prs.get("prs"), list):
                loaded_prs = [dict(p) for p in raw_prs["prs"] if isinstance(p, Mapping)]
            else:
                print(
                    f"org_vitals: error: expected JSON list or {{'prs': [...]}} in {args.prs_json}",
                    file=sys.stderr,
                )
                return 2
        fetch_live = False if loaded_prs is not None else bool(args.friction_live or not args.prs_json)
        radar = run_friction_radar(
            repo_root=args.repo_root,
            prs=loaded_prs,
            fetch_live_prs=fetch_live,
            emit_alerts=not args.no_emit_alerts,
            red_pr_threshold_s=args.red_pr_threshold,
            green_pr_threshold_s=args.green_pr_threshold,
            lane_stall_threshold_s=args.lane_stall_threshold,
            family_threshold=args.family_threshold,
        )
        report["friction_radar"] = radar
        radar_alarms = radar.get("alarms")
        if isinstance(radar_alarms, list) and radar_alarms:
            existing_alarms = report.get("alarms")
            if isinstance(existing_alarms, list):
                existing_alarms.extend(radar_alarms)
            else:
                report["alarms"] = list(radar_alarms)
        all_alarms = report.get("alarms") if isinstance(report.get("alarms"), list) else []
        report["status"] = "alarm" if all_alarms else "ok"
        hints = dict(report.get("remediation_hints") or {})
        for alarm_item in all_alarms:
            if not isinstance(alarm_item, Mapping):
                continue
            code = str(alarm_item.get("code") or "").strip()
            hint = str(alarm_item.get("remediation") or get_remediation_hint(code)).strip()
            if code and hint and code not in hints:
                hints[code] = hint
        report["remediation_hints"] = dict(sorted(hints.items()))

    baseline_diff = (
        compute_baseline_diff(report, baseline) if baseline is not None else None
    )

    display_report = filter_report_warnings(report) if args.only_warnings else report

    if args.summary:
        if args.json or args.json_summary or args.format == "json":
            summary = dict(format_vitals_json_summary(display_report))
            if baseline_diff is not None:
                summary["baseline_diff"] = baseline_diff
            emit_summary(summary)
        else:
            print(format_vitals_oneline(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
    elif args.json_summary:
        summary = dict(format_vitals_json_summary(display_report))
        if baseline_diff is not None:
            summary["baseline_diff"] = baseline_diff
        print(json.dumps(summary, sort_keys=True))
    else:
        output_format = "json" if args.json else (args.format or "text")
        if output_format == "json":
            payload = dict(display_report)
            if baseline_diff is not None:
                payload["baseline_diff"] = baseline_diff
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif output_format == "markdown":
            print(format_vitals_markdown(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        elif output_format == "table":
            print(format_vitals_table(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        elif output_format == "oneline":
            print(format_vitals_oneline(display_report))
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))
        else:
            banner = format_vitals_banner(display_report)
            if banner:
                print(banner)
            else:
                print("META-RSI VITALS: OK (no alarms)")
            if baseline_diff is not None:
                print(format_baseline_diff(baseline_diff))

    if args.step_summary is not None:
        if args.step_summary == "":
            env_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            summary_path = Path(env_path) if env_path else None
        else:
            summary_path = Path(args.step_summary)
        if summary_path is not None:
            _append_step_summary(summary_path, format_vitals_markdown(display_report))

    if args.fail_on_alarm:
        raw_alarms = report.get("alarms")
        alarm_list = raw_alarms if isinstance(raw_alarms, list) else []
        if len(alarm_list) > 0:
            return 2

    if args.assert_live and _has_failing_alarm(
        report.get("alarms"),
        strict_advisory=bool(args.strict_advisory),
    ):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
