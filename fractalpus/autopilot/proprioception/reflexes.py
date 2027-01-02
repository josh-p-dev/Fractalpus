# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Proprioception reflexes: drift alarms, auto-nudges, escaped-detection KPI, and bus tidy auto-heal."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import (
    resolve_windowless_fractalpus_cli_cmd,
    windows_silent_subprocess_kwargs,
)

DEFAULT_COOLDOWN_SECONDS: float = 900.0
DEFAULT_STATE_REL_PATH: Path = Path(".ops") / "proprioception_state.json"
DEFAULT_RSI_EVENTS_REL_PATH: Path = Path(".ops") / "rsi" / "events.jsonl"

_CLOSED_SHIFT_STATUSES: frozenset[str] = frozenset({"closed", "archived", "retired"})
_DRIFT_HEALTH_STATES: frozenset[str] = frozenset({"drift_warning", "critical_org_failure"})
_CONCRETE_RECEIPT_SEVERITIES: frozenset[str] = frozenset({"critical", "high"})
_CONCRETE_RECEIPT_PROBES: frozenset[str] = frozenset(
    {
        "main_ci_red_release_stall",
        "proprioception_ci_latency_gate",
        "ci_gate",
        "main_ci",
        "release_stall",
        "blocker",
    }
)


@dataclass(frozen=True)
class ReflexOutcome:
    """Result summary emitted by :func:`apply_reflexes`."""

    actions_taken: list[dict[str, Any]]
    skipped_by_cooldown: list[dict[str, Any]]
    rsi_events_written: int
    nudges_sent: list[dict[str, Any]]
    alarms_sent: list[dict[str, Any]]
    tidy_triggered: bool
    dry_run: bool
    founder_interventions_per_shift: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "actions_taken": [dict(a) for a in self.actions_taken],
            "skipped_by_cooldown": [dict(s) for s in self.skipped_by_cooldown],
            "rsi_events_written": int(self.rsi_events_written),
            "nudges_sent": [dict(n) for n in self.nudges_sent],
            "alarms_sent": [dict(a) for a in self.alarms_sent],
            "tidy_triggered": bool(self.tidy_triggered),
            "dry_run": bool(self.dry_run),
            "founder_interventions_per_shift": self.founder_interventions_per_shift,
        }


def _ts_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _parse_iso_ts(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _safe_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def normalize_mapping(obj: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Normalize a Mapping or object exposing ``.to_dict()`` into a plain dict."""
    if obj is None:
        return {}
    if isinstance(obj, Mapping):
        return dict(obj)
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    raise TypeError(f"Expected Mapping or object with .to_dict(), got {type(obj).__name__}")


def resolve_active_l0_cid(ops_dir: Path | str | None = None) -> str | None:
    """Dynamically locate the active L0 conversation ID from ``<ops_dir>/shifts/*.json``."""
    base = Path(ops_dir) if ops_dir is not None else Path(".ops")
    shifts_dir = base / "shifts"
    if not shifts_dir.is_dir():
        return None

    best_score: float = float("-inf")
    best_cid: str | None = None

    for path in sorted(shifts_dir.glob("*.json")):
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue

        level = str(data.get("level") or "").strip().upper()
        role = str(data.get("role") or "").strip().lower()
        if level != "L0" and role != "l0":
            continue

        status = str(data.get("status") or "").strip().lower()
        if status in _CLOSED_SHIFT_STATUSES:
            continue

        cid = str(
            data.get("conversation_id")
            or data.get("cid")
            or data.get("l0_conversation_id")
            or data.get("l0_cid")
            or ""
        ).strip()
        if not cid:
            continue

        ts = _parse_iso_ts(data.get("updated_utc"))
        if ts is None:
            ts = _parse_iso_ts(data.get("started_utc"))
        if ts is None:
            try:
                ts = path.stat().st_mtime
            except OSError:
                ts = 0.0

        if ts >= best_score:
            best_score = ts
            best_cid = cid

    return best_cid


def load_reflex_state(state_path: Path | str) -> dict[str, Any]:
    """Load persisted reflex state, returning a safe default on missing or corrupt files."""
    default: dict[str, Any] = {"cooldowns": {}, "shift_interventions": {}}
    path = Path(state_path)
    if not path.is_file():
        return default
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return default
    if not isinstance(raw, dict):
        return default
    cooldowns = raw.get("cooldowns")
    shift_interventions = raw.get("shift_interventions")
    state = dict(raw)
    state["cooldowns"] = dict(cooldowns) if isinstance(cooldowns, dict) else {}
    state["shift_interventions"] = (
        dict(shift_interventions) if isinstance(shift_interventions, dict) else {}
    )
    return state


def save_reflex_state(state_path: Path | str, state: Mapping[str, Any]) -> None:
    """Persist reflex state atomically using a temp file and ``os.replace``."""
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(dict(state), indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _cooldown_key(failure_family: str, target_cid: str) -> str:
    return f"{failure_family}::{target_cid}"


def should_fire(
    state: Mapping[str, Any],
    failure_family: str,
    target_cid: str,
    *,
    now_ts: float,
    cooldown_s: float,
) -> bool:
    """Return True if ``(failure_family, target_cid)`` is outside its cooldown window."""
    cooldowns = state.get("cooldowns")
    if not isinstance(cooldowns, Mapping):
        return True
    entry = cooldowns.get(_cooldown_key(failure_family, target_cid))
    if entry is None:
        return True
    if isinstance(entry, (int, float)):
        last_ts = float(entry)
    elif isinstance(entry, Mapping):
        raw_ts = entry.get("last_fired_ts")
        if raw_ts is None:
            return True
        try:
            last_ts = float(raw_ts)
        except (TypeError, ValueError):
            return True
    else:
        return True
    return (float(now_ts) - last_ts) >= float(cooldown_s)


def mark_fired(
    state: dict[str, Any],
    failure_family: str,
    target_cid: str,
    *,
    now_ts: float,
    meta: Mapping[str, Any] | None = None,
) -> None:
    """Record a reflex firing timestamp and optional metadata under its cooldown key."""
    cooldowns = state.setdefault("cooldowns", {})
    record: dict[str, Any] = {
        "last_fired_ts": float(now_ts),
        "last_fired_utc": _ts_to_iso(float(now_ts)),
        "failure_family": str(failure_family),
        "target_cid": str(target_cid),
    }
    if meta is not None:
        record["meta"] = dict(meta)
    cooldowns[_cooldown_key(failure_family, target_cid)] = record


def _append_jsonl(path: Path, event: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(event), ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)


def _default_transport(
    cid: str,
    message: str,
    *,
    ops_dir: Path | None = None,
) -> dict[str, Any]:
    """Deliver a reflex message via durable file inbox, falling back to CLI bus send."""
    inbox_dir = (ops_dir / "bus_inbox") if ops_dir is not None else None
    try:
        from fractalpus.bus_cells.durable_inbox_cell import write_durable_inbox_sentinel

        sentinel_path = write_durable_inbox_sentinel(
            cid,
            message,
            error="proprioception_reflex",
            http_status=None,
            inbox_dir=inbox_dir,
        )
        return {
            "ok": True,
            "transport": "durable_inbox",
            "conversation_id": cid,
            "path": str(sentinel_path),
        }
    except (OSError, ImportError, RuntimeError, ValueError, TypeError) as inbox_exc:
        try:
            proc = subprocess.run(
                resolve_windowless_fractalpus_cli_cmd(
                    ["fractalpus", "bus", "send", cid, "--msg", message]
                ),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            return {
                "ok": proc.returncode == 0,
                "transport": "cli_bus_send",
                "conversation_id": cid,
                "returncode": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
                "inbox_error": str(inbox_exc),
            }
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as cli_exc:
            return {
                "ok": False,
                "transport": "unavailable",
                "conversation_id": cid,
                "inbox_error": str(inbox_exc),
                "cli_error": str(cli_exc),
            }


def _default_tidy_runner() -> dict[str, Any]:
    """Run ``fractalpus bus tidy`` and return a receipt dict."""
    cmd = ["fractalpus", "bus", "tidy"]
    try:
        proc = subprocess.run(
            resolve_windowless_fractalpus_cli_cmd(cmd),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        return {
            "ok": proc.returncode == 0,
            "command": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
        return {
            "ok": False,
            "command": cmd,
            "returncode": None,
            "error": str(exc),
        }


def _extract_drifting_cids(snap: Mapping[str, Any]) -> list[str]:
    seen: set[str] = set()
    cids: list[str] = []

    def _add(raw: Any) -> None:
        cid = str(raw or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            cids.append(cid)

    role_inversions = snap.get("role_inversions")
    if isinstance(role_inversions, (list, tuple)):
        for item in role_inversions:
            if isinstance(item, Mapping):
                _add(item.get("conversation_id") or item.get("cid"))
            else:
                try:
                    item_map = normalize_mapping(item)
                except TypeError:
                    item_map = {}
                _add(item_map.get("conversation_id") or item_map.get("cid"))

    drifting = snap.get("drifting_cids")
    if isinstance(drifting, (list, tuple, set)):
        for cid in drifting:
            _add(cid)

    return cids


def _extract_telemetry_readiness(snap: Mapping[str, Any]) -> tuple[bool, int, int]:
    """Return ``(has_explicit_counts, telemetry_records, active_shifts)`` from a snapshot."""
    raw_counts_obj = snap.get("raw_counts")
    raw_counts = raw_counts_obj if isinstance(raw_counts_obj, Mapping) else {}

    has_telemetry = "telemetry_records" in raw_counts or "telemetry_records" in snap
    has_shifts = "active_shifts" in raw_counts or "active_shifts" in snap
    if not (has_telemetry and has_shifts):
        return False, 0, 0

    telemetry_raw = (
        raw_counts.get("telemetry_records")
        if "telemetry_records" in raw_counts
        else snap.get("telemetry_records")
    )
    shifts_raw = (
        raw_counts.get("active_shifts")
        if "active_shifts" in raw_counts
        else snap.get("active_shifts")
    )
    return True, _safe_int(telemetry_raw), _safe_int(shifts_raw)


def _has_concrete_live_receipt(snap: Mapping[str, Any]) -> bool:
    """Return True when the snapshot carries a concrete CI, blocker, or release-stall receipt."""
    if bool(snap.get("release_stall")) or bool(snap.get("main_ci_red")):
        return True
    if str(snap.get("ci_conclusion") or "").strip().lower() == "failure":
        return True
    if snap.get("blocker") or snap.get("blockers") or snap.get("concrete_receipt"):
        return True

    signals = snap.get("signals")
    if isinstance(signals, (list, tuple)):
        for raw_sig in signals:
            if isinstance(raw_sig, Mapping):
                sig = raw_sig
            else:
                try:
                    sig = normalize_mapping(raw_sig)
                except TypeError:
                    continue
            probe = str(sig.get("probe") or "").strip().lower()
            severity = str(sig.get("severity_hint") or sig.get("severity") or "").strip().lower()
            metrics_obj = sig.get("metrics")
            metrics = metrics_obj if isinstance(metrics_obj, Mapping) else {}

            if bool(metrics.get("alert_fired")):
                return True
            if str(metrics.get("ci_conclusion") or "").strip().lower() == "failure":
                return True
            if bool(metrics.get("blocked")) or bool(metrics.get("blocker")):
                return True
            if probe in _CONCRETE_RECEIPT_PROBES and severity in _CONCRETE_RECEIPT_SEVERITIES:
                return True
    return False


def _is_cold_telemetry_only(
    snap: Mapping[str, Any],
    *,
    drifting_cids: list[str],
    escaped_detections: list[Any] | tuple[Any, ...],
) -> bool:
    """Return True when a drift/failure verdict rests solely on an unpopulated cold snapshot."""
    has_counts, telemetry_records, active_shifts = _extract_telemetry_readiness(snap)
    if not has_counts:
        return False
    if telemetry_records > 0 or active_shifts > 0:
        return False
    if drifting_cids or escaped_detections:
        return False
    return not _has_concrete_live_receipt(snap)


def apply_reflexes(
    snapshot: Mapping[str, Any] | Any,
    verdict: Mapping[str, Any] | Any,
    *,
    ops_dir: Path | str | None = None,
    state_path: Path | str | None = None,
    rsi_events_path: Path | str | None = None,
    cooldown_s: float = DEFAULT_COOLDOWN_SECONDS,
    dry_run: bool = False,
    transport_fn: Callable[[str, str], Any] | None = None,
    tidy_runner: Callable[[], Mapping[str, Any]] | None = None,
    l0_cid: str | None = None,
    now_ts: float | None = None,
) -> ReflexOutcome:
    """Apply proprioception reflexes for a snapshot and critic verdict."""
    snap = normalize_mapping(snapshot)
    verd = normalize_mapping(verdict)

    resolved_ops_dir = Path(ops_dir) if ops_dir is not None else Path(".ops")
    resolved_state_path = (
        Path(state_path)
        if state_path is not None
        else resolved_ops_dir / "proprioception_state.json"
    )
    resolved_rsi_events_path = (
        Path(rsi_events_path)
        if rsi_events_path is not None
        else resolved_ops_dir / "rsi" / "events.jsonl"
    )
    effective_now = float(now_ts) if now_ts is not None else time.time()
    now_iso = _ts_to_iso(effective_now)
    active_l0 = (str(l0_cid).strip() if l0_cid else None) or resolve_active_l0_cid(
        resolved_ops_dir
    )

    send = (
        transport_fn
        if transport_fn is not None
        else (lambda cid, msg: _default_transport(cid, msg, ops_dir=resolved_ops_dir))
    )
    run_tidy = tidy_runner if tidy_runner is not None else _default_tidy_runner

    state = load_reflex_state(resolved_state_path)
    shift_interventions: dict[str, Any] = state.setdefault("shift_interventions", {})

    actions_taken: list[dict[str, Any]] = []
    skipped_by_cooldown: list[dict[str, Any]] = []
    nudges_sent: list[dict[str, Any]] = []
    alarms_sent: list[dict[str, Any]] = []
    rsi_events_written = 0
    tidy_triggered = False

    shift_id = str(snap.get("shift_id") or "current").strip() or "current"
    founder_interventions_per_shift: float | None = (
        float(shift_interventions[shift_id]) if shift_id in shift_interventions else None
    )

    health_state = str(verd.get("health_state") or "").strip()
    diagnosis = str(verd.get("diagnosis") or "").strip()
    corrective_action = str(verd.get("corrective_action") or "").strip()
    raw_escaped = verd.get("escaped_detections")
    escaped_detections = raw_escaped if isinstance(raw_escaped, (list, tuple)) else []

    # A. Drift / Org-Failure Alarm & Direct Auto-Nudge
    if health_state in _DRIFT_HEALTH_STATES:
        drifting_cids = _extract_drifting_cids(snap)
        if _is_cold_telemetry_only(
            snap,
            drifting_cids=drifting_cids,
            escaped_detections=escaped_detections,
        ):
            cold_family = f"observability_cold:{health_state}"
            cold_target = active_l0 or "global"
            if should_fire(
                state,
                cold_family,
                cold_target,
                now_ts=effective_now,
                cooldown_s=cooldown_s,
            ):
                mark_fired(
                    state,
                    cold_family,
                    cold_target,
                    now_ts=effective_now,
                    meta={
                        "health_state": "observability_cold",
                        "original_health_state": health_state,
                        "shift_id": shift_id,
                    },
                )
                cold_record: dict[str, Any] = {
                    "action": "observability_cold",
                    "failure_family": cold_family,
                    "health_state": "observability_cold",
                    "original_health_state": health_state,
                    "shift_id": shift_id,
                    "telemetry_records": 0,
                    "active_shifts": 0,
                    "paged_l0": False,
                    "dry_run": bool(dry_run),
                }
                actions_taken.append(cold_record)
                if not dry_run:
                    _append_jsonl(
                        resolved_rsi_events_path,
                        {
                            "event_type": "PROPRIOCEPTION_OBSERVABILITY_COLD",
                            "shift_id": shift_id,
                            "health_state": "observability_cold",
                            "original_health_state": health_state,
                            "telemetry_records": 0,
                            "active_shifts": 0,
                            "paged_l0": False,
                            "diagnosis": diagnosis,
                            "corrective_action": corrective_action,
                            "drifting_cids": drifting_cids,
                            "l0_cid": active_l0,
                            "ts_utc": now_iso,
                        },
                    )
                    rsi_events_written += 1
            else:
                skipped_by_cooldown.append(
                    {
                        "failure_family": cold_family,
                        "target_cid": cold_target,
                        "cooldown_s": float(cooldown_s),
                    }
                )
        else:
            drift_fired = False

            for cid in drifting_cids:
                if should_fire(
                    state,
                    "role_drift_nudge",
                    cid,
                    now_ts=effective_now,
                    cooldown_s=cooldown_s,
                ):
                    nudge_msg = (
                        f"[PROPRIOCEPTION AUTO-NUDGE] health={health_state}. "
                        f"Diagnosis: {diagnosis or 'role drift detected'}. "
                        f"Action: {corrective_action or 'Return to assigned role scope and report status.'}"
                    )
                    receipt: Any = None
                    if not dry_run:
                        receipt = send(cid, nudge_msg)
                    mark_fired(
                        state,
                        "role_drift_nudge",
                        cid,
                        now_ts=effective_now,
                        meta={"health_state": health_state},
                    )
                    nudge_record: dict[str, Any] = {
                        "conversation_id": cid,
                        "failure_family": "role_drift_nudge",
                        "health_state": health_state,
                        "message": nudge_msg,
                        "dry_run": bool(dry_run),
                    }
                    if receipt is not None:
                        nudge_record["receipt"] = receipt
                    nudges_sent.append(nudge_record)
                    actions_taken.append({"action": "role_drift_nudge", **nudge_record})
                    drift_fired = True
                else:
                    skipped_by_cooldown.append(
                        {
                            "failure_family": "role_drift_nudge",
                            "target_cid": cid,
                            "cooldown_s": float(cooldown_s),
                        }
                    )

            if active_l0:
                alarm_family = f"org_alarm:{health_state}"
                if should_fire(
                    state,
                    alarm_family,
                    active_l0,
                    now_ts=effective_now,
                    cooldown_s=cooldown_s,
                ):
                    alarm_msg = (
                        f"[ORG_PROPRIOCEPTION_ALARM] health={health_state} "
                        f"shift={shift_id}. "
                        f"Diagnosis: {diagnosis or 'unspecified'}. "
                        f"Corrective action: {corrective_action or 'inspect active lanes'}."
                    )
                    receipt = None
                    if not dry_run:
                        receipt = send(active_l0, alarm_msg)
                    mark_fired(
                        state,
                        alarm_family,
                        active_l0,
                        now_ts=effective_now,
                        meta={"health_state": health_state, "shift_id": shift_id},
                    )
                    alarm_record: dict[str, Any] = {
                        "conversation_id": active_l0,
                        "failure_family": alarm_family,
                        "health_state": health_state,
                        "message": alarm_msg,
                        "dry_run": bool(dry_run),
                    }
                    if receipt is not None:
                        alarm_record["receipt"] = receipt
                    alarms_sent.append(alarm_record)
                    actions_taken.append({"action": "org_alarm", **alarm_record})
                    drift_fired = True
                else:
                    skipped_by_cooldown.append(
                        {
                            "failure_family": alarm_family,
                            "target_cid": active_l0,
                            "cooldown_s": float(cooldown_s),
                        }
                    )

            if not dry_run and (drift_fired or (not drifting_cids and not active_l0)):
                rsi_event = {
                    "event_type": "PROPRIOCEPTION_DRIFT_ALARM",
                    "shift_id": shift_id,
                    "health_state": health_state,
                    "diagnosis": diagnosis,
                    "corrective_action": corrective_action,
                    "drifting_cids": drifting_cids,
                    "l0_cid": active_l0,
                    "ts_utc": now_iso,
                }
                _append_jsonl(resolved_rsi_events_path, rsi_event)
                rsi_events_written += 1

    # B. HumanCorrectionEscapedDetection Reflex & founder_interventions_per_shift -> 0 KPI
    for raw_item in escaped_detections:
        item = normalize_mapping(raw_item)
        cid = str(item.get("conversation_id") or item.get("cid") or "").strip()
        defect_family = str(item.get("defect_family") or "unknown").strip() or "unknown"
        summary = str(item.get("summary") or item.get("description") or "").strip()
        confidence = item.get("confidence")
        target_key = f"{shift_id}:{cid}:{defect_family}"

        if should_fire(
            state,
            "human_correction_escaped",
            target_key,
            now_ts=effective_now,
            cooldown_s=cooldown_s,
        ):
            count = _safe_int(shift_interventions.get(shift_id, 0)) + 1
            shift_interventions[shift_id] = count
            founder_interventions_per_shift = float(count)

            escaped_event = {
                "event_type": "HUMAN_INTERVENTION_ESCAPED_DETECTION",
                "shift_id": shift_id,
                "conversation_id": cid,
                "defect_family": defect_family,
                "summary": summary,
                "confidence": confidence,
                "founder_interventions_per_shift": count,
                "ts_utc": now_iso,
            }
            if not dry_run:
                _append_jsonl(resolved_rsi_events_path, escaped_event)
                rsi_events_written += 1

            meta_msg = (
                f"[META-META-META TRIGGER] shift={shift_id} cid={cid or 'unknown'} "
                f"defect_family={defect_family} founder_interventions_per_shift={count}. "
                f"Summary: {summary or 'human correction escaped self-detection'}. "
                "Required: (a) cure the defect family, "
                "(b) ship the missing self-detector so the organism catches it BEFORE the human next time, and "
                "(c) record the blind spot into .ops/rsi/events.jsonl."
            )
            receipt = None
            if active_l0:
                if not dry_run:
                    receipt = send(active_l0, meta_msg)
                alarm_record = {
                    "conversation_id": active_l0,
                    "failure_family": "human_correction_escaped",
                    "target_key": target_key,
                    "defect_family": defect_family,
                    "message": meta_msg,
                    "dry_run": bool(dry_run),
                }
                if receipt is not None:
                    alarm_record["receipt"] = receipt
                alarms_sent.append(alarm_record)

            mark_fired(
                state,
                "human_correction_escaped",
                target_key,
                now_ts=effective_now,
                meta={"shift_id": shift_id, "defect_family": defect_family},
            )
            actions_taken.append(
                {
                    "action": "human_correction_escaped",
                    "shift_id": shift_id,
                    "conversation_id": cid,
                    "defect_family": defect_family,
                    "founder_interventions_per_shift": count,
                    "dry_run": bool(dry_run),
                }
            )
        else:
            skipped_by_cooldown.append(
                {
                    "failure_family": "human_correction_escaped",
                    "target_cid": target_key,
                    "cooldown_s": float(cooldown_s),
                }
            )

    # C. Safe Mechanical Auto-Healer (bus tidy)
    zombie_count = _safe_int(snap.get("zombie_count"))
    completed_unarchived_count = _safe_int(snap.get("completed_unarchived_count"))
    zombies_raw = snap.get("zombies")
    zombies_len = len(zombies_raw) if isinstance(zombies_raw, (list, tuple, set)) else 0
    total_zombies = max(zombie_count, zombies_len)
    pileup = total_zombies + completed_unarchived_count

    if pileup > 0:
        if should_fire(
            state,
            "bus_tidy_autoheal",
            "global",
            now_ts=effective_now,
            cooldown_s=cooldown_s,
        ):
            if dry_run:
                actions_taken.append(
                    {
                        "action": "bus_tidy_autoheal",
                        "pileup": pileup,
                        "zombie_count": total_zombies,
                        "completed_unarchived_count": completed_unarchived_count,
                        "dry_run": True,
                        "tidy_triggered": False,
                    }
                )
            else:
                tidy_receipt = dict(run_tidy() or {})
                mark_fired(
                    state,
                    "bus_tidy_autoheal",
                    "global",
                    now_ts=effective_now,
                    meta={"pileup": pileup},
                )
                tidy_triggered = True
                _append_jsonl(
                    resolved_rsi_events_path,
                    {
                        "event_type": "PROPRIOCEPTION_AUTO_HEAL_TIDY",
                        "shift_id": shift_id,
                        "pileup": pileup,
                        "zombie_count": total_zombies,
                        "completed_unarchived_count": completed_unarchived_count,
                        "receipt": tidy_receipt,
                        "ts_utc": now_iso,
                    },
                )
                rsi_events_written += 1
                actions_taken.append(
                    {
                        "action": "bus_tidy_autoheal",
                        "pileup": pileup,
                        "zombie_count": total_zombies,
                        "completed_unarchived_count": completed_unarchived_count,
                        "receipt": tidy_receipt,
                        "dry_run": False,
                        "tidy_triggered": True,
                    }
                )
        else:
            skipped_by_cooldown.append(
                {
                    "failure_family": "bus_tidy_autoheal",
                    "target_cid": "global",
                    "cooldown_s": float(cooldown_s),
                }
            )

    if not dry_run:
        save_reflex_state(resolved_state_path, state)

    return ReflexOutcome(
        actions_taken=actions_taken,
        skipped_by_cooldown=skipped_by_cooldown,
        rsi_events_written=rsi_events_written,
        nudges_sent=nudges_sent,
        alarms_sent=alarms_sent,
        tidy_triggered=tidy_triggered,
        dry_run=bool(dry_run),
        founder_interventions_per_shift=founder_interventions_per_shift,
    )
