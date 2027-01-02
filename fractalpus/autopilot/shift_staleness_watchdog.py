"""Autopilot Shift Staleness Watchdog.

Monitors active L0/L1 shift metadata JSON records against the ``shift_budgets``
SSOT thresholds and emits debounced ``[SHIFT_ROTATION_TRIGGER]`` JSONL alerts
to each stale shift's inbox so coordinators rotate before context degradation.

Honors:
- Pure Python 3.10+ stdlib + wheel-safe ``fractalpus.*`` imports only.
- Zero invented concurrency caps.
- Atomic UTF-8 (no BOM) state writes via temp file + ``os.replace``.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SHIFT_ROTATION_TRIGGER_TOKEN = "[SHIFT_ROTATION_TRIGGER]"
DEFAULT_DEBOUNCE_SECONDS = 3600.0
DEFAULT_STATE_REL = Path(".ops") / "autopilot_shift_staleness_state.json"

_ACTIVE_LEVELS: frozenset[str] = frozenset({"l0", "l1"})
_INACTIVE_STATUSES: frozenset[str] = frozenset(
    {"retired", "archived", "completed", "closed", "done", "superseded"}
)
_SEVERITY_RANK: dict[str, int] = {"green": 0, "yellow": 1, "red": 2}
_FALLBACK_SHIFT_BUDGETS: dict[str, Any] = {
    "yellow_steps": 450,
    "red_steps": 700,
    "yellow_turns": 180,
    "red_turns": 280,
    "yellow_context_pct": 0.55,
    "red_context_pct": 0.70,
    "context_first_when_tokens_present": False,
    "yellow_age_hours": 1.5,
    "red_age_hours": 2.5,
    "yellow_transcript_mb": 1.2,
    "red_transcript_mb": 2.0,
    "pcp_rotation_compactions": 1,
    "red_compactions": 1,
}


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(dict(payload), indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(serialized)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return target


def _append_jsonl_line(path: Path, payload: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(payload), sort_keys=True, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
    return target


def _coerce_nonneg_int(value: Any, default: int) -> int:
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return default
        parsed = int(value)
        return parsed if parsed >= 0 else default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            parsed = int(stripped)
        except ValueError:
            return default
        return parsed if parsed >= 0 else default
    return default


def _coerce_nonneg_float(value: Any, default: float) -> float:
    if value is None or isinstance(value, bool):
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(parsed) or parsed < 0.0:
        return default
    return parsed


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _ssot_fallback_shift_budgets() -> dict[str, Any]:
    return dict(_FALLBACK_SHIFT_BUDGETS)


def load_shift_budget_thresholds(
    repo_root: Path | str | None = None,
    *,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Load ``shift_budgets`` SSOT thresholds from config or repo config files."""
    fallback = _ssot_fallback_shift_budgets()
    merged: dict[str, Any] = dict(fallback)

    if config is not None:
        sb = config.get("shift_budgets")
        if isinstance(sb, Mapping):
            merged.update(sb)
    elif repo_root is not None:
        root = Path(repo_root)
        base_cfg = _read_json_dict(root / "fractalpus.config.json")
        if base_cfg is not None:
            base_sb = base_cfg.get("shift_budgets")
            if isinstance(base_sb, Mapping):
                merged.update(base_sb)
        override_cfg = _read_json_dict(root / ".ops" / "fractalpus.json")
        if override_cfg is not None:
            override_sb = override_cfg.get("shift_budgets")
            if isinstance(override_sb, Mapping):
                merged.update(override_sb)

    return {
        "yellow_age_hours": _coerce_nonneg_float(
            merged.get("yellow_age_hours"),
            _coerce_nonneg_float(
                fallback.get("yellow_age_hours"),
                _FALLBACK_SHIFT_BUDGETS["yellow_age_hours"],
            ),
        ),
        "red_age_hours": _coerce_nonneg_float(
            merged.get("red_age_hours"),
            _coerce_nonneg_float(
                fallback.get("red_age_hours"),
                _FALLBACK_SHIFT_BUDGETS["red_age_hours"],
            ),
        ),
        "pcp_rotation_compactions": _coerce_nonneg_int(
            merged.get("pcp_rotation_compactions"),
            _coerce_nonneg_int(
                fallback.get("pcp_rotation_compactions"),
                _FALLBACK_SHIFT_BUDGETS["pcp_rotation_compactions"],
            ),
        ),
        "red_compactions": _coerce_nonneg_int(
            merged.get("red_compactions"),
            _coerce_nonneg_int(
                fallback.get("red_compactions"),
                _FALLBACK_SHIFT_BUDGETS["red_compactions"],
            ),
        ),
    }


def discover_active_l0_l1_shifts(
    repo_root: Path | str,
    *,
    shifts_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Discover active L0/L1 shift records directly inside ``shifts_dir``."""
    base_dir = (
        Path(shifts_dir)
        if shifts_dir is not None
        else Path(repo_root) / ".ops" / "shifts"
    )
    if not base_dir.is_dir():
        return []

    discovered: list[dict[str, Any]] = []
    for entry in sorted(base_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_file() or entry.suffix.lower() != ".json":
            continue
        record = _read_json_dict(entry)
        if record is None:
            continue

        raw_level = record.get("level")
        level = str(raw_level).strip().lower() if raw_level is not None else ""
        if level not in _ACTIVE_LEVELS:
            continue

        if record.get("archived") is True or record.get("retired") is True:
            continue
        raw_status = record.get("status")
        status = str(raw_status).strip().lower() if raw_status is not None else ""
        if status in _INACTIVE_STATUSES:
            continue

        raw_cid = record.get("cid") or record.get("conversation_id") or record.get("id")
        cid = str(raw_cid).strip() if raw_cid is not None else ""
        if not cid:
            continue

        timestamp: str | None = None
        for ts_key in ("created_at", "started_at", "updated_at"):
            parsed_ts = _parse_iso_utc(record.get(ts_key))
            if parsed_ts is not None:
                timestamp = parsed_ts.isoformat()
                break

        raw_inbox = record.get("inbox_path")
        if isinstance(raw_inbox, str) and raw_inbox.strip():
            inbox_path = raw_inbox.strip()
        else:
            inbox_path = str(base_dir / "inbox" / f"{cid}.jsonl")

        discovered.append(
            {
                "cid": cid,
                "level": level,
                "role": record.get("role"),
                "slot": record.get("slot"),
                "compactions": _coerce_nonneg_int(record.get("compactions"), 0),
                "timestamp": timestamp,
                "inbox_path": inbox_path,
            }
        )

    return discovered


def _load_debounce_state(path: Path) -> dict[str, dict[str, Any]]:
    raw = _read_json_dict(path)
    if raw is None:
        return {}
    alerts_map = raw.get("alerts")
    if not isinstance(alerts_map, Mapping):
        return {}
    cleaned: dict[str, dict[str, Any]] = {}
    for cid, entry in alerts_map.items():
        if isinstance(cid, str) and isinstance(entry, Mapping):
            cleaned[cid] = dict(entry)
    return cleaned


def _normalize_injected_shift(
    record: Mapping[str, Any],
    *,
    default_inbox_dir: Path | None = None,
) -> dict[str, Any] | None:
    raw_level = record.get("level")
    level = str(raw_level).strip().lower() if raw_level is not None else ""
    if level not in _ACTIVE_LEVELS:
        return None
    if record.get("archived") is True or record.get("retired") is True:
        return None
    raw_status = record.get("status")
    status = str(raw_status).strip().lower() if raw_status is not None else ""
    if status in _INACTIVE_STATUSES:
        return None
    raw_cid = record.get("cid") or record.get("conversation_id") or record.get("id")
    cid = str(raw_cid).strip() if raw_cid is not None else ""
    if not cid:
        return None

    timestamp: str | None = None
    for ts_key in ("created_at", "started_at", "started_utc", "updated_at"):
        parsed_ts = _parse_iso_utc(record.get(ts_key))
        if parsed_ts is not None:
            timestamp = parsed_ts.isoformat()
            break

    age_hours_override: float | None = None
    if record.get("age_hours") is not None and not isinstance(record.get("age_hours"), bool):
        try:
            cand = float(record["age_hours"])
            if math.isfinite(cand) and cand >= 0.0:
                age_hours_override = cand
        except (TypeError, ValueError):
            age_hours_override = None

    raw_inbox = record.get("inbox_path")
    if isinstance(raw_inbox, str) and raw_inbox.strip():
        inbox_path = raw_inbox.strip()
    elif default_inbox_dir is not None:
        inbox_path = str(default_inbox_dir / "inbox" / f"{cid}.jsonl")
    else:
        inbox_path = ""

    return {
        "cid": cid,
        "level": level,
        "role": record.get("role"),
        "slot": record.get("slot"),
        "compactions": _coerce_nonneg_int(record.get("compactions"), 0),
        "timestamp": timestamp,
        "age_hours": age_hours_override,
        "inbox_path": inbox_path,
    }


def _evaluate_shift(
    shift: Mapping[str, Any],
    thresholds: Mapping[str, Any],
    *,
    now: datetime,
) -> tuple[str, list[str], float | None]:
    yellow_age = _coerce_nonneg_float(
        thresholds.get("yellow_age_hours"),
        _FALLBACK_SHIFT_BUDGETS["yellow_age_hours"],
    )
    red_age = _coerce_nonneg_float(
        thresholds.get("red_age_hours"),
        _FALLBACK_SHIFT_BUDGETS["red_age_hours"],
    )
    yellow_compactions = _coerce_nonneg_int(
        thresholds.get("pcp_rotation_compactions"),
        _FALLBACK_SHIFT_BUDGETS["pcp_rotation_compactions"],
    )
    red_compactions = _coerce_nonneg_int(
        thresholds.get("red_compactions"),
        _FALLBACK_SHIFT_BUDGETS["red_compactions"],
    )
    compactions = _coerce_nonneg_int(shift.get("compactions"), 0)

    age_hours: float | None = None
    parsed_ts = _parse_iso_utc(shift.get("timestamp"))
    if parsed_ts is not None:
        age_hours = max(0.0, (now - parsed_ts).total_seconds() / 3600.0)
    elif shift.get("age_hours") is not None and not isinstance(shift.get("age_hours"), bool):
        try:
            cand = float(shift["age_hours"])
            if math.isfinite(cand) and cand >= 0.0:
                age_hours = cand
        except (TypeError, ValueError):
            age_hours = None

    red_reasons: list[str] = []
    yellow_reasons: list[str] = []
    if compactions >= red_compactions:
        red_reasons.append(f"compactions={compactions}>={red_compactions}")
    elif compactions >= yellow_compactions:
        yellow_reasons.append(f"compactions={compactions}>={yellow_compactions}")

    if age_hours is not None:
        if age_hours >= red_age:
            red_reasons.append(f"age_hours={age_hours:.2f}>={red_age}")
        elif age_hours >= yellow_age:
            yellow_reasons.append(f"age_hours={age_hours:.2f}>={yellow_age}")

    if red_reasons:
        return "red", red_reasons, age_hours
    if yellow_reasons:
        return "yellow", yellow_reasons, age_hours
    return "green", [], age_hours


def run_shift_staleness_watchdog(
    repo_root: Path | str,
    *,
    shifts_dir: Path | str | None = None,
    directory_path: Path | str | None = None,
    shifts: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    budgets: Mapping[str, Any] | None = None,
    inbox_enqueuer: Any = None,
    inbox_dir: Path | str | None = None,
    state_path: Path | str | None = None,
    config: Mapping[str, Any] | None = None,
    now_utc: datetime | None = None,
    debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Evaluate active L0/L1 shifts and emit debounced rotation alerts."""
    t0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve()
    resolved_shifts_dir = (
        Path(shifts_dir)
        if shifts_dir is not None
        else Path(directory_path)
        if directory_path is not None
        else resolved_root / ".ops" / "shifts"
    )
    resolved_inbox_dir = Path(inbox_dir) if inbox_dir is not None else resolved_shifts_dir
    resolved_state_path = (
        Path(state_path)
        if state_path is not None
        else resolved_root / DEFAULT_STATE_REL
    )
    now = _utc_now(now_utc)
    now_epoch = now.timestamp()
    effective_config = (
        {"shift_budgets": dict(budgets)}
        if budgets is not None and config is None
        else config
    )
    thresholds = load_shift_budget_thresholds(resolved_root, config=effective_config)

    scanned_count = 0
    if shifts is not None:
        scanned_count = len(shifts)
        eligible_shifts: list[dict[str, Any]] = []
        for raw in shifts:
            if not isinstance(raw, Mapping):
                continue
            normalized = _normalize_injected_shift(raw, default_inbox_dir=resolved_inbox_dir)
            if normalized is not None:
                eligible_shifts.append(normalized)
    else:
        eligible_shifts = discover_active_l0_l1_shifts(
            resolved_root,
            shifts_dir=resolved_shifts_dir,
        )
        scanned_count = len(eligible_shifts)

    debounce_state = _load_debounce_state(resolved_state_path)

    stale_count = 0
    debounced_count = 0
    escalated_count = 0
    state_dirty = False
    alerts: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for shift in eligible_shifts:
        cid = str(shift["cid"])
        level = str(shift["level"])
        compactions = _coerce_nonneg_int(shift.get("compactions"), 0)

        severity, reasons, age_hours = _evaluate_shift(shift, thresholds, now=now)
        if severity == "green":
            continue

        stale_count += 1
        escalated = False

        prev = debounce_state.get(cid)
        if prev is not None:
            prev_severity = str(prev.get("severity") or "").strip().lower()
            prev_epoch_raw = prev.get("last_alert_epoch")
            try:
                prev_epoch = (
                    float(prev_epoch_raw)
                    if prev_epoch_raw is not None and not isinstance(prev_epoch_raw, bool)
                    else None
                )
            except (TypeError, ValueError):
                prev_epoch = None
            curr_rank = _SEVERITY_RANK.get(severity, 0)
            prev_rank = _SEVERITY_RANK.get(prev_severity, 0)
            if curr_rank > prev_rank > 0:
                escalated = True
            elif (
                prev_epoch is not None
                and math.isfinite(prev_epoch)
                and curr_rank <= prev_rank
                and (now_epoch - prev_epoch) < debounce_seconds
            ):
                debounced_count += 1
                skipped.append(
                    {
                        "cid": cid,
                        "level": level,
                        "severity": severity,
                        "reason": "debounced",
                    }
                )
                continue

        reasons_text = ", ".join(reasons)
        alert_payload: dict[str, Any] = {
            "message": (
                f"{SHIFT_ROTATION_TRIGGER_TOKEN} cid={cid} level={level} "
                f"severity={severity} reasons=[{reasons_text}]"
            ),
            "token": SHIFT_ROTATION_TRIGGER_TOKEN,
            "cid": cid,
            "level": level,
            "severity": severity,
            "escalated": escalated,
            "reasons": reasons,
            "compactions": compactions,
            "age_hours": round(age_hours, 4) if age_hours is not None else None,
            "thresholds": dict(thresholds),
            "created_utc": now.isoformat(),
        }

        if not dry_run:
            if callable(inbox_enqueuer):
                inbox_enqueuer(cid, alert_payload)
            else:
                target_inbox = str(shift.get("inbox_path") or "").strip() or str(
                    resolved_inbox_dir / "inbox" / f"{cid}.jsonl"
                )
                _append_jsonl_line(Path(target_inbox), alert_payload)
            debounce_state[cid] = {
                "severity": severity,
                "last_alert_epoch": now_epoch,
                "last_alert_utc": now.isoformat(),
            }
            state_dirty = True

        if escalated:
            escalated_count += 1
        alerts.append(alert_payload)

    if not dry_run and state_dirty:
        _atomic_write_json(
            resolved_state_path,
            {
                "updated_utc": now.isoformat(),
                "alerts": debounce_state,
            },
        )

    return {
        "ok": True,
        "scanned_count": scanned_count,
        "eligible_l0_l1_count": len(eligible_shifts),
        "checked_count": len(eligible_shifts),
        "stale_count": stale_count,
        "alerted_count": len(alerts),
        "escalated_count": escalated_count,
        "debounced_count": debounced_count,
        "suppressed_debounce_count": debounced_count,
        "thresholds": thresholds,
        "alerts": alerts,
        "skipped": skipped,
        "state_path": str(resolved_state_path),
        "dry_run": bool(dry_run),
        "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
    }


__all__ = [
    "DEFAULT_DEBOUNCE_SECONDS",
    "DEFAULT_STATE_REL",
    "SHIFT_ROTATION_TRIGGER_TOKEN",
    "discover_active_l0_l1_shifts",
    "load_shift_budget_thresholds",
    "run_shift_staleness_watchdog",
]
