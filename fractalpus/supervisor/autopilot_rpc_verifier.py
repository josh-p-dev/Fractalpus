"""Deterministic, strictly read-only Sovereign Autopilot RPC/CLI Health Bridge
and Workspace Parity Verifier.

Pure Python 3.10+ stdlib only. This module NEVER mutates state files, NEVER
creates/touches/deletes PID locks, NEVER writes to the capability ledger, and
NEVER kills, stops, or restarts any process.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.doctor_cells._common import _sha256_file
from fractalpus.doctor_cells.native_blood import (
    _find_native_binary,
    _lookup_native_sums_entry,
)
from fractalpus.hook_isolation_canary import (
    audit_hooks_pure_stdlib,
    run_hook_isolation_canary,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.supervisor.common import (
    TERMINAL_SHIFT_STATUSES,
    _default_parse_git_worktree_porcelain,
    _default_run_cmd_capture,
    _is_pid_alive,
    is_retired_entry,
)
from fractalpus.supervisor.liveness import (
    detect_active_background_tasks,
    find_child_transcript_paths,
)

try:
    from fractalpus.octopus_ledger.emitter import normalize_provenance
except ImportError:  # pragma: no cover - pure stdlib fallback
    normalize_provenance = None  # type: ignore[assignment]

SCHEMA_VERSION = "1.0"
PRODUCER_ID = "fractalpus.supervisor.autopilot_rpc_verifier"
CONSUMER_ID = "cli.autopilot_verify"
NUDGE_THRESHOLD_S = 120.0
PARENT_ALERT_THRESHOLD_S = 240.0
DEFAULT_STATE_MAX_AGE_S = 300.0
NATIVE_SUMS_FILENAMES: tuple[str, ...] = (
    "fractalpus-native-SHA256SUMS.txt",
    "SHA256SUMS.txt",
)

_VALID_PROVENANCES: tuple[str, ...] = (
    "live_execution",
    "dry_run",
    "synthetic_test",
)
_AUTOPILOT_REQUIRED_KEYS: tuple[str, ...] = (
    "pid",
    "status",
    "tick_count",
    "last_tick_utc",
    "subsystems",
    "last_errors",
)
_CHILD_TIMESTAMP_KEYS: tuple[str, ...] = (
    "last_heartbeat_ts",
    "last_activity_ts",
    "updated_ts",
    "updated_at",
    "last_updated_utc",
    "started_at",
    "created_at",
)
_NUMERIC_TIMESTAMP_EXACT_KEYS: frozenset[str] = frozenset(
    {"ts", "epoch", "backoff_sec", "duration_ms"}
)
_HEARTBEAT_LANE_TIMESTAMP_KEYS: frozenset[str] = frozenset(
    {"nudged_at", "rescued_at", "last_nudge_error_at"}
)


def _normalize_provenance_strict(provenance: Any) -> str:
    if normalize_provenance is not None:
        return normalize_provenance(provenance, strict=True)
    if isinstance(provenance, str) and provenance.strip() in _VALID_PROVENANCES:
        return provenance.strip()
    raise ValueError(
        f"Invalid provenance {provenance!r}; expected one of {_VALID_PROVENANCES}"
    )


def _reject_non_finite_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {token!r}")


def _strict_parse_float(token: str) -> float:
    val = float(token)
    if not math.isfinite(val):
        raise ValueError(f"Non-finite JSON float rejected: {token!r}")
    return val


def _read_json_strict(path: Path) -> tuple[Any, str | None]:
    """Read and parse JSON strictly, rejecting NaN, Infinity, -Infinity, and float overflow."""
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError, UnicodeError) as exc:
        return None, f"read_error:{type(exc).__name__}"
    if not raw_text.strip():
        return None, "empty_json"
    try:
        parsed = json.loads(
            raw_text,
            parse_constant=_reject_non_finite_constant,
            parse_float=_strict_parse_float,
        )
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        return None, f"invalid_json:{type(exc).__name__}"
    return parsed, None


def _is_valid_positive_int(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, int):
        return False
    max_pid = 0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF
    return 1 <= val <= max_pid


def _is_non_negative_finite_number(val: Any) -> bool:
    if not isinstance(val, (int, float)) or isinstance(val, bool):
        return False
    try:
        fval = float(val)
    except (OverflowError, ValueError):
        return False
    return math.isfinite(fval) and fval >= 0.0


def _parse_iso_ts(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp string into a finite POSIX epoch float."""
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
    try:
        ts = float(dt.timestamp())
    except (OSError, OverflowError, ValueError):
        return None
    return ts if math.isfinite(ts) else None


def _parse_timestamp_value(raw: Any) -> tuple[float | None, str | None]:
    """Parse a numeric epoch or ISO-8601 string timestamp, rejecting bad values.

    Returns ``(epoch_s, error_reason)``. ``(None, None)`` indicates empty/unset.
    """
    if raw is None or raw == "":
        return None, None
    if isinstance(raw, bool):
        return None, "bool_not_timestamp"
    if isinstance(raw, (int, float)):
        try:
            fval = float(raw)
        except (OverflowError, ValueError):
            return None, "non_finite"
        if not math.isfinite(fval):
            return None, "non_finite"
        if fval < 0.0:
            return None, "negative"
        return fval, None
    if isinstance(raw, str):
        if not raw.strip():
            return None, None
        parsed = _parse_iso_ts(raw)
        if parsed is None:
            return None, "invalid_iso"
        if parsed < 0.0:
            return None, "negative"
        return parsed, None
    return None, "invalid_type"


def _is_timestamp_or_duration_key(key: str) -> bool:
    low = key.lower()
    return low in _NUMERIC_TIMESTAMP_EXACT_KEYS or low.endswith(("_ts", "_at"))


def _find_invalid_numeric_fields(
    obj: Any,
    *,
    prefix: str = "",
) -> list[str]:
    """Recursively detect non-finite floats or invalid timestamp/duration fields."""
    bad: list[str] = []
    if isinstance(obj, Mapping):
        for raw_key, val in obj.items():
            key = str(raw_key)
            path = f"{prefix}.{key}" if prefix else key
            if isinstance(val, float) and not math.isfinite(val):
                bad.append(path)
                continue
            if _is_timestamp_or_duration_key(key):
                if isinstance(val, bool):
                    bad.append(path)
                elif isinstance(val, (int, float)):
                    if not _is_non_negative_finite_number(val):
                        bad.append(path)
                elif isinstance(val, str) and val.strip():
                    low = key.lower()
                    if low in _NUMERIC_TIMESTAMP_EXACT_KEYS or low.endswith("_ts") or (
                        low.endswith("_at") or low in _HEARTBEAT_LANE_TIMESTAMP_KEYS
                    ) and _parse_iso_ts(val) is None:
                        bad.append(path)
            if isinstance(val, (Mapping, list)):
                bad.extend(_find_invalid_numeric_fields(val, prefix=path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            path = f"{prefix}[{idx}]"
            if isinstance(item, float) and not math.isfinite(item):
                bad.append(path)
            elif isinstance(item, (Mapping, list)):
                bad.extend(_find_invalid_numeric_fields(item, prefix=path))
    return bad


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_decision_contract(
    *,
    producer_id: str = PRODUCER_ID,
    consumer_id: str = CONSUMER_ID,
    activation_mechanism: str = (
        "fractalpus.supervisor.autopilot_rpc_verifier:verify_workspace_parity"
    ),
    default_on: bool = True,
) -> dict[str, Any]:
    """Build a DecisionContractV1 dict for verifier telemetry."""
    return {
        "schema_version": "DecisionContractV1",
        "producer_id": str(producer_id),
        "identified_consumer": str(consumer_id),
        "activation_mechanism": str(activation_mechanism),
        "default_on": bool(default_on),
    }


def build_decision_effect(
    *,
    producer_id: str = PRODUCER_ID,
    effective: bool,
    before: Any,
    after: Any,
    receipt_id: str,
    provenance: str = "live_execution",
    crash_count: int = 0,
) -> dict[str, Any]:
    """Build a DecisionEffectV1 dict with strict provenance validation."""
    canonical_prov = _normalize_provenance_strict(provenance)
    crashes = max(0, int(crash_count))
    is_effective = bool(effective) and crashes == 0
    return {
        "schema_version": "DecisionEffectV1",
        "producer_id": str(producer_id),
        "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
        "provenance": canonical_prov,
        "crash_count": crashes,
        "behavioral_delta": {
            "changed": is_effective,
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }


def check_pid_lock_liveness(
    pid_path: Path | str,
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
) -> dict[str, Any]:
    """Strictly read-only liveness check for an autopilot PID lock JSON file."""
    path = Path(pid_path)
    base: dict[str, Any] = {
        "ok": False,
        "status": "missing",
        "path": str(path),
        "exists": False,
        "pid": None,
        "alive": False,
        "started_utc": None,
        "repo_dir": None,
        "issues": [],
    }
    if not path.exists():
        base["issues"] = ["pid_lock_missing"]
        return base
    if not path.is_file():
        base["exists"] = True
        base["status"] = "corrupt"
        base["issues"] = ["pid_lock_corrupt_json"]
        return base

    base["exists"] = True
    data, err = _read_json_strict(path)
    if err is not None or not isinstance(data, dict):
        base["status"] = "corrupt"
        base["issues"] = ["pid_lock_corrupt_json"]
        return base

    issues: list[str] = []
    raw_started_utc = data.get("started_utc")
    started_utc = raw_started_utc.strip() if isinstance(raw_started_utc, str) and raw_started_utc.strip() else None
    raw_repo_dir = data.get("repo_dir")
    repo_dir = raw_repo_dir.strip() if isinstance(raw_repo_dir, str) and raw_repo_dir.strip() else None
    base["started_utc"] = started_utc
    base["repo_dir"] = repo_dir

    invalid_ts_fields = _find_invalid_numeric_fields(data)
    if (
        "started_utc" in data
        and data.get("started_utc") not in (None, "")
        and _parse_iso_ts(data.get("started_utc")) is None
    ):
        invalid_ts_fields.append("started_utc")
    if invalid_ts_fields:
        issues.append("pid_lock_invalid_timestamp")

    raw_pid = data.get("pid")
    if not _is_valid_positive_int(raw_pid):
        issues.append("pid_lock_invalid_pid")
        base["pid"] = None
        base["status"] = "invalid_pid"
        base["issues"] = _dedupe(issues)
        return base

    pid = int(raw_pid)
    base["pid"] = pid
    alive_checker = pid_alive_fn or _is_pid_alive
    try:
        alive = bool(alive_checker(pid))
    except OverflowError:
        issues.append("pid_lock_invalid_pid")
        base["alive"] = False
        base["status"] = "invalid_pid"
        base["ok"] = False
        base["issues"] = _dedupe(issues)
        return base
    base["alive"] = alive

    if "pid_lock_invalid_timestamp" in issues:
        base["status"] = "corrupt"
        base["ok"] = False
        base["issues"] = _dedupe(issues)
        return base

    if not alive:
        issues.append("pid_lock_stale")
        base["status"] = "stale"
        base["ok"] = False
        base["issues"] = _dedupe(issues)
        return base

    base["status"] = "alive"
    base["ok"] = True
    base["issues"] = []
    return base


def _inspect_autopilot_state(
    path: Path,
    *,
    ref_now: float,
    max_age_s: float,
) -> tuple[dict[str, Any], list[str], list[str]]:
    issues: list[str] = []
    warnings: list[str] = []
    info: dict[str, Any] = {
        "ok": False,
        "status": "missing",
        "path": str(path),
        "exists": False,
        "daemon_status": None,
        "pid": None,
        "tick_count": None,
        "last_tick_utc": None,
        "age_s": None,
        "missing_keys": [],
        "error_count": 0,
        "last_errors": [],
    }
    if not path.exists():
        issues.append("autopilot_state_missing")
        return info, issues, warnings
    info["exists"] = True
    if not path.is_file():
        info["status"] = "corrupt"
        issues.append("autopilot_state_corrupt_json")
        return info, issues, warnings

    data, err = _read_json_strict(path)
    if err is not None or not isinstance(data, dict):
        info["status"] = "corrupt"
        issues.append("autopilot_state_corrupt_json")
        return info, issues, warnings

    missing_keys = [k for k in _AUTOPILOT_REQUIRED_KEYS if k not in data]
    info["missing_keys"] = missing_keys
    for k in missing_keys:
        issues.append(f"autopilot_missing_key:{k}")

    raw_status = data.get("status")
    daemon_status = str(raw_status).strip().lower() if isinstance(raw_status, str) else None
    info["daemon_status"] = daemon_status

    raw_pid = data.get("pid")
    if "pid" in data:
        if raw_pid is None and daemon_status != "running":
            info["pid"] = None
        elif _is_valid_positive_int(raw_pid):
            info["pid"] = int(raw_pid)
        else:
            issues.append("autopilot_invalid_pid")

    if "tick_count" in data:
        raw_tc = data.get("tick_count")
        if isinstance(raw_tc, int) and not isinstance(raw_tc, bool) and raw_tc >= 0:
            info["tick_count"] = raw_tc
        else:
            issues.append("autopilot_invalid_tick_count")

    if "subsystems" in data and not isinstance(data.get("subsystems"), dict):
        issues.append("autopilot_invalid_subsystems")

    if "last_errors" in data:
        raw_errors = data.get("last_errors")
        if not isinstance(raw_errors, list):
            issues.append("autopilot_invalid_last_errors")
        elif raw_errors:
            info["error_count"] = len(raw_errors)
            info["last_errors"] = [str(e)[:200] for e in raw_errors[:10]]
            issues.append("autopilot_last_errors_nonempty")

    for bad_field in _dedupe(_find_invalid_numeric_fields(data)):
        issues.append(f"autopilot_invalid_timestamp:{bad_field}")

    raw_last_tick = data.get("last_tick_utc")
    if isinstance(raw_last_tick, str) and raw_last_tick.strip():
        info["last_tick_utc"] = raw_last_tick.strip()
        tick_ts = _parse_iso_ts(raw_last_tick)
        if tick_ts is None:
            issues.append("autopilot_invalid_last_tick_utc")
        else:
            age_s = ref_now - tick_ts
            info["age_s"] = round(age_s, 3)
            if daemon_status == "running" and age_s > max_age_s:
                issues.append("autopilot_state_stale")
            elif age_s < -60.0:
                warnings.append("autopilot_last_tick_in_future")
    elif "last_tick_utc" in data and daemon_status == "running":
        issues.append("autopilot_invalid_last_tick_utc")

    info["ok"] = not issues
    if not issues:
        info["status"] = "degraded" if warnings else "healthy"
    else:
        info["status"] = "unhealthy"
    return info, issues, warnings


def _inspect_heartbeat_state(
    path: Path,
    *,
    ref_now: float,
    max_age_s: float,
) -> tuple[dict[str, Any], list[str], list[str]]:
    issues: list[str] = []
    warnings: list[str] = []
    info: dict[str, Any] = {
        "ok": False,
        "status": "missing",
        "path": str(path),
        "exists": False,
        "updated_at": None,
        "updated_ts": None,
        "age_s": None,
        "lane_count": 0,
        "invalid_lane_count": 0,
    }
    if not path.exists():
        issues.append("heartbeat_state_missing")
        return info, issues, warnings
    info["exists"] = True
    if not path.is_file():
        info["status"] = "corrupt"
        issues.append("heartbeat_state_corrupt_json")
        return info, issues, warnings

    data, err = _read_json_strict(path)
    if err is not None or not isinstance(data, dict):
        info["status"] = "corrupt"
        issues.append("heartbeat_state_corrupt_json")
        return info, issues, warnings

    for bad_field in _dedupe(_find_invalid_numeric_fields(data)):
        issues.append(f"heartbeat_invalid_timestamp:{bad_field}")

    effective_ts: float | None = None
    if "updated_ts" in data and data.get("updated_ts") is not None:
        raw_uts = data.get("updated_ts")
        if _is_non_negative_finite_number(raw_uts):
            effective_ts = float(raw_uts)
            info["updated_ts"] = effective_ts
        else:
            issues.append("heartbeat_invalid_updated_ts")

    if "updated_at" in data and data.get("updated_at") is not None:
        raw_uat = data.get("updated_at")
        info["updated_at"] = raw_uat
        parsed_uat, uat_err = _parse_timestamp_value(raw_uat)
        if uat_err is not None:
            issues.append("heartbeat_invalid_updated_at")
        elif parsed_uat is not None and effective_ts is None:
            effective_ts = parsed_uat

    has_updated_ts = "updated_ts" in data and data.get("updated_ts") not in (None, "")
    has_updated_at = "updated_at" in data and data.get("updated_at") not in (None, "")
    if not has_updated_ts and not has_updated_at:
        warnings.append("heartbeat_missing_updated_at")
    elif effective_ts is not None:
        age_s = ref_now - effective_ts
        info["age_s"] = round(age_s, 3)
        if age_s > max_age_s:
            issues.append("heartbeat_state_stale")
        elif age_s < -60.0:
            warnings.append("heartbeat_updated_in_future")

    if "lanes" in data:
        lanes = data.get("lanes")
        if not isinstance(lanes, dict):
            issues.append("heartbeat_invalid_lanes")
        else:
            info["lane_count"] = len(lanes)
            invalid_lanes = 0
            for lane_id, lane_data in lanes.items():
                if not isinstance(lane_data, dict):
                    invalid_lanes += 1
                    issues.append(f"heartbeat_invalid_lane:{lane_id}")
                    continue
                lane_bad = False
                for tkey in sorted(_HEARTBEAT_LANE_TIMESTAMP_KEYS):
                    if tkey in lane_data and lane_data.get(tkey) not in (None, ""):
                        _, terr = _parse_timestamp_value(lane_data.get(tkey))
                        if terr is not None:
                            lane_bad = True
                            issues.append(
                                f"heartbeat_invalid_timestamp:lanes.{lane_id}.{tkey}"
                            )
                if lane_bad:
                    invalid_lanes += 1
            info["invalid_lane_count"] = invalid_lanes

    issues = _dedupe(issues)
    warnings = _dedupe(warnings)
    info["ok"] = not issues
    if not issues:
        info["status"] = "degraded" if warnings else "healthy"
    else:
        info["status"] = "unhealthy"
    return info, issues, warnings


def verify_state_files(
    repo_root: Path | str,
    *,
    autopilot_status_path: Path | str | None = None,
    heartbeat_state_path: Path | str | None = None,
    now_s: float | None = None,
    max_age_s: float = DEFAULT_STATE_MAX_AGE_S,
) -> dict[str, Any]:
    """Strictly read-only verification of autopilot daemon and heartbeat state JSON files."""
    root = Path(repo_root)
    ap_path = (
        Path(autopilot_status_path)
        if autopilot_status_path is not None
        else root / ".ops" / "autopilot_daemon.json"
    )
    hb_path = (
        Path(heartbeat_state_path)
        if heartbeat_state_path is not None
        else root / ".ops" / "autopilot" / "heartbeat_state.json"
    )
    ref_now = time.time() if now_s is None else float(now_s)
    max_age = float(max_age_s)

    ap_info, ap_issues, ap_warnings = _inspect_autopilot_state(
        ap_path, ref_now=ref_now, max_age_s=max_age
    )
    hb_info, hb_issues, hb_warnings = _inspect_heartbeat_state(
        hb_path, ref_now=ref_now, max_age_s=max_age
    )

    issues = _dedupe([*ap_issues, *hb_issues])
    warnings = _dedupe([*ap_warnings, *hb_warnings])
    ok = not issues
    if issues:
        status = "unhealthy"
    elif warnings:
        status = "degraded"
    else:
        status = "healthy"

    return {
        "ok": ok,
        "status": status,
        "autopilot": ap_info,
        "heartbeat": hb_info,
        "issues": issues,
        "warnings": warnings,
        "now_s": ref_now,
        "max_age_s": max_age,
    }


def _extract_child_card_timestamp(
    card: Mapping[str, Any],
    *,
    cid: str,
    brain_roots: list[Path] | None,
) -> tuple[float | None, str | None, str | None, str | None]:
    """Extract latest activity timestamp from a shift card and transcript mtime.

    Returns ``(timestamp_s, source, corrupt_field, corrupt_reason)``.
    Any present non-empty corrupt timestamp fails immediately without fallback.
    When both a valid card timestamp and a valid transcript mtime exist, the
    newer (maximum) finite non-negative timestamp is returned.
    """
    card_ts: float | None = None
    card_source: str | None = None
    for key in _CHILD_TIMESTAMP_KEYS:
        if key not in card:
            continue
        raw = card.get(key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            continue
        ts, err = _parse_timestamp_value(raw)
        if err is not None:
            return None, key, key, err
        if ts is not None and card_ts is None:
            card_ts = ts
            card_source = key

    newest_tx_mtime: float | None = None
    newest_tx_src: str | None = None

    raw_tx = card.get("transcript_path")
    if isinstance(raw_tx, str) and raw_tx.strip():
        tx_path = Path(raw_tx.strip())
        try:
            if tx_path.is_file():
                mtime = float(tx_path.stat().st_mtime)
                if math.isfinite(mtime) and mtime >= 0.0:
                    newest_tx_mtime = mtime
                    newest_tx_src = "transcript_path"
        except OSError:
            pass

    if cid:
        try:
            tx_paths = find_child_transcript_paths(
                cid, entry=dict(card), brain_roots=brain_roots
            )
        except OSError:
            tx_paths = []
        for tx_path in tx_paths:
            try:
                mtime = float(tx_path.stat().st_mtime)
            except OSError:
                continue
            if not (math.isfinite(mtime) and mtime >= 0.0):
                continue
            if newest_tx_mtime is None or mtime > newest_tx_mtime:
                newest_tx_mtime = mtime
                newest_tx_src = f"transcript_mtime:{tx_path}"

    if card_ts is not None and newest_tx_mtime is not None:
        if newest_tx_mtime > card_ts:
            return newest_tx_mtime, newest_tx_src, None, None
        return card_ts, card_source, None, None
    if card_ts is not None:
        return card_ts, card_source, None, None
    if newest_tx_mtime is not None:
        return newest_tx_mtime, newest_tx_src, None, None
    return None, None, None, None


def evaluate_child_alerts(
    shifts_dir: Path | str | None,
    *,
    now_s: float | None = None,
    nudge_threshold_s: float = NUDGE_THRESHOLD_S,
    parent_alert_threshold_s: float = PARENT_ALERT_THRESHOLD_S,
    brain_roots: list[Path] | None = None,
    bg_task_checker: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    cards: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate active child shift cards for nudge / parent_alert staleness."""
    ref_now = time.time() if now_s is None else float(now_s)
    nudge_s = float(nudge_threshold_s)
    alert_s = float(parent_alert_threshold_s)
    sdir = Path(shifts_dir) if shifts_dir is not None else None

    healthy: list[dict[str, Any]] = []
    nudges: list[dict[str, Any]] = []
    parent_alerts: list[dict[str, Any]] = []
    corrupt_cards: list[dict[str, Any]] = []
    issues: list[str] = []
    warnings: list[str] = []
    evaluated_count = 0
    excluded_retired_count = 0
    shifts_dir_missing = False

    card_items: list[tuple[str, Any]] = []
    if cards is not None:
        for idx, card in enumerate(cards):
            card_items.append((f"card[{idx}]", card))
    elif sdir is None or not sdir.is_dir():
        shifts_dir_missing = True
        warnings.append("shifts_dir_missing")
    else:
        try:
            card_paths = sorted(sdir.glob("*.json"))
        except OSError as exc:
            corrupt_cards.append({"path": str(sdir), "error": f"scan_error:{type(exc).__name__}"})
            issues.append(f"shifts_dir_scan_error:{type(exc).__name__}")
            card_paths = []
        for cp in card_paths:
            parsed, err = _read_json_strict(cp)
            if err is not None or not isinstance(parsed, dict):
                corrupt_cards.append(
                    {
                        "path": str(cp),
                        "alert_level": "corrupt_card",
                        "error": err or "not_a_dict",
                    }
                )
                issues.append(f"corrupt_shift_card:{cp.name}")
                continue
            card_items.append((str(cp), parsed))

    for source_label, card in card_items:
        if not isinstance(card, dict):
            corrupt_cards.append(
                {
                    "path": source_label,
                    "alert_level": "corrupt_card",
                    "error": "not_a_dict",
                }
            )
            issues.append(f"corrupt_shift_card:{source_label}")
            continue

        raw_status = str(card.get("status") or "").strip().lower()
        if (
            is_retired_entry(card)
            or raw_status in TERMINAL_SHIFT_STATUSES
            or card.get("done") is True
            or card.get("active") is False
        ):
            excluded_retired_count += 1
            continue

        evaluated_count += 1
        cid = str(card.get("conversation_id") or card.get("cid") or "").strip()
        slot = str(card.get("slot") or "").strip()
        ident = cid or slot or source_label

        ts, ts_source, corrupt_field, corrupt_reason = _extract_child_card_timestamp(
            card, cid=cid, brain_roots=brain_roots
        )
        if corrupt_field is not None:
            record = {
                "conversation_id": cid,
                "slot": slot,
                "path": source_label,
                "alert_level": "corrupt_timestamp",
                "field": corrupt_field,
                "error": corrupt_reason,
                "background_task_active": False,
            }
            corrupt_cards.append(record)
            issues.append(f"child_corrupt_timestamp:{ident}:{corrupt_field}")
            continue

        if bg_task_checker is not None:
            bg_res = bg_task_checker(cid, now_s=ref_now)
        else:
            bg_res = detect_active_background_tasks(
                cid, brain_roots=brain_roots, entry=card, now_s=ref_now
            )
        bg_active = bool(bg_res[0]) if isinstance(bg_res, tuple) else bool(bg_res)
        bg_info = (
            dict(bg_res[1])
            if isinstance(bg_res, tuple) and len(bg_res) > 1 and isinstance(bg_res[1], Mapping)
            else {}
        )

        if bg_active:
            age_s = round(max(0.0, ref_now - ts), 3) if ts is not None else None
            healthy.append(
                {
                    "conversation_id": cid,
                    "slot": slot,
                    "path": source_label,
                    "alert_level": "healthy",
                    "age_s": age_s,
                    "timestamp_source": ts_source,
                    "background_task_active": True,
                    "background_task_info": bg_info,
                }
            )
            continue

        if ts is None:
            record = {
                "conversation_id": cid,
                "slot": slot,
                "path": source_label,
                "alert_level": "corrupt_timestamp",
                "field": None,
                "error": "missing_timestamp",
                "background_task_active": False,
            }
            corrupt_cards.append(record)
            issues.append(f"child_missing_timestamp:{ident}")
            continue

        age_s = ref_now - ts
        entry_info: dict[str, Any] = {
            "conversation_id": cid,
            "slot": slot,
            "path": source_label,
            "age_s": round(age_s, 3),
            "timestamp_source": ts_source,
            "background_task_active": False,
        }
        if age_s < nudge_s:
            entry_info["alert_level"] = "healthy"
            healthy.append(entry_info)
        elif age_s < alert_s:
            entry_info["alert_level"] = "nudge"
            nudges.append(entry_info)
        else:
            entry_info["alert_level"] = "parent_alert"
            parent_alerts.append(entry_info)
            issues.append(f"child_parent_alert:{ident}:age_s={age_s:.1f}")

    issues = _dedupe(issues)
    ok = not parent_alerts and not corrupt_cards
    if parent_alerts:
        status = "parent_alert"
    elif corrupt_cards:
        status = "degraded"
    elif nudges:
        status = "nudge"
    elif shifts_dir_missing:
        status = "missing"
    else:
        status = "healthy"

    return {
        "ok": ok,
        "status": status,
        "shifts_dir": str(sdir) if sdir is not None else None,
        "evaluated_count": evaluated_count,
        "excluded_retired_count": excluded_retired_count,
        "healthy": healthy,
        "nudges": nudges,
        "parent_alerts": parent_alerts,
        "corrupt_cards": corrupt_cards,
        "nudge_threshold_s": nudge_s,
        "parent_alert_threshold_s": alert_s,
        "now_s": ref_now,
        "issues": issues,
        "warnings": _dedupe(warnings),
    }


def check_worktree_parity(
    repo_root: Path | str,
    *,
    worktree_list_fn: Callable[[Path], tuple[int, str, str]] | None = None,
    worktree_status_fn: Callable[[Path], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Read-only git worktree parity and cleanliness inspection."""
    root = Path(repo_root)
    list_fn = worktree_list_fn or (
        lambda p: _default_run_cmd_capture(
            ["git", "--no-optional-locks", "-C", str(p), "worktree", "list", "--porcelain"]
        )
    )
    status_fn = worktree_status_fn or (
        lambda p: _default_run_cmd_capture(
            ["git", "--no-optional-locks", "-C", str(p), "status", "--porcelain"]
        )
    )

    rc, out, err = list_fn(root)
    if rc != 0:
        detail = (err or out or "").strip()[:160]
        issue = f"worktree_list_failed:rc={rc}" + (f":{detail}" if detail else "")
        return {
            "ok": False,
            "status": "error",
            "repo_root": str(root),
            "total": 0,
            "clean_count": 0,
            "dirty_count": 0,
            "untracked_count": 0,
            "missing_count": 0,
            "detached_count": 0,
            "worktrees": [],
            "issues": [issue],
            "warnings": [],
        }

    raw_worktrees = _default_parse_git_worktree_porcelain(out)
    if not raw_worktrees:
        return {
            "ok": False,
            "status": "error",
            "repo_root": str(root),
            "total": 0,
            "clean_count": 0,
            "dirty_count": 0,
            "untracked_count": 0,
            "mixed_count": 0,
            "missing_count": 0,
            "detached_count": 0,
            "worktrees": [],
            "issues": ["worktree_list_empty"],
            "warnings": [],
        }
    worktrees: list[dict[str, Any]] = []
    issues: list[str] = []
    warnings: list[str] = []

    for wt in raw_worktrees:
        wt_path = Path(wt["path"])
        branch = str(wt.get("branch") or "")
        head = str(wt.get("head") or "")
        detached = bool(wt.get("detached"))
        bare = bool(wt.get("bare"))
        prunable = bool(wt.get("prunable"))
        exists = wt_path.exists()

        has_tracked = False
        has_untracked = False
        changed_count = 0
        untracked_count = 0
        wt_status = "clean"

        if not exists:
            wt_status = "missing"
            issues.append(f"worktree_missing:{wt_path}")
        elif bare:
            wt_status = "bare"
        else:
            st_rc, st_out, st_err = status_fn(wt_path)
            if st_rc != 0:
                wt_status = "error"
                st_detail = (st_err or st_out or "").strip()[:120]
                issues.append(
                    f"worktree_status_failed:{wt_path}:rc={st_rc}"
                    + (f":{st_detail}" if st_detail else "")
                )
            else:
                lines = [ln for ln in str(st_out or "").splitlines() if ln.strip()]
                untracked_lines = [ln for ln in lines if ln.startswith("??")]
                tracked_lines = [ln for ln in lines if not ln.startswith("??")]
                changed_count = len(tracked_lines)
                untracked_count = len(untracked_lines)
                has_tracked = changed_count > 0
                has_untracked = untracked_count > 0
                if has_tracked:
                    wt_status = "dirty"
                    issues.append(f"worktree_dirty:{wt_path}")
                elif has_untracked:
                    wt_status = "untracked"
                    issues.append(f"worktree_untracked:{wt_path}")
                elif prunable:
                    wt_status = "prunable"
                    warnings.append(f"worktree_prunable:{wt_path}")
                elif detached:
                    wt_status = "detached"
                    warnings.append(f"worktree_detached:{wt_path}")
                else:
                    wt_status = "clean"

        worktrees.append(
            {
                "path": str(wt_path),
                "branch": branch,
                "head": head,
                "detached": detached,
                "bare": bare,
                "prunable": prunable,
                "exists": exists,
                "status": wt_status,
                "has_tracked_changes": has_tracked,
                "has_untracked": has_untracked,
                "dirty": has_tracked,
                "changed_count": changed_count,
                "untracked_count": untracked_count,
            }
        )

    clean_count = sum(1 for w in worktrees if w["status"] == "clean")
    dirty_count = sum(1 for w in worktrees if w["has_tracked_changes"])
    untracked_total = sum(1 for w in worktrees if w["has_untracked"])
    mixed_count = sum(
        1 for w in worktrees if w["has_tracked_changes"] and w["has_untracked"]
    )
    missing_count = sum(1 for w in worktrees if w["status"] == "missing")
    detached_count = sum(1 for w in worktrees if w["detached"])
    error_count = sum(1 for w in worktrees if w["status"] == "error")

    ok = (
        missing_count == 0
        and error_count == 0
        and dirty_count == 0
        and untracked_total == 0
    )
    if not ok:
        status = "unhealthy"
    elif warnings:
        status = "degraded"
    else:
        status = "healthy"

    return {
        "ok": ok,
        "status": status,
        "repo_root": str(root),
        "total": len(worktrees),
        "clean_count": clean_count,
        "dirty_count": dirty_count,
        "untracked_count": untracked_total,
        "mixed_count": mixed_count,
        "missing_count": missing_count,
        "detached_count": detached_count,
        "worktrees": worktrees,
        "issues": _dedupe(issues),
        "warnings": _dedupe(warnings),
    }


def verify_native_binary_parity(
    repo_root: Path | str,
    *,
    native_binary: Path | str | None = None,
    plugin_root: Path | str | None = None,
    expected_sha256: str | None = None,
    selftest_runner: Callable[[Path], tuple[int, str, str]] | None = None,
    canary_runner: Callable[[Path], dict[str, Any]] | None = None,
    run_selftest: bool = True,
    run_canary: bool = True,
) -> dict[str, Any]:
    """Verify native binary presence, SHA-256 digest, self-test, and hook canary."""
    root = Path(repo_root)
    bin_path = Path(native_binary) if native_binary is not None else _find_native_binary(root)
    explicit_sha = (
        str(expected_sha256).strip().lower()
        if expected_sha256 is not None and str(expected_sha256).strip()
        else None
    )

    if bin_path is None or not bin_path.is_file():
        return {
            "ok": False,
            "status": "missing",
            "present": False,
            "verified": False,
            "path": str(bin_path) if bin_path is not None else None,
            "sha256_actual": None,
            "sha256_expected": explicit_sha,
            "sums_file": "arg" if explicit_sha is not None else None,
            "sha256_match": None,
            "selftest": {"ran": False, "ok": None, "status": "skipped"},
            "hook_canary": {"ran": False, "ok": None, "status": "skipped"},
            "issues": ["native_binary_missing"],
            "warnings": [],
        }

    issues: list[str] = []
    warnings: list[str] = []
    sha_actual: str | None = None
    try:
        sha_actual = _sha256_file(bin_path).lower()
    except OSError as exc:
        issues.append(f"native_read_error:{type(exc).__name__}")

    if explicit_sha is not None:
        sha_expected: str | None = explicit_sha
        sums_file: str | None = "arg"
        sums_err: str | None = None
    else:
        sha_expected, sums_file, sums_err = _lookup_native_sums_entry(bin_path)

    sha256_match: bool | None
    if sums_err is not None:
        sha256_match = False
        issues.append(f"native_checksum_error:{sums_err}")
    elif sha_expected is None:
        sha256_match = None
        warnings.append("native_checksum_missing")
    elif sha_actual is not None:
        sha256_match = sha_actual == sha_expected
        if not sha256_match:
            issues.append("native_sha256_mismatch")
    else:
        sha256_match = None

    if sha256_match is False:
        selftest: dict[str, Any] = {
            "ran": False,
            "ok": False,
            "status": "skipped_sha256_mismatch",
        }
        hook_canary: dict[str, Any] = {
            "ran": False,
            "ok": False,
            "status": "skipped_sha256_mismatch",
        }
    else:
        if run_selftest:
            try:
                if selftest_runner is not None:
                    st_rc, st_out, st_err = selftest_runner(bin_path)
                else:
                    proc = subprocess.run(
                        [str(bin_path), "self-test"],
                        timeout=15,
                        capture_output=True,
                        text=True,
                        check=False,
                        **windows_silent_subprocess_kwargs(),
                    )
                    st_rc, st_out, st_err = (
                        proc.returncode,
                        proc.stdout or "",
                        proc.stderr or "",
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                selftest = {
                    "ran": True,
                    "ok": False,
                    "status": "error",
                    "error": type(exc).__name__,
                }
                issues.append(f"native_selftest_error:{type(exc).__name__}")
            else:
                st_ok = int(st_rc) == 0
                selftest = {
                    "ran": True,
                    "ok": st_ok,
                    "status": "passed" if st_ok else "failed",
                    "returncode": int(st_rc),
                }
                if not st_ok:
                    selftest["stderr_preview"] = (st_err or st_out or "").strip()[:200]
                    issues.append(f"native_selftest_failed:rc={int(st_rc)}")
        else:
            selftest = {
                "ran": False,
                "ok": False,
                "status": "skipped_by_caller",
            }
            warnings.append("native_selftest_skipped")

        resolved_plugin_root: Path | None
        if plugin_root is not None:
            resolved_plugin_root = Path(plugin_root)
        elif (root / "hooks").is_dir():
            resolved_plugin_root = root
        else:
            resolved_plugin_root = None

        if not run_canary:
            hook_canary = {
                "ran": False,
                "ok": False,
                "status": "skipped_by_caller",
            }
            warnings.append("hook_canary_skipped")
        elif resolved_plugin_root is None:
            hook_canary = {
                "ran": False,
                "ok": False,
                "status": "skipped_no_plugin_root",
            }
            warnings.append("hook_canary_plugin_root_missing")
        elif canary_runner is not None:
            canary_res = canary_runner(resolved_plugin_root)
            canary_ok = (
                bool(canary_res.get("ok"))
                if isinstance(canary_res, Mapping)
                else False
            )
            hook_canary = {
                "ran": True,
                "ok": canary_ok,
                "status": "passed" if canary_ok else "failed",
                "plugin_root": str(resolved_plugin_root),
                "result": canary_res,
            }
            if not canary_ok:
                issues.append("hook_canary_failed")
        else:
            violations = audit_hooks_pure_stdlib(resolved_plugin_root / "hooks")
            canary_res = run_hook_isolation_canary(
                resolved_plugin_root,
                isolated=True,
                verify_native="auto",
                native_bin=bin_path,
            )
            canary_ok = bool(canary_res.get("ok")) and not violations
            hook_canary = {
                "ran": True,
                "ok": canary_ok,
                "status": "passed" if canary_ok else "failed",
                "plugin_root": str(resolved_plugin_root),
                "isolated_temp_workspace": True,
                "violations": violations,
                "result": canary_res,
            }
            if violations:
                issues.append(f"hook_stdlib_violations:{len(violations)}")
            if not bool(canary_res.get("ok")):
                issues.append("hook_canary_failed")

    issues = _dedupe(issues)
    warnings = _dedupe(warnings)
    verified = bool(
        sha256_match is True
        and not issues
        and selftest.get("ok") is True
        and hook_canary.get("ok") is True
    )
    if issues:
        status = "failed"
    elif not verified:
        status = "unverified"
    else:
        status = "verified"

    return {
        "ok": verified,
        "status": status,
        "present": True,
        "verified": verified,
        "path": str(bin_path),
        "sha256_actual": sha_actual,
        "sha256_expected": sha_expected,
        "sums_file": sums_file,
        "sha256_match": sha256_match,
        "selftest": selftest,
        "hook_canary": hook_canary,
        "issues": issues,
        "warnings": warnings,
    }


def verify_workspace_parity(
    repo_root: Path | str,
    *,
    shifts_dir: Path | str | None = None,
    autopilot_pid_path: Path | str | None = None,
    autopilot_status_path: Path | str | None = None,
    heartbeat_state_path: Path | str | None = None,
    native_binary: Path | str | None = None,
    plugin_root: Path | str | None = None,
    expected_sha256: str | None = None,
    now_s: float | None = None,
    max_state_age_s: float = DEFAULT_STATE_MAX_AGE_S,
    nudge_threshold_s: float = NUDGE_THRESHOLD_S,
    parent_alert_threshold_s: float = PARENT_ALERT_THRESHOLD_S,
    strict: bool = False,
    pid_alive_fn: Callable[[int], bool] | None = None,
    bg_task_checker: Callable[..., tuple[bool, dict[str, Any]]] | None = None,
    worktree_list_fn: Callable[[Path], tuple[int, str, str]] | None = None,
    worktree_status_fn: Callable[[Path], tuple[int, str, str]] | None = None,
    selftest_runner: Callable[[Path], tuple[int, str, str]] | None = None,
    canary_runner: Callable[[Path], dict[str, Any]] | None = None,
    run_selftest: bool = True,
    run_canary: bool = True,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Run all 5 read-only Sovereign Autopilot parity checks and aggregate them."""
    root = Path(repo_root)
    ref_now = time.time() if now_s is None else float(now_s)
    pid_path = (
        Path(autopilot_pid_path)
        if autopilot_pid_path is not None
        else root / ".ops" / "autopilot_daemon.pid"
    )
    if shifts_dir is not None:
        eff_shifts_dir = Path(shifts_dir)
    else:
        try:
            from fractalpus.autopilot.heartbeat_supervisor import (
                resolve_default_shifts_dir,
            )

            eff_shifts_dir = Path(resolve_default_shifts_dir(root))
        except (ImportError, OSError, AttributeError, TypeError, ValueError):
            eff_shifts_dir = root / ".ops" / "shifts"

    pid_lock = check_pid_lock_liveness(pid_path, pid_alive_fn=pid_alive_fn)
    state_files = verify_state_files(
        root,
        autopilot_status_path=autopilot_status_path,
        heartbeat_state_path=heartbeat_state_path,
        now_s=ref_now,
        max_age_s=max_state_age_s,
    )
    child_alerts = evaluate_child_alerts(
        eff_shifts_dir,
        now_s=ref_now,
        nudge_threshold_s=nudge_threshold_s,
        parent_alert_threshold_s=parent_alert_threshold_s,
        bg_task_checker=bg_task_checker,
    )
    worktrees = check_worktree_parity(
        root,
        worktree_list_fn=worktree_list_fn,
        worktree_status_fn=worktree_status_fn,
    )
    native_res = verify_native_binary_parity(
        root,
        native_binary=native_binary,
        plugin_root=plugin_root,
        expected_sha256=expected_sha256,
        selftest_runner=selftest_runner,
        canary_runner=canary_runner,
        run_selftest=run_selftest,
        run_canary=run_canary,
    )

    issues = _dedupe(
        [
            *pid_lock.get("issues", []),
            *state_files.get("issues", []),
            *child_alerts.get("issues", []),
            *worktrees.get("issues", []),
            *native_res.get("issues", []),
        ]
    )
    warnings = _dedupe(
        [
            *state_files.get("warnings", []),
            *child_alerts.get("warnings", []),
            *worktrees.get("warnings", []),
            *native_res.get("warnings", []),
        ]
    )
    if native_res.get("status") == "unverified" and not any(
        w.startswith(("native_", "hook_canary_")) for w in warnings
    ):
        warnings = _dedupe([*warnings, "native_binary_unverified"])
    if child_alerts.get("nudges"):
        warnings = _dedupe([*warnings, f"child_nudges:{len(child_alerts['nudges'])}"])

    strict_flag = bool(strict)
    ok = (not issues) and (not strict_flag or not warnings)
    if issues:
        status = "unhealthy"
    elif warnings:
        status = "degraded"
    else:
        status = "healthy"

    root_hash = hashlib.sha256(str(root).encode("utf-8", errors="replace")).hexdigest()[:12]
    nonce = hashlib.sha256(
        f"{root}:{status}:{','.join(issues)}:{time.time_ns()}".encode(
            "utf-8", errors="replace"
        )
    ).hexdigest()[:12]
    decision_contract = build_decision_contract(
        activation_mechanism="fractalpus.supervisor.autopilot_rpc_verifier:verify_workspace_parity"
    )
    decision_effect = build_decision_effect(
        effective=True,
        before="unverified",
        after=f"{status}:issues={len(issues)},warnings={len(warnings)}",
        receipt_id=f"parity:{root_hash}:{int(ref_now)}:{nonce}",
        provenance=provenance,
        crash_count=0,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "read_only": True,
        "repo_root": str(root),
        "ok": ok,
        "status": status,
        "strict": strict_flag,
        "checks": {
            "pid_lock": pid_lock,
            "state_files": state_files,
            "child_alerts": child_alerts,
            "worktrees": worktrees,
            "native_binary": native_res,
        },
        "issues": issues,
        "warnings": warnings,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def verify_locks_only(
    repo_root: Path | str,
    *,
    autopilot_pid_path: Path | str | None = None,
    pid_alive_fn: Callable[[int], bool] | None = None,
    provenance: str = "live_execution",
) -> dict[str, Any]:
    """Strictly read-only PID lock check with decision contract/effect envelopes."""
    root = Path(repo_root)
    pid_path = (
        Path(autopilot_pid_path)
        if autopilot_pid_path is not None
        else root / ".ops" / "autopilot_daemon.pid"
    )
    lock = check_pid_lock_liveness(pid_path, pid_alive_fn=pid_alive_fn)
    issues = list(lock.get("issues", []))
    ok = bool(lock.get("ok"))
    status = str(lock.get("status") or ("alive" if ok else "unknown"))

    lock_hash = hashlib.sha256(str(pid_path).encode("utf-8", errors="replace")).hexdigest()[:12]
    nonce = hashlib.sha256(
        f"{pid_path}:{status}:{','.join(issues)}:{time.time_ns()}".encode(
            "utf-8", errors="replace"
        )
    ).hexdigest()[:12]
    decision_contract = build_decision_contract(
        activation_mechanism="fractalpus.supervisor.autopilot_rpc_verifier:verify_locks_only"
    )
    decision_effect = build_decision_effect(
        effective=True,
        before="unchecked",
        after=f"{status}:alive={lock.get('alive')}",
        receipt_id=f"lock:{lock_hash}:{nonce}",
        provenance=provenance,
        crash_count=0,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "read_only": True,
        "repo_root": str(root),
        "ok": ok,
        "status": status,
        "lock": lock,
        "issues": issues,
        "decision_contract": decision_contract,
        "decision_effect": decision_effect,
    }


def format_verification_summary(report: Mapping[str, Any]) -> str:
    """Render a concise human-readable summary of a verification report."""
    status = str(report.get("status") or "unknown")
    ok = bool(report.get("ok"))
    issues = list(report.get("issues") or [])
    warnings = list(report.get("warnings") or [])

    if "lock" in report and "checks" not in report:
        lock = report.get("lock")
        if isinstance(lock, Mapping):
            pid = lock.get("pid")
            alive = lock.get("alive")
            return (
                f"autopilot-verify locks: status={status} ok={ok} "
                f"pid={pid} alive={alive} issues={len(issues)}"
            )

    checks = report.get("checks")
    parts: list[str] = [
        f"autopilot-verify: status={status} ok={ok}",
    ]
    if isinstance(checks, Mapping):
        for name in (
            "pid_lock",
            "state_files",
            "child_alerts",
            "worktrees",
            "native_binary",
        ):
            chk = checks.get(name)
            if isinstance(chk, Mapping):
                parts.append(f"{name}={chk.get('status', 'unknown')}")
    parts.append(f"issues={len(issues)}")
    parts.append(f"warnings={len(warnings)}")
    return " ".join(parts)


def _receipt_sha256(payload: Any) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    ).encode("utf-8", errors="replace")
    return hashlib.sha256(canonical).hexdigest()


def probe_autopilot_rpc_health(
    repo_root: Path | str,
    *,
    probe_cmd: list[str] | tuple[str, ...] | None = None,
    probe_fn: Callable[[Path], Any] | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Strictly read-only RPC/CLI liveness probe for the autopilot daemon."""
    root = Path(repo_root)
    checked_utc = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    t0 = time.perf_counter()

    ok = False
    status = "unhealthy"
    exit_code = 1
    issues: list[str] = []
    warnings: list[str] = []

    if (
        isinstance(timeout_s, bool)
        or not isinstance(timeout_s, (int, float))
        or not math.isfinite(float(timeout_s))
        or float(timeout_s) <= 0.0
    ):
        issues = ["rpc_probe_invalid_timeout"]
    elif probe_fn is not None:
        try:
            raw = probe_fn(root)
            if isinstance(raw, Mapping):
                issues = _dedupe([str(x) for x in (raw.get("issues") or []) if str(x)])
                warnings = _dedupe([str(x) for x in (raw.get("warnings") or []) if str(x)])
                invalid_payload = False
                if "exit_code" in raw and raw.get("exit_code") is not None:
                    raw_ec = raw.get("exit_code")
                    if isinstance(raw_ec, int) and not isinstance(raw_ec, bool):
                        exit_code = raw_ec
                    else:
                        issues = _dedupe([*issues, "rpc_probe_invalid_exit_code"])
                        exit_code = 1
                        invalid_payload = True
                else:
                    exit_code = 0 if raw.get("ok", not issues) else 1
                raw_status_val = raw.get("status")
                raw_status = (
                    raw_status_val.strip().lower()
                    if isinstance(raw_status_val, str)
                    else ""
                )
                if isinstance(raw_status_val, str) and raw_status:
                    if raw_status in ("healthy", "degraded", "unhealthy"):
                        status = raw_status
                    else:
                        issues = _dedupe([*issues, "rpc_probe_invalid_status"])
                        status = "unhealthy"
                        if exit_code == 0:
                            exit_code = 1
                        invalid_payload = True
                elif issues or exit_code != 0:
                    status = "unhealthy"
                elif warnings:
                    status = "degraded"
                else:
                    status = "healthy"
                if invalid_payload:
                    ok = False
                    status = "unhealthy"
                else:
                    ok = bool(raw.get("ok", status != "unhealthy" and exit_code == 0))
            elif isinstance(raw, tuple) and len(raw) >= 1:
                if isinstance(raw[0], int) and not isinstance(raw[0], bool):
                    exit_code = raw[0]
                    if exit_code == 0:
                        ok = True
                        status = "healthy"
                    else:
                        ok = False
                        status = "unhealthy"
                        issues.append(f"rpc_probe_exit_{exit_code}")
                else:
                    ok = False
                    status = "unhealthy"
                    exit_code = 1
                    issues = ["rpc_probe_invalid_exit_code"]
            elif isinstance(raw, bool):
                ok = raw
                exit_code = 0 if raw else 1
                status = "healthy" if raw else "unhealthy"
                if not raw:
                    issues.append("rpc_probe_failed")
            else:
                ok = False
                status = "unhealthy"
                exit_code = 1
                issues = ["rpc_probe_invalid_payload"]
        except (TimeoutError, subprocess.TimeoutExpired):
            ok = False
            status = "unhealthy"
            exit_code = 124
            issues.append("rpc_probe_timeout")
        except Exception as exc:  # noqa: BLE001
            ok = False
            status = "unhealthy"
            exit_code = 1
            issues.append(f"rpc_probe_error:{type(exc).__name__}")
    elif probe_cmd is not None:
        try:
            proc = subprocess.run(
                list(probe_cmd),
                cwd=str(root),
                capture_output=True,
                text=True,
                timeout=float(timeout_s),
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            exit_code = int(proc.returncode)
            if exit_code == 0:
                ok = True
                status = "healthy"
            else:
                ok = False
                status = "unhealthy"
                issues.append(f"rpc_probe_exit_{exit_code}")
        except subprocess.TimeoutExpired:
            ok = False
            status = "unhealthy"
            exit_code = 124
            issues.append("rpc_probe_timeout")
        except OSError as exc:
            ok = False
            status = "unhealthy"
            exit_code = 1
            issues.append(f"rpc_probe_os_error:{type(exc).__name__}")
    else:
        lock = check_pid_lock_liveness(root / ".ops" / "autopilot_daemon.pid")
        state_res = verify_state_files(root)
        issues = _dedupe([*lock.get("issues", []), *state_res.get("issues", [])])
        warnings = _dedupe(list(state_res.get("warnings", [])))
        ok = not issues
        if issues:
            status = "unhealthy"
            exit_code = 1
        elif warnings:
            status = "degraded"
            exit_code = 0
        else:
            status = "healthy"
            exit_code = 0

    latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    receipt_sha256 = _receipt_sha256(
        {
            "repo_root": str(root),
            "ok": ok,
            "status": status,
            "exit_code": exit_code,
            "issues": issues,
            "warnings": warnings,
        }
    )
    return {
        "ok": ok,
        "status": status,
        "exit_code": exit_code,
        "latency_ms": latency_ms,
        "receipt_sha256": receipt_sha256,
        "issues": issues,
        "warnings": warnings,
        "checked_utc": checked_utc,
        "read_only": True,
    }


def detect_degraded_daemon(
    repo_root: Path | str,
    *,
    pid_alive_fn: Callable[[int], bool] | None = None,
    now_s: float | None = None,
    max_state_age_s: float = DEFAULT_STATE_MAX_AGE_S,
    probe_fn: Callable[[Path], Any] | None = None,
) -> dict[str, Any]:
    """Strictly read-only detector for degraded or unhealthy autopilot daemon state."""
    root = Path(repo_root)
    lock = check_pid_lock_liveness(
        root / ".ops" / "autopilot_daemon.pid",
        pid_alive_fn=pid_alive_fn,
    )
    state_res = verify_state_files(
        root,
        now_s=now_s,
        max_age_s=max_state_age_s,
    )
    rpc_probe = (
        probe_autopilot_rpc_health(root, probe_fn=probe_fn)
        if probe_fn is not None
        else None
    )

    hard_issues: list[str] = []
    soft_warnings: list[str] = []
    if not lock.get("ok"):
        hard_issues.extend(lock.get("issues") or ["pid_lock_unhealthy"])
    hard_issues.extend(state_res.get("issues") or [])
    soft_warnings.extend(state_res.get("warnings") or [])

    if rpc_probe is not None:
        if rpc_probe["status"] == "unhealthy":
            hard_issues.extend(rpc_probe.get("issues") or ["rpc_probe_unhealthy"])
        elif rpc_probe["status"] == "degraded":
            soft_warnings.extend(rpc_probe.get("warnings") or ["rpc_probe_degraded"])

    hard_issues = _dedupe(hard_issues)
    soft_warnings = _dedupe(soft_warnings)
    reasons = _dedupe([*hard_issues, *soft_warnings])

    if hard_issues:
        severity = "unhealthy"
        degraded = True
        exit_code = 1
    elif soft_warnings:
        severity = "degraded"
        degraded = True
        exit_code = 1
    else:
        severity = "healthy"
        degraded = False
        exit_code = 0

    receipt_sha256 = _receipt_sha256(
        {
            "repo_root": str(root),
            "degraded": degraded,
            "severity": severity,
            "reasons": reasons,
            "exit_code": exit_code,
        }
    )
    return {
        "degraded": degraded,
        "severity": severity,
        "reasons": reasons,
        "exit_code": exit_code,
        "receipt_sha256": receipt_sha256,
        "read_only": True,
    }


def diff_health_transition(
    previous_status: str | None,
    current_report: Mapping[str, Any],
    *,
    now_utc: str = "",
) -> dict[str, Any]:
    """Reactively diff autopilot health status transitions with deterministic receipt."""
    from_status = str(previous_status or "unknown").strip().lower() or "unknown"
    raw_to = current_report.get("severity") or current_report.get("status") or "unknown"
    to_status = str(raw_to).strip().lower() or "unknown"
    changed = from_status != to_status
    transition = f"{from_status}->{to_status}"
    raw_ec = current_report.get("exit_code")
    if raw_ec is not None:
        if isinstance(raw_ec, int) and not isinstance(raw_ec, bool):
            exit_code = raw_ec
        else:
            exit_code = 1
    else:
        exit_code = 0 if to_status == "healthy" else 1
    detected_utc = now_utc or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    receipt_sha256 = _receipt_sha256(
        {
            "changed": changed,
            "from_status": from_status,
            "to_status": to_status,
            "transition": transition,
            "exit_code": exit_code,
            "detected_utc": detected_utc,
        }
    )
    return {
        "changed": changed,
        "from_status": from_status,
        "to_status": to_status,
        "transition": transition,
        "exit_code": exit_code,
        "receipt_sha256": receipt_sha256,
        "detected_utc": detected_utc,
        "read_only": True,
    }


__all__ = [
    "CONSUMER_ID",
    "DEFAULT_STATE_MAX_AGE_S",
    "NATIVE_SUMS_FILENAMES",
    "NUDGE_THRESHOLD_S",
    "PARENT_ALERT_THRESHOLD_S",
    "PRODUCER_ID",
    "SCHEMA_VERSION",
    "build_decision_contract",
    "build_decision_effect",
    "check_pid_lock_liveness",
    "check_worktree_parity",
    "detect_degraded_daemon",
    "diff_health_transition",
    "evaluate_child_alerts",
    "format_verification_summary",
    "probe_autopilot_rpc_health",
    "verify_locks_only",
    "verify_native_binary_parity",
    "verify_state_files",
    "verify_workspace_parity",
]
