"""Read-only Swarm Cost & Shift-ROI Forensics Analyzer.

Pure-Python, zero-subprocess analyzer that ingests local ``.ops/`` receipts
and optional in-memory records, computes per-epic and per-role efficiency
metrics, and emits observational forensic anomaly findings.
"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import statistics
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fractalpus.cost.roi import compute_s0_s1_vs_s2_savings

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ModuleNotFoundError:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0

SWARM_ROI_FORENSICS_SCHEMA_VERSION = "swarm_roi_forensics.v1"
VALID_SINCE_WINDOWS: tuple[str, ...] = ("24h", "7d", "all")

# Purely observational alert thresholds (no enforced caps or clamps).
RETRY_WASTE_ALERT_THRESHOLD: float = 0.5
RETRY_LOOP_MIN_EVENTS: int = 3
ZERO_MERGE_SPEND_ALERT_USD: float = 0.25
ZERO_MERGE_TOKEN_ALERT: int = 50_000
TIER_OUTLIER_MULTIPLIER: float = 2.5
TIER_OUTLIER_MIN_SPEND_USD: float = 0.05
TIER_OUTLIER_MIN_TOKENS: int = 10_000

_WINDOW_DELTAS: dict[str, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
}

_TIMESTAMP_KEYS: tuple[str, ...] = (
    "ts_utc",
    "timestamp_utc",
    "timestamp",
    "ts",
    "committed_at",
    "completed_utc",
    "completed_at",
    "rolled_back_at",
    "expired_at",
    "created_at",
    "generated_at",
    "time_utc",
)

_SPEND_KEYS: tuple[str, ...] = (
    "spend_usd",
    "realized_spend_usd",
    "cost_usd_est",
    "cost_usd",
    "actual_usd",
    "total_cost_usd",
)

_EPIC_KEYS: tuple[str, ...] = (
    "epic",
    "epic_id",
    "epic_number",
    "parent_issue",
    "wave",
)

_TICKET_KEYS: tuple[str, ...] = (
    "ticket",
    "ticket_id",
    "issue",
    "issue_number",
    "slot",
    "slot_id",
    "pr",
    "pr_number",
    "task_id",
)

_ROLE_KEYS: tuple[str, ...] = (
    "role",
    "level",
    "tier",
    "agent_role",
    "agent_tier",
    "owner_role",
    "actor_role",
)

_MERGED_STATES = frozenset({"merged", "pr_merged", "landed"})
_VERIFIED_STATES = frozenset({"verified", "unit_verified", "live_verified"})
_FAILED_STATES = frozenset({
    "failed",
    "error",
    "rolled_back",
    "expired",
    "aborted",
    "crashed",
    "timeout",
})
_RETRY_STATES = frozenset({"retry", "retried", "rolled_back", "expired"})
_IDLE_ROTATION_STATES = frozenset({
    "idle_rotation",
    "idle_rotate",
    "rotated_idle",
    "shift_rotated_idle",
    "idle",
})
_STUCK_LANE_STATES = frozenset({
    "stalled",
    "stuck",
    "hung",
    "timed_out",
    "timeout",
})
_LEAF_ROLES = frozenset({"L3", "worker", "sniper"})
IDLE_ROTATION_MIN_ATTEMPTS: int = 2
STUCK_LANE_MIN_ATTEMPTS: int = 2
STUCK_LANE_MIN_DURATION_HOURS: float = 1.0
_HIGHER_TIER_ROLES = frozenset({"L0", "L1", "L2"})
_CANONICAL_LEVEL_RE = re.compile(r"^l([0-3])(?:[-_].*)?$", re.IGNORECASE)
_EPIC_NUM_RE = re.compile(r"^#?(\d+)$")
_EPIC_PREFIX_RE = re.compile(r"^epic[-_\s#]*(\d+)$", re.IGNORECASE)
_SAMPLE_LIMIT = 20


def _to_finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return num


def _to_nonneg_int(value: Any) -> int:
    num = _to_finite_float(value)
    if num is None or num < 0:
        return 0
    return int(num)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            return None
        if num > 1_000_000_000_000:
            num /= 1000.0
        try:
            return datetime.fromtimestamp(num, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        numeric = _to_finite_float(text)
        if numeric is not None and numeric > 0:
            return _parse_timestamp(numeric)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


def _extract_timestamp(record: Mapping[str, Any]) -> datetime | None:
    for key in _TIMESTAMP_KEYS:
        if key in record:
            dt = _parse_timestamp(record.get(key))
            if dt is not None:
                return dt
    return None


def _normalize_epic(record: Mapping[str, Any]) -> str:
    raw: Any = None
    for key in _EPIC_KEYS:
        val = record.get(key)
        if val is not None and str(val).strip() != "":
            raw = val
            break
    if raw is None:
        return "unassigned"
    if isinstance(raw, bool):
        return "unassigned"
    if isinstance(raw, int):
        return f"#{raw}"
    text = str(raw).strip()
    if not text:
        return "unassigned"
    m = _EPIC_NUM_RE.match(text)
    if m:
        return f"#{m.group(1)}"
    m_pref = _EPIC_PREFIX_RE.match(text)
    if m_pref:
        return f"#{m_pref.group(1)}"
    return text


def _normalize_role_token(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return "unknown"
    low = cleaned.lower()
    m = _CANONICAL_LEVEL_RE.match(low)
    if m:
        return f"L{m.group(1)}"
    if low == "sniper" or low.startswith(("sniper-", "sniper_")):
        return "sniper"
    if low == "worker" or low.startswith(("worker-", "worker_")):
        return "worker"
    if low in {"chief_of_staff", "builder", "verifier", "reviewer", "coordinator", "planner"}:
        return low
    if low.startswith(("chief_of_staff", "chief-of-staff")):
        return "chief_of_staff"
    if low.startswith("builder"):
        return "builder"
    if low.startswith("verifier"):
        return "verifier"
    if low.startswith("reviewer"):
        return "reviewer"
    return cleaned


def _normalize_role(record: Mapping[str, Any]) -> str:
    for key in _ROLE_KEYS:
        val = record.get(key)
        if val is not None and str(val).strip() != "":
            return _normalize_role_token(str(val))
    agent_id = record.get("agent_id")
    if agent_id is not None and str(agent_id).strip() != "":
        inferred = _normalize_role_token(str(agent_id))
        if inferred != str(agent_id).strip():
            return inferred
    return "unknown"


def _extract_ticket(record: Mapping[str, Any]) -> str | None:
    for key in _TICKET_KEYS:
        val = record.get(key)
        if val is not None and str(val).strip() != "":
            if isinstance(val, int) and not isinstance(val, bool):
                return f"#{val}"
            return str(val).strip()
    return None


def _extract_tokens(record: Mapping[str, Any]) -> tuple[int, int, int]:
    usage = record.get("usage") if isinstance(record.get("usage"), Mapping) else {}
    in_tok = _to_nonneg_int(
        record.get("input_tokens")
        if record.get("input_tokens") is not None
        else record.get("prompt_tokens", usage.get("input_tokens", usage.get("prompt_tokens")))
    )
    out_tok = _to_nonneg_int(
        record.get("output_tokens")
        if record.get("output_tokens") is not None
        else record.get("completion_tokens", usage.get("output_tokens", usage.get("completion_tokens")))
    )
    raw_total = record.get("total_tokens", usage.get("total_tokens"))
    total_tok = _to_nonneg_int(raw_total) if raw_total is not None else 0
    combined = in_tok + out_tok
    total_tok = max(total_tok, combined)
    return in_tok, out_tok, total_tok


def _extract_spend_strict(record: Mapping[str, Any]) -> tuple[float, bool, str | None]:
    """Extract spend fail-closed.

    Returns ``(spend_usd, metered, error_reason)``. If any present non-null
    spend field is non-numeric, boolean, NaN, Inf, or negative, ``error_reason``
    is populated and the caller must treat the record as malformed.
    """
    for key in _SPEND_KEYS:
        if key not in record:
            continue
        raw = record.get(key)
        if raw is None:
            continue
        if isinstance(raw, bool):
            return 0.0, False, f"invalid boolean spend in {key!r}"
        val = _to_finite_float(raw)
        if val is None:
            return 0.0, False, f"non-finite or non-numeric spend in {key!r}: {raw!r}"
        if val < 0.0:
            return 0.0, False, f"negative spend in {key!r}: {val!r}"
        return val, True, None
    if record.get("metered") is True:
        return 0.0, True, None
    return 0.0, False, None


def _extract_spend(record: Mapping[str, Any]) -> tuple[float, bool]:
    spend, metered, _err = _extract_spend_strict(record)
    return spend, metered


def _new_bucket() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "spend_usd": 0.0,
        "attempts": 0,
        "retries": 0,
        "merged_prs": 0,
        "verified_slices": 0,
        "failed_runs": 0,
        "metered": False,
        "unmetered_attempts": 0,
        "first_seen_at": None,
        "last_seen_at": None,
        "idle_rotation_events": 0,
        "stuck_lane_events": 0,
    }


def _finalize_bucket(bucket: Mapping[str, Any]) -> dict[str, Any]:
    attempts = int(bucket["attempts"])
    retries = int(bucket["retries"])
    merged_prs = int(bucket["merged_prs"])
    verified_slices = int(bucket.get("verified_slices", 0))
    total_tokens = int(bucket["total_tokens"])
    spend_usd = round(float(bucket["spend_usd"]), 6)

    first_dt: datetime | None = bucket.get("first_seen_at")
    last_dt: datetime | None = bucket.get("last_seen_at")
    if isinstance(first_dt, datetime) and isinstance(last_dt, datetime) and last_dt > first_dt:
        duration_hours: float | None = round((last_dt - first_dt).total_seconds() / 3600.0, 4)
    else:
        duration_hours = None

    if duration_hours is not None and duration_hours > 0.0:
        burn_rate_usd_per_hour: float | None = round(spend_usd / duration_hours, 6)
        burn_rate_tokens_per_hour: float | None = round(total_tokens / duration_hours, 2)
    else:
        burn_rate_usd_per_hour = None
        burn_rate_tokens_per_hour = None

    return {
        "input_tokens": int(bucket["input_tokens"]),
        "output_tokens": int(bucket["output_tokens"]),
        "total_tokens": total_tokens,
        "spend_usd": spend_usd,
        "attempts": attempts,
        "retries": retries,
        "merged_prs": merged_prs,
        "verified_slices": verified_slices,
        "failed_runs": int(bucket["failed_runs"]),
        "retry_waste_ratio": round(retries / max(1, attempts), 4),
        "spend_per_merged_pr_usd": (
            round(spend_usd / merged_prs, 6) if merged_prs > 0 else None
        ),
        "tokens_per_merged_pr": (
            round(total_tokens / merged_prs, 2) if merged_prs > 0 else None
        ),
        "spend_per_verified_slice_usd": (
            round(spend_usd / verified_slices, 6) if verified_slices > 0 else None
        ),
        "tokens_per_verified_slice": (
            round(total_tokens / verified_slices, 2) if verified_slices > 0 else None
        ),
        "unmetered_attempts": int(bucket.get("unmetered_attempts", 0)),
        "first_seen_at": _format_iso_utc(first_dt) if isinstance(first_dt, datetime) else None,
        "last_seen_at": _format_iso_utc(last_dt) if isinstance(last_dt, datetime) else None,
        "duration_hours": duration_hours,
        "burn_rate_usd_per_hour": burn_rate_usd_per_hour,
        "burn_rate_tokens_per_hour": burn_rate_tokens_per_hour,
        "metered": bool(bucket["metered"]),
    }


def _classify_cascade_tier(record: Mapping[str, Any]) -> str:
    source = str(record.get("source") or "").strip().lower()
    tier = str(record.get("tier") or record.get("system_tier") or "").strip().lower()
    model = str(record.get("model") or "").strip().lower()
    level = str(record.get("level") or "").strip().lower()

    if tier in {"s0", "s0_blood", "blood"} or "blood" in source or "smartscript" in source:
        return "s0_blood"
    if (
        tier in {"s1", "s1_jev", "jev"}
        or "jev" in source
        or "jev" in model
        or model == MODEL_SLUG_JEV_1_16_0.lower()
    ):
        return "s1_jev"
    if (
        tier in {"s2a", "s2a_openrouter", "openrouter"}
        or "openrouter" in source
        or "openrouter" in model
    ):
        return "s2a_openrouter"
    if tier in {"s2b", "s2b_swarm", "swarm"} or level in {"l0", "l1", "l2", "l3"}:
        return "s2b_swarm"
    return "s2b_swarm"


def _ingest_cascade_tier_record(
    record: Mapping[str, Any],
    cascade_tiers: dict[str, dict[str, Any]],
) -> None:
    tier_key = _classify_cascade_tier(record)
    tier_bucket = cascade_tiers[tier_key]
    in_tok, out_tok, _total_tok = _extract_tokens(record)
    spend_usd, metered = _extract_spend(record)
    calls = _to_nonneg_int(record.get("calls")) if record.get("calls") is not None else 1
    calls = max(1, calls)
    tier_bucket["calls"] += calls
    tier_bucket["realized_spend_usd"] += spend_usd
    tier_bucket["input_tokens"] += in_tok
    tier_bucket["output_tokens"] += out_tok
    tier_bucket["observed"] = True
    if metered:
        tier_bucket["cost_metered"] = True


def _record_malformed(
    state: dict[str, Any],
    source_label: str,
    detail: str,
) -> None:
    state["malformed_records"] += 1
    samples: list[str] = state["malformed_samples"]
    if len(samples) < _SAMPLE_LIMIT:
        samples.append(f"{source_label}: {detail}")


def _resolve_ops_dir(
    repo_root: str | Path | None,
    ops_dir: str | Path | None,
) -> Path | None:
    if ops_dir is not None:
        return Path(ops_dir)
    if repo_root is not None:
        return Path(repo_root) / ".ops"
    return None


def _in_since_window(
    ts: datetime | None,
    since: str,
    cutoff: datetime | None,
) -> bool:
    if since == "all" or cutoff is None:
        return True
    if ts is None:
        return False
    return ts >= cutoff


def _load_json_file(
    path: Path,
    source_label: str,
    state: dict[str, Any],
) -> list[Mapping[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        _record_malformed(state, source_label, f"{type(exc).__name__}: {exc}")
        return []
    if isinstance(data, Mapping):
        return [data]
    if isinstance(data, list):
        valid: list[Mapping[str, Any]] = []
        for idx, item in enumerate(data):
            if isinstance(item, Mapping):
                valid.append(item)
            else:
                _record_malformed(state, source_label, f"item[{idx}] is not an object")
        return valid
    _record_malformed(state, source_label, "expected JSON object or array")
    return []


def _load_jsonl_file(
    path: Path,
    source_label: str,
    state: dict[str, Any],
) -> list[Mapping[str, Any]]:
    records: list[Mapping[str, Any]] = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        _record_malformed(state, source_label, f"{type(exc).__name__}: {exc}")
        return []
    for line_no, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            _record_malformed(state, f"{source_label}:{line_no}", f"JSONDecodeError: {exc}")
            continue
        if isinstance(parsed, Mapping):
            records.append(parsed)
        else:
            _record_malformed(state, f"{source_label}:{line_no}", "line is not a JSON object")
    return records


def _load_budget_ledger_db(
    db_path: Path,
    source_label: str,
    state: dict[str, Any],
) -> list[Mapping[str, Any]]:
    records: list[Mapping[str, Any]] = []
    posix_path = db_path.resolve().as_posix()
    uri = f"file:{quote(posix_path, safe='/:')}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "reservations" not in tables:
            return []
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(reservations)").fetchall()
        }
        wanted = [
            c
            for c in (
                "reservation_id",
                "agent_id",
                "scope_key",
                "actual_usd",
                "state",
                "created_at",
                "committed_at",
                "rolled_back_at",
                "expired_at",
                "rollback_reason",
            )
            if c in cols
        ]
        if not wanted:
            return []
        query = f"SELECT {', '.join(wanted)} FROM reservations"
        for row in conn.execute(query).fetchall():
            row_dict = dict(row)
            row_state = str(row_dict.get("state") or "").upper()
            if row_state not in {"COMMITTED", "ROLLED_BACK", "EXPIRED"}:
                continue
            ts = (
                row_dict.get("committed_at")
                or row_dict.get("rolled_back_at")
                or row_dict.get("expired_at")
                or row_dict.get("created_at")
            )
            entry: dict[str, Any] = {
                "source": "budget_ledger.db",
                "agent_id": row_dict.get("agent_id"),
                "scope_key": row_dict.get("scope_key"),
                "ticket": row_dict.get("reservation_id"),
                "state": row_state.lower(),
                "timestamp": ts,
                "attempts": 1,
            }
            if row_state == "COMMITTED":
                raw_actual = row_dict.get("actual_usd")
                if raw_actual is not None:
                    actual = _to_finite_float(raw_actual)
                    if actual is None or actual < 0.0:
                        _record_malformed(
                            state,
                            source_label,
                            f"invalid actual_usd for {row_dict.get('reservation_id')}: {raw_actual!r}",
                        )
                        continue
                    entry["actual_usd"] = actual
            elif row_state in {"ROLLED_BACK", "EXPIRED"}:
                entry["retries"] = 1
                entry["failed_runs"] = 1
            records.append(entry)
    except (sqlite3.Error, OSError, ValueError) as exc:
        _record_malformed(state, source_label, f"{type(exc).__name__}: {exc}")
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
    return records


def _ingest_record(
    record: Mapping[str, Any],
    *,
    by_epic: dict[str, dict[str, Any]],
    by_role: dict[str, dict[str, Any]],
    by_ticket: dict[str, dict[str, Any]],
    totals: dict[str, Any],
    ts: datetime | None = None,
) -> None:
    epic = _normalize_epic(record)
    role = _normalize_role(record)
    ticket = _extract_ticket(record)
    in_tok, out_tok, total_tok = _extract_tokens(record)
    spend_usd, metered = _extract_spend(record)

    status = str(
        record.get("status")
        or record.get("outcome")
        or record.get("state")
        or ""
    ).strip().lower()
    event_name = str(record.get("event") or "").strip().lower()
    is_idle_rotation = status in _IDLE_ROTATION_STATES or event_name in _IDLE_ROTATION_STATES
    is_stuck_lane = status in _STUCK_LANE_STATES or event_name in _STUCK_LANE_STATES

    if "attempts" in record and record.get("attempts") is not None:
        attempts = _to_nonneg_int(record.get("attempts"))
    elif "attempt_count" in record and record.get("attempt_count") is not None:
        attempts = _to_nonneg_int(record.get("attempt_count"))
    else:
        attempts = 1

    if "retries" in record and record.get("retries") is not None:
        retries = _to_nonneg_int(record.get("retries"))
    elif "retry_count" in record and record.get("retry_count") is not None:
        retries = _to_nonneg_int(record.get("retry_count"))
    elif (
        record.get("is_retry") is True
        or _to_nonneg_int(record.get("attempt")) > 1
        or status in _RETRY_STATES
    ):
        retries = 1
    else:
        retries = 0

    if "merged_prs" in record and record.get("merged_prs") is not None:
        merged_prs = _to_nonneg_int(record.get("merged_prs"))
    elif "merged_pr_count" in record and record.get("merged_pr_count") is not None:
        merged_prs = _to_nonneg_int(record.get("merged_pr_count"))
    elif (
        record.get("merged") is True
        or record.get("pr_merged") is True
        or status in _MERGED_STATES
    ):
        merged_prs = 1
    else:
        merged_prs = 0

    if "verified_slices" in record and record.get("verified_slices") is not None:
        verified_slices = _to_nonneg_int(record.get("verified_slices"))
    elif "verified_slice_count" in record and record.get("verified_slice_count") is not None:
        verified_slices = _to_nonneg_int(record.get("verified_slice_count"))
    elif record.get("verified") is True or status in _VERIFIED_STATES:
        verified_slices = 1
    else:
        verified_slices = 0

    if "failed_runs" in record and record.get("failed_runs") is not None:
        failed_runs = _to_nonneg_int(record.get("failed_runs"))
    elif "failure_count" in record and record.get("failure_count") is not None:
        failed_runs = _to_nonneg_int(record.get("failure_count"))
    elif record.get("failed") is True or status in _FAILED_STATES:
        failed_runs = 1
    else:
        failed_runs = 0

    targets = [
        totals,
        by_epic.setdefault(epic, _new_bucket()),
        by_role.setdefault(role, _new_bucket()),
    ]
    if ticket is not None:
        ticket_key = f"{epic}::{ticket}"
        ticket_bucket = by_ticket.setdefault(ticket_key, {**_new_bucket(), "epic": epic, "ticket": ticket})
        targets.append(ticket_bucket)

    for bucket in targets:
        bucket["input_tokens"] += in_tok
        bucket["output_tokens"] += out_tok
        bucket["total_tokens"] += total_tok
        bucket["spend_usd"] += spend_usd
        bucket["attempts"] += attempts
        bucket["retries"] += retries
        bucket["merged_prs"] += merged_prs
        bucket["verified_slices"] += verified_slices
        bucket["failed_runs"] += failed_runs
        if metered:
            bucket["metered"] = True
        else:
            bucket["unmetered_attempts"] += attempts
        if is_idle_rotation:
            bucket["idle_rotation_events"] += 1
        if is_stuck_lane:
            bucket["stuck_lane_events"] += 1
        if ts is not None:
            first_seen = bucket.get("first_seen_at")
            last_seen = bucket.get("last_seen_at")
            if first_seen is None or ts < first_seen:
                bucket["first_seen_at"] = ts
            if last_seen is None or ts > last_seen:
                bucket["last_seen_at"] = ts


def _detect_anomalies(
    by_epic: Mapping[str, Mapping[str, Any]],
    by_role: Mapping[str, Mapping[str, Any]],
    by_ticket: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    anomalies: list[dict[str, Any]] = []

    # 1. runaway_retry_loop (epic level and ticket/slot level)
    flagged_retry_epics: set[str] = set()
    for epic, stats in sorted(by_epic.items()):
        attempts = int(stats["attempts"])
        retries = int(stats["retries"])
        ratio = float(stats["retry_waste_ratio"])
        if (attempts >= RETRY_LOOP_MIN_EVENTS or retries >= RETRY_LOOP_MIN_EVENTS) and ratio >= RETRY_WASTE_ALERT_THRESHOLD:
            flagged_retry_epics.add(epic)
            severity = "critical" if (ratio >= 0.75 or retries >= 5) else "warning"
            anomalies.append({
                "kind": "runaway_retry_loop",
                "severity": severity,
                "scope": {"epic": epic},
                "evidence": {
                    "attempts": attempts,
                    "retries": retries,
                    "failed_runs": int(stats["failed_runs"]),
                    "retry_waste_ratio": ratio,
                },
                "recommendation": (
                    f"Inspect retry causes on epic {epic}; consider narrowing task scope "
                    "or routing repeated failures to a root-cause investigation before re-dispatching."
                ),
            })

    for _key, raw_ticket in sorted(by_ticket.items()):
        epic = str(raw_ticket["epic"])
        if epic in flagged_retry_epics:
            continue
        ticket = str(raw_ticket["ticket"])
        retries = int(raw_ticket["retries"])
        failed_runs = int(raw_ticket["failed_runs"])
        attempts = int(raw_ticket["attempts"])
        if retries >= RETRY_LOOP_MIN_EVENTS or failed_runs >= RETRY_LOOP_MIN_EVENTS:
            ratio = round(retries / max(1, attempts), 4)
            severity = "critical" if (retries >= 5 or failed_runs >= 5) else "warning"
            anomalies.append({
                "kind": "runaway_retry_loop",
                "severity": severity,
                "scope": {"epic": epic, "ticket": ticket},
                "evidence": {
                    "attempts": attempts,
                    "retries": retries,
                    "failed_runs": failed_runs,
                    "retry_waste_ratio": ratio,
                },
                "recommendation": (
                    f"Pause automated retries on {ticket} (epic {epic}) and inspect failure logs "
                    "to break the retry loop."
                ),
            })

    # 2. high_cost_zero_merge_stall (epic level)
    for epic, stats in sorted(by_epic.items()):
        if int(stats["merged_prs"]) != 0:
            continue
        spend_usd = float(stats["spend_usd"])
        total_tokens = int(stats["total_tokens"])
        if spend_usd >= ZERO_MERGE_SPEND_ALERT_USD or total_tokens >= ZERO_MERGE_TOKEN_ALERT:
            severity = (
                "critical"
                if (spend_usd >= 1.0 or total_tokens >= 200_000)
                else "warning"
            )
            anomalies.append({
                "kind": "high_cost_zero_merge_stall",
                "severity": severity,
                "scope": {"epic": epic},
                "evidence": {
                    "spend_usd": spend_usd,
                    "total_tokens": total_tokens,
                    "attempts": int(stats["attempts"]),
                    "merged_prs": 0,
                },
                "recommendation": (
                    f"Epic {epic} accumulated spend/tokens with zero merged PRs; verify blockers, "
                    "PR review state, or split into smaller mergeable slices."
                ),
            })

    # 3. model_tier_cost_anomaly (role peer/tier comparison)
    role_spend_per_attempt: dict[str, float] = {}
    role_tokens_per_attempt: dict[str, float] = {}
    for role, stats in by_role.items():
        attempts = max(1, int(stats["attempts"]))
        spend_usd = float(stats["spend_usd"])
        total_tokens = int(stats["total_tokens"])
        if bool(stats["metered"]) and spend_usd > 0.0:
            role_spend_per_attempt[role] = spend_usd / attempts
        if total_tokens > 0:
            role_tokens_per_attempt[role] = total_tokens / attempts

    median_spend = (
        statistics.median(role_spend_per_attempt.values())
        if len(role_spend_per_attempt) >= 2
        else None
    )
    median_tokens = (
        statistics.median(role_tokens_per_attempt.values())
        if len(role_tokens_per_attempt) >= 2
        else None
    )
    higher_tier_spend = [
        role_spend_per_attempt[r]
        for r in _HIGHER_TIER_ROLES
        if r in role_spend_per_attempt and role_spend_per_attempt[r] > 0.0
    ]
    higher_tier_baseline = (
        statistics.median(higher_tier_spend) if higher_tier_spend else None
    )

    for role, stats in sorted(by_role.items()):
        spend_usd = float(stats["spend_usd"])
        total_tokens = int(stats["total_tokens"])
        reasons: list[str] = []
        max_ratio = 0.0
        evidence: dict[str, Any] = {
            "spend_usd": spend_usd,
            "total_tokens": total_tokens,
            "attempts": int(stats["attempts"]),
            "merged_prs": int(stats["merged_prs"]),
        }

        if role in role_spend_per_attempt and spend_usd >= TIER_OUTLIER_MIN_SPEND_USD:
            spa = role_spend_per_attempt[role]
            if median_spend and median_spend > 0.0:
                ratio = spa / median_spend
                if ratio >= TIER_OUTLIER_MULTIPLIER:
                    max_ratio = max(max_ratio, ratio)
                    evidence["spend_per_attempt_usd"] = round(spa, 6)
                    evidence["peer_median_spend_per_attempt_usd"] = round(median_spend, 6)
                    evidence["spend_outlier_ratio"] = round(ratio, 2)
                    reasons.append(f"spend/attempt is {ratio:.2f}x peer median")
            if role in _LEAF_ROLES and higher_tier_baseline and higher_tier_baseline > 0.0:
                ht_ratio = spa / higher_tier_baseline
                if ht_ratio >= TIER_OUTLIER_MULTIPLIER:
                    max_ratio = max(max_ratio, ht_ratio)
                    evidence["higher_tier_baseline_spend_per_attempt_usd"] = round(
                        higher_tier_baseline, 6
                    )
                    evidence["leaf_vs_higher_tier_ratio"] = round(ht_ratio, 2)
                    reasons.append(f"leaf role spend/attempt is {ht_ratio:.2f}x higher-tier median")

        if (
            not reasons
            and role in role_tokens_per_attempt
            and total_tokens >= TIER_OUTLIER_MIN_TOKENS
            and median_tokens
            and median_tokens > 0.0
        ):
            tpa = role_tokens_per_attempt[role]
            ratio = tpa / median_tokens
            if ratio >= TIER_OUTLIER_MULTIPLIER:
                max_ratio = max(max_ratio, ratio)
                evidence["tokens_per_attempt"] = round(tpa, 2)
                evidence["peer_median_tokens_per_attempt"] = round(median_tokens, 2)
                evidence["token_outlier_ratio"] = round(ratio, 2)
                reasons.append(f"tokens/attempt is {ratio:.2f}x peer median")

        if reasons:
            severity = (
                "critical" if max_ratio >= TIER_OUTLIER_MULTIPLIER * 2.0 else "warning"
            )
            anomalies.append({
                "kind": "model_tier_cost_anomaly",
                "severity": severity,
                "scope": {"role": role},
                "evidence": evidence,
                "recommendation": (
                    f"Review model tier routing and prompt footprint for role '{role}' "
                    f"({'; '.join(reasons)})."
                ),
            })

    # 4. idle_rotation_waste (ticket/epic level, purely observational)
    for _key, raw_ticket in sorted(by_ticket.items()):
        epic = str(raw_ticket["epic"])
        ticket = str(raw_ticket["ticket"])
        attempts = int(raw_ticket["attempts"])
        merged_prs = int(raw_ticket["merged_prs"])
        total_tokens = int(raw_ticket["total_tokens"])
        spend_usd = round(float(raw_ticket["spend_usd"]), 6)
        idle_events = int(raw_ticket.get("idle_rotation_events", 0))
        if (idle_events > 0) or (
            total_tokens == 0 and merged_prs == 0 and attempts >= IDLE_ROTATION_MIN_ATTEMPTS
        ):
            severity = "warning" if spend_usd < ZERO_MERGE_SPEND_ALERT_USD else "critical"
            anomalies.append({
                "kind": "idle_rotation_waste",
                "severity": severity,
                "scope": {"epic": epic, "ticket": ticket},
                "evidence": {
                    "attempts": attempts,
                    "spend_usd": spend_usd,
                    "total_tokens": total_tokens,
                    "merged_prs": merged_prs,
                    "idle_rotation_events": idle_events,
                },
                "recommendation": (
                    f"Ticket {ticket} (epic {epic}) shows idle rotation waste "
                    "with zero merged PRs; verify dispatch readiness before rotating."
                ),
            })

    # 5. stuck_lane_waste (ticket/lane level, purely observational)
    for _key, raw_ticket in sorted(by_ticket.items()):
        epic = str(raw_ticket["epic"])
        ticket = str(raw_ticket["ticket"])
        attempts = int(raw_ticket["attempts"])
        merged_prs = int(raw_ticket["merged_prs"])
        stuck_events = int(raw_ticket.get("stuck_lane_events", 0))
        first_dt = raw_ticket.get("first_seen_at")
        last_dt = raw_ticket.get("last_seen_at")
        duration_hours = (
            round((last_dt - first_dt).total_seconds() / 3600.0, 4)
            if isinstance(first_dt, datetime) and isinstance(last_dt, datetime) and last_dt > first_dt
            else None
        )
        if stuck_events > 0 or (
            attempts >= STUCK_LANE_MIN_ATTEMPTS
            and merged_prs == 0
            and duration_hours is not None
            and duration_hours >= STUCK_LANE_MIN_DURATION_HOURS
        ):
            severity = "critical" if stuck_events >= 2 or (duration_hours or 0.0) >= 6.0 else "warning"
            anomalies.append({
                "kind": "stuck_lane_waste",
                "severity": severity,
                "scope": {"epic": epic, "ticket": ticket},
                "evidence": {
                    "attempts": attempts,
                    "merged_prs": merged_prs,
                    "stuck_lane_events": stuck_events,
                    "duration_hours": duration_hours,
                    "spend_usd": round(float(raw_ticket["spend_usd"]), 6),
                },
                "recommendation": (
                    f"Lane {ticket} (epic {epic}) appears stuck with zero merged PRs; "
                    "inspect blocker logs, stale locks, or handoff state before re-dispatching."
                ),
            })

    return anomalies


def analyze_swarm_roi_forensics(
    repo_root: str | Path | None = None,
    *,
    ops_dir: str | Path | None = None,
    records: Sequence[Mapping[str, Any]] | None = None,
    since: str = "all",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Analyze swarm cost and shift-ROI receipts (read-only, pure Python)."""
    if since not in VALID_SINCE_WINDOWS:
        raise ValueError(
            f"Invalid since window {since!r}; expected one of {VALID_SINCE_WINDOWS}."
        )

    ref_now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    cutoff = (
        ref_now - _WINDOW_DELTAS[since] if since in _WINDOW_DELTAS else None
    )

    state: dict[str, Any] = {
        "sources_scanned": [],
        "malformed_records": 0,
        "malformed_samples": [],
    }
    by_epic_raw: dict[str, dict[str, Any]] = {}
    by_role_raw: dict[str, dict[str, Any]] = {}
    by_ticket_raw: dict[str, dict[str, Any]] = {}
    totals_raw = _new_bucket()
    cascade_tiers: dict[str, dict[str, Any]] = {
        key: {
            "calls": 0,
            "realized_spend_usd": 0.0,
            "input_tokens": 0,
            "output_tokens": 0,
            "observed": False,
            "cost_metered": False,
        }
        for key in ("s0_blood", "s1_jev", "s2a_openrouter", "s2b_swarm")
    }
    records_ingested = 0

    def _process(items: Sequence[Mapping[str, Any]], source_label: str = "records") -> None:
        nonlocal records_ingested
        for item in items:
            if not isinstance(item, Mapping):
                _record_malformed(state, source_label, "entry is not a mapping")
                continue
            ts = _extract_timestamp(item)
            if not _in_since_window(ts, since, cutoff):
                continue
            _spend, _metered, spend_err = _extract_spend_strict(item)
            if spend_err is not None:
                _record_malformed(state, source_label, spend_err)
                continue
            _ingest_record(
                item,
                by_epic=by_epic_raw,
                by_role=by_role_raw,
                by_ticket=by_ticket_raw,
                totals=totals_raw,
                ts=ts,
            )
            _ingest_cascade_tier_record(item, cascade_tiers)
            records_ingested += 1

    resolved_ops = _resolve_ops_dir(repo_root, ops_dir)
    if resolved_ops is not None and resolved_ops.is_dir():
        runs_dir = resolved_ops / "runs"
        if runs_dir.is_dir():
            for done_path in sorted(runs_dir.rglob("DONE.json")):
                if done_path.is_file():
                    label = done_path.relative_to(resolved_ops).as_posix()
                    state["sources_scanned"].append(label)
                    _process(_load_json_file(done_path, label, state))

        shifts_dir = resolved_ops / "shifts"
        if shifts_dir.is_dir():
            for shift_path in sorted(shifts_dir.glob("*.json")):
                if shift_path.is_file():
                    label = shift_path.relative_to(resolved_ops).as_posix()
                    state["sources_scanned"].append(label)
                    _process(_load_json_file(shift_path, label, state))

        for jsonl_name in ("jev_receipts.jsonl", "openrouter_receipts.jsonl"):
            jsonl_path = resolved_ops / jsonl_name
            if jsonl_path.is_file():
                state["sources_scanned"].append(jsonl_name)
                _process(_load_jsonl_file(jsonl_path, jsonl_name, state))

        db_path = resolved_ops / "budget_ledger.db"
        if db_path.is_file():
            state["sources_scanned"].append("budget_ledger.db")
            _process(_load_budget_ledger_db(db_path, "budget_ledger.db", state))

    if records is not None:
        state["sources_scanned"].append("in_memory_records")
        _process(records)

    by_epic = {k: _finalize_bucket(by_epic_raw[k]) for k in sorted(by_epic_raw)}
    by_role = {k: _finalize_bucket(by_role_raw[k]) for k in sorted(by_role_raw)}
    totals = _finalize_bucket(totals_raw)
    metered_roles = sorted(r for r, b in by_role.items() if b["metered"])
    unmetered_roles = sorted(r for r, b in by_role.items() if not b["metered"])
    anomalies = _detect_anomalies(by_epic, by_role, by_ticket_raw)
    cascade_savings_breakdown = compute_s0_s1_vs_s2_savings(
        {"observed": records_ingested > 0, "tiers": cascade_tiers}
    )

    return {
        "schema_version": SWARM_ROI_FORENSICS_SCHEMA_VERSION,
        "since": since,
        "generated_at": _format_iso_utc(ref_now),
        "observed": records_ingested > 0,
        "sources_scanned": state["sources_scanned"],
        "records_ingested": records_ingested,
        "malformed_records": state["malformed_records"],
        "malformed_samples": state["malformed_samples"],
        "metered_roles": metered_roles,
        "unmetered_roles": unmetered_roles,
        "totals": totals,
        "by_epic": by_epic,
        "by_role": by_role,
        "cascade_savings_breakdown": cascade_savings_breakdown,
        "anomalies": anomalies,
    }


def format_swarm_roi_forensics_summary(report: Mapping[str, Any]) -> str:
    """Format a ``swarm_roi_forensics.v1`` report as concise plain text."""
    since = str(report.get("since") or "all")
    observed = bool(report.get("observed", False))
    ingested = int(report.get("records_ingested") or 0)
    malformed = int(report.get("malformed_records") or 0)
    totals = report.get("totals") if isinstance(report.get("totals"), Mapping) else {}
    metered = list(report.get("metered_roles") or [])
    unmetered = list(report.get("unmetered_roles") or [])
    by_epic = report.get("by_epic") if isinstance(report.get("by_epic"), Mapping) else {}
    by_role = report.get("by_role") if isinstance(report.get("by_role"), Mapping) else {}
    anomalies = list(report.get("anomalies") or [])

    lines = [
        f"Swarm Cost & Shift-ROI Forensics (window: {since}, observed: {'yes' if observed else 'no'})",
        f"  records_ingested={ingested} | malformed_records={malformed} | sources={len(report.get('sources_scanned') or [])}",
    ]
    if not observed:
        lines.append("  No swarm forensic records observed in this window (no fabricated figures).")
        return "\n".join(lines)

    spend_per_pr = totals.get("spend_per_merged_pr_usd")
    tok_per_pr = totals.get("tokens_per_merged_pr")
    spend_pr_txt = f"${float(spend_per_pr):.4f}" if spend_per_pr is not None else "n/a"
    tok_pr_txt = f"{float(tok_per_pr):.1f}" if tok_per_pr is not None else "n/a"
    lines.append(
        f"  totals: spend=${float(totals.get('spend_usd') or 0.0):.6f} | "
        f"tokens={int(totals.get('total_tokens') or 0)} | "
        f"attempts={int(totals.get('attempts') or 0)} | "
        f"retries={int(totals.get('retries') or 0)} | "
        f"merged_prs={int(totals.get('merged_prs') or 0)} | "
        f"retry_waste={float(totals.get('retry_waste_ratio') or 0.0) * 100.0:.1f}% | "
        f"spend/PR={spend_pr_txt} | tokens/PR={tok_pr_txt}"
    )
    lines.append(
        f"  metered_roles={', '.join(metered) if metered else 'none'} | "
        f"unmetered_roles={', '.join(unmetered) if unmetered else 'none'}"
    )

    if by_epic:
        lines.append("  by_epic:")
        for epic, stats in by_epic.items():
            lines.append(
                f"    - {epic}: spend=${float(stats.get('spend_usd') or 0.0):.4f} "
                f"tokens={int(stats.get('total_tokens') or 0)} "
                f"retries={int(stats.get('retries') or 0)}/{int(stats.get('attempts') or 0)} "
                f"merged_prs={int(stats.get('merged_prs') or 0)}"
            )

    if by_role:
        lines.append("  by_role:")
        for role, stats in by_role.items():
            tag = "metered" if stats.get("metered") else "unmetered"
            lines.append(
                f"    - {role} ({tag}): spend=${float(stats.get('spend_usd') or 0.0):.4f} "
                f"tokens={int(stats.get('total_tokens') or 0)} "
                f"retries={int(stats.get('retries') or 0)}/{int(stats.get('attempts') or 0)} "
                f"merged_prs={int(stats.get('merged_prs') or 0)}"
            )

    if anomalies:
        lines.append(f"  anomalies ({len(anomalies)}):")
        for item in anomalies:
            lines.append(
                f"    - [{item.get('severity', 'info')}] {item.get('kind', 'unknown')} "
                f"scope={item.get('scope', {})}: {item.get('recommendation', '')}"
            )
    else:
        lines.append("  anomalies: none")

    return "\n".join(lines)


def format_swarm_roi_forensics_json(report: Mapping[str, Any]) -> str:
    """Format a ``swarm_roi_forensics.v1`` report as deterministic sorted JSON."""
    return json.dumps(dict(report), indent=2, sort_keys=True)


def format_swarm_roi_forensics_markdown(report: Mapping[str, Any]) -> str:
    """Format a ``swarm_roi_forensics.v1`` report as concise Markdown."""
    since = str(report.get("since") or "all")
    observed = bool(report.get("observed", False))
    lines = [
        f"## Swarm Cost & Shift-ROI Forensics (`{since}`)",
        "",
    ]
    if not observed:
        lines.append("No swarm forensic records observed in this window (no fabricated figures).")
        return "\n".join(lines)

    totals = report.get("totals") if isinstance(report.get("totals"), Mapping) else {}
    burn_usd = totals.get("burn_rate_usd_per_hour")
    burn_tok = totals.get("burn_rate_tokens_per_hour")
    burn_usd_txt = f"${float(burn_usd):.4f}/h" if burn_usd is not None else "n/a"
    burn_tok_txt = f"{float(burn_tok):.1f}/h" if burn_tok is not None else "n/a"
    lines.extend([
        (
            f"- **Records ingested:** {int(report.get('records_ingested') or 0)} "
            f"(malformed: {int(report.get('malformed_records') or 0)})"
        ),
        (
            f"- **Totals:** spend=${float(totals.get('spend_usd') or 0.0):.6f}, "
            f"tokens={int(totals.get('total_tokens') or 0)}, "
            f"merged_prs={int(totals.get('merged_prs') or 0)}, "
            f"burn_rate={burn_usd_txt} ({burn_tok_txt} tok)"
        ),
        "",
    ])

    by_epic = report.get("by_epic") if isinstance(report.get("by_epic"), Mapping) else {}
    if by_epic:
        lines.extend([
            "### Per-Epic Burn Rates",
            "| Epic | Spend (USD) | Tokens | Merged PRs | USD/h | Tokens/h |",
            "| :--- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for epic, stats in by_epic.items():
            e_burn_usd = stats.get("burn_rate_usd_per_hour")
            e_burn_tok = stats.get("burn_rate_tokens_per_hour")
            lines.append(
                f"| {epic} | ${float(stats.get('spend_usd') or 0.0):.4f} "
                f"| {int(stats.get('total_tokens') or 0)} "
                f"| {int(stats.get('merged_prs') or 0)} "
                f"| {f'${float(e_burn_usd):.4f}' if e_burn_usd is not None else 'n/a'} "
                f"| {f'{float(e_burn_tok):.1f}' if e_burn_tok is not None else 'n/a'} |"
            )
        lines.append("")

    csb = report.get("cascade_savings_breakdown")
    if isinstance(csb, Mapping) and csb.get("observed"):
        lines.extend([
            "### Counterfactual Cascade Savings (S0+S1 vs S2)",
            (
                f"- **Provenance:** `{csb.get('provenance', 'derived_counterfactual')}` "
                f"(S1 model: `{csb.get('s1_model', MODEL_SLUG_JEV_1_16_0)}`)"
            ),
            (
                f"- **S0+S1:** calls={int(csb.get('s0_s1_calls') or 0)}, "
                f"spend=${float(csb.get('s0_s1_spend_usd') or 0.0):.6f}, "
                f"tokens={int(csb.get('s0_s1_tokens') or 0)}"
            ),
            (
                f"- **S2:** calls={int(csb.get('s2_calls') or 0)}, "
                f"spend=${float(csb.get('s2_spend_usd') or 0.0):.6f}, "
                f"tokens={int(csb.get('s2_tokens') or 0)}"
            ),
            (
                f"- **Estimated Savings:** ${float(csb.get('usd_saved') or 0.0):.6f} "
                f"({float(csb.get('savings_pct') or 0.0):.1f}%) vs baseline "
                f"${float(csb.get('baseline_usd') or 0.0):.6f}"
            ),
            "",
        ])

    anomalies = list(report.get("anomalies") or [])
    if anomalies:
        lines.append(f"### Anomalies ({len(anomalies)})")
        for item in anomalies:
            lines.append(
                f"- **[{item.get('severity', 'info')}] `{item.get('kind', 'unknown')}`** "
                f"(`{item.get('scope', {})}`): {item.get('recommendation', '')}"
            )
    else:
        lines.append("### Anomalies\n- None detected.")

    return "\n".join(lines)


__all__ = [
    "IDLE_ROTATION_MIN_ATTEMPTS",
    "RETRY_LOOP_MIN_EVENTS",
    "RETRY_WASTE_ALERT_THRESHOLD",
    "STUCK_LANE_MIN_ATTEMPTS",
    "STUCK_LANE_MIN_DURATION_HOURS",
    "SWARM_ROI_FORENSICS_SCHEMA_VERSION",
    "TIER_OUTLIER_MIN_SPEND_USD",
    "TIER_OUTLIER_MIN_TOKENS",
    "TIER_OUTLIER_MULTIPLIER",
    "VALID_SINCE_WINDOWS",
    "ZERO_MERGE_SPEND_ALERT_USD",
    "ZERO_MERGE_TOKEN_ALERT",
    "analyze_swarm_roi_forensics",
    "format_swarm_roi_forensics_json",
    "format_swarm_roi_forensics_markdown",
    "format_swarm_roi_forensics_summary",
]
