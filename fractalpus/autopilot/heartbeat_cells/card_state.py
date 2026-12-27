"""Shift-card classification, timestamp parsing, shifts-dir resolution, and transcript cancellation."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bus.reap_orphans import _worktree_has_recent_unpushed_work, card_worktree

from ._common import (
    CANCELLATION_MARKERS,
    IDLE_STATE_VALUES,
    INACTIVE_CARD_STATUSES,
    _DONE_TS_FIELDS,
    _f,
)


def _is_card_inactive(data: dict[str, Any]) -> bool:
    """Return True if a shift card represents a retired, archived, or completed lane."""
    inactive_statuses = _f("INACTIVE_CARD_STATUSES", INACTIVE_CARD_STATUSES)
    status = str(data.get("status") or "").strip().lower()
    if status in inactive_statuses:
        return True
    if bool(data.get("retired")) or bool(data.get("archived")) or bool(data.get("done")):
        return True
    if data.get("active") is False:
        return True
    if str(data.get("retired_utc") or "").strip():
        return True
    if str(data.get("title") or "").strip().startswith("[SHIFT-ENDED]"):
        return True
    return False


def _is_standing_by_or_cos(card: dict[str, Any]) -> bool:
    """Return True if a shift card is a standing-by/waiting coordinator, pinned L0/L1, or chief_of_staff."""
    role = str(card.get("role") or "").strip().lower()
    if role in {"chief_of_staff", "cos"}:
        return True
    for field_name in ("slot", "handle", "name", "title"):
        val = str(card.get(field_name) or "").strip().lower()
        if val and (
            val.startswith("@cos")
            or val.startswith("cos-")
            or "@cos-" in val
            or "chief_of_staff" in val
        ):
            return True
    level = str(card.get("level") or "").strip().upper()
    if level in {"L0", "L1"} and (card.get("pinned") is True or card.get("protected") is True):
        return True
    if bool(card.get("standing_by")):
        return True
    status = str(card.get("status") or "").strip().lower()
    if status in {
        "waiting_for_children",
        "waiting_on_active_child",
        "standing_by",
        "standby",
    }:
        return True
    return False


def _is_unknown_run_state(card: dict[str, Any]) -> bool:
    """Return True if the card explicitly records indeterminate UNKNOWN run_state."""
    raw = str(card.get("run_state") or "").strip().upper()
    raw = raw.replace("RUN_STATE_", "")
    return raw == "UNKNOWN"


def _query_live_conv_state(cid: str) -> str:
    """Return an unconfirmed state if ConversationService is unavailable."""
    try:
        from fractalpus.bus import resolve_org_bus

        ob = resolve_org_bus(None)
        get_state = getattr(ob, "get_conv_state", None)
        if callable(get_state):
            raw = str(get_state(cid) or "").strip().upper()
            return raw
    except Exception:
        pass
    return ""


def _is_parent_in_rotation_grace(
    parent_card: dict[str, Any] | None,
    *,
    now: float,
    grace_sec: float = 900.0,
) -> bool:
    """Return True if parent has successor_cid or retired_utc < grace_sec old."""
    if not isinstance(parent_card, dict):
        return False
    if str(
        parent_card.get("successor_cid")
        or parent_card.get("successor_conversation_id")
        or ""
    ).strip():
        return True
    parse_ts = _f("_parse_ts_epoch", _parse_ts_epoch)
    for field_name in ("retired_utc", "retired_at", "archived_utc"):
        ep = parse_ts(parent_card.get(field_name))
        if ep is not None:
            return (now - ep) < max(0.0, float(grace_sec))
    return False


def _worktree_has_recent_edits(
    worktree_path: str | Path | None, *, now: float, grace_sec: float = 3600.0
) -> bool:
    """Protect recent edits and inconclusive Git probes identically in both reapers."""
    helper = _f("_worktree_has_recent_unpushed_work", _worktree_has_recent_unpushed_work)
    return helper({"worktree": worktree_path}, now_ts=now, recent_minutes=grace_sec / 60)


def _parse_ts_epoch(val: Any) -> float | None:
    """Parse a Unix epoch (int/float/numeric str) or RFC3339/ISO-8601 string into epoch seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if fval > 0.0 else None
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        try:
            fval = float(s)
            return fval if fval > 0.0 else None
        except ValueError:
            pass
        if s.endswith(("Z", "z")):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ep = dt.timestamp()
            return ep if ep > 0.0 else None
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _extract_explicit_child_done_ts(card: dict[str, Any], now: float) -> float:
    """Extract explicit child completion timestamp hints from a shift card."""
    parse_ts = _f("_parse_ts_epoch", _parse_ts_epoch)
    best = 0.0
    ep = parse_ts(card.get("latest_child_done_ts"))
    if ep is not None and ep > best:
        best = ep
    raw_age = card.get("child_done_age_sec")
    if (
        raw_age is not None
        and not isinstance(raw_age, bool)
        and isinstance(raw_age, (int, float))
    ):
        ts = now - max(0.0, float(raw_age))
        if ts > best:
            best = ts
    return best


def _latest_done_sentinel_ts(card: dict[str, Any]) -> float:
    cw_fn = _f("card_worktree", card_worktree)
    paths = []
    if card.get("done_sentinel"):
        paths.append(Path(str(card["done_sentinel"])))
    for directory in (card.get("output_dir"), cw_fn(card)):
        if directory:
            paths.append(Path(str(directory)) / "DONE.json")
    best = 0.0
    for path in paths:
        try:
            if path.is_file():
                best = max(best, path.stat().st_mtime)
        except OSError:
            continue
    return best


def _extract_card_done_ts(card: dict[str, Any], now: float) -> float:
    """Extract the completion timestamp of an inactive/done shift card or manifest entry."""
    explicit_fn = _f("_extract_explicit_child_done_ts", _extract_explicit_child_done_ts)
    sentinel_fn = _f("_latest_done_sentinel_ts", _latest_done_sentinel_ts)
    parse_ts = _f("_parse_ts_epoch", _parse_ts_epoch)
    done_fields = _f("_DONE_TS_FIELDS", _DONE_TS_FIELDS)

    best = max(explicit_fn(card, now), sentinel_fn(card))
    for field_name in done_fields:
        ep = parse_ts(card.get(field_name))
        if ep is not None and ep > best:
            best = ep

    if best <= 0.0:
        ep = parse_ts(card.get("last_activity_epoch"))
        if ep is not None and ep > 0.0:
            best = ep

    if best <= 0.0:
        raw_silence = card.get("silence_age_sec")
        if (
            raw_silence is not None
            and not isinstance(raw_silence, bool)
            and isinstance(raw_silence, (int, float))
        ):
            ts = now - max(0.0, float(raw_silence))
            if ts > 0.0:
                best = ts

    if best <= 0.0:
        raw_cp = card.get("_card_path")
        if raw_cp:
            cp = Path(str(raw_cp))
            try:
                if cp.is_file():
                    mt = cp.stat().st_mtime
                    if mt > 0.0:
                        best = mt
            except OSError:
                pass

    return best


def _format_done_ts(ts: float) -> int | float:
    """Format a completion epoch cleanly for JSON receipts."""
    if ts <= 0.0:
        return 0
    if ts == int(ts):
        return int(ts)
    return round(ts, 3)


def resolve_default_shifts_dir(repo_dir: Path | str) -> Path:
    """Resolve default shifts_dir from Fractalpus config, falling back to repo/sibling heuristics.

    Precedence:
    1. ``paths.shifts_dir`` from ``load_config(repo_dir)`` (if non-empty).
    2. ``<paths.ops_runtime_dir>/shifts`` from ``load_config(repo_dir)`` (if non-empty).
    3. Populated ``<repo_dir>/.ops/shifts`` (directory exists and contains ``*.json``).
    4. Sibling ``<repo_dir.parent>/<repo_dir.name>-ops/shifts`` (if directory exists).
    5. ``<repo_dir>/.ops/shifts``.
    """
    repo_path = Path(repo_dir).expanduser().resolve()
    cfg: dict[str, Any] = {}
    try:
        from fractalpus.config_loader import load_config as _load_config

        loaded = _load_config(repo_path)
        if isinstance(loaded, dict):
            cfg = loaded
    except Exception:
        try:
            from scripts.config_loader import load_config as _load_config

            loaded = _load_config(repo_path)
            if isinstance(loaded, dict):
                cfg = loaded
        except Exception:
            cfg = {}

    paths_cfg = cfg.get("paths")
    if isinstance(paths_cfg, dict):
        raw_shifts = paths_cfg.get("shifts_dir")
        if isinstance(raw_shifts, str) and raw_shifts.strip():
            p = Path(raw_shifts.strip()).expanduser()
            return p if p.is_absolute() else (repo_path / p).resolve()
        raw_ops = paths_cfg.get("ops_runtime_dir")
        if isinstance(raw_ops, str) and raw_ops.strip():
            p = Path(raw_ops.strip()).expanduser()
            base = p if p.is_absolute() else (repo_path / p).resolve()
            return base / "shifts"

    repo_shifts = repo_path / ".ops" / "shifts"
    if repo_shifts.is_dir() and any(repo_shifts.glob("*.json")):
        return repo_shifts
    ext_shifts = repo_path.parent / f"{repo_path.name}-ops" / "shifts"
    if ext_shifts.is_dir():
        return ext_shifts
    return repo_shifts


def detect_transcript_cancellation(
    transcript_path: Path | str | None,
    *,
    tail_bytes: int = 32768,
) -> dict[str, Any]:
    """Read the tail of a lane's ``transcript.jsonl`` and detect current cancellation or silent IDLE.

    Inspects non-empty lines from the tail backwards so historical cancellation
    markers superseded by later conversation turns do NOT falsely report the
    lane as currently canceled. Distinguishes terminal ``PLANNER_RESPONSE: CANCELED``
    (``terminal_planner_canceled=True``) from ``Step was canceled``.
    """
    idle_vals = _f("IDLE_STATE_VALUES", IDLE_STATE_VALUES)
    cancel_markers = _f("CANCELLATION_MARKERS", CANCELLATION_MARKERS)

    result: dict[str, Any] = {
        "canceled": False,
        "terminal_planner_canceled": False,
        "idle_silent": False,
        "reason": "none",
        "marker": None,
        "source": None,
    }
    if not transcript_path:
        return result
    path = Path(transcript_path)
    if not path.is_file():
        return result
    result["source"] = str(path)
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > tail_bytes:
                fh.seek(size - tail_bytes)
            raw = fh.read()
        text = raw.decode("utf-8", errors="replace")
    except Exception:
        return result

    non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty_lines:
        return result

    saw_trailing_idle = False
    for line in reversed(non_empty_lines):
        if line in idle_vals:
            saw_trailing_idle = True
            continue
        try:
            frame = json.loads(line)
        except ValueError:
            break
        if not isinstance(frame, dict):
            break
        # A turn quoting an error (even one also tagged IDLE) supersedes it.
        event = str(frame.get("event") or frame.get("type") or "").strip().upper()
        role = str(frame.get("role") or "").strip().upper()
        if event in {"TURN", "USER", "ASSISTANT"} or role in {"USER", "ASSISTANT"}:
            break
        status = str(frame.get("status") or "").strip().upper()
        if event == "PLANNER_RESPONSE" and status in {"CANCELED", "CANCELLED"}:
            result.update(
                canceled=True,
                terminal_planner_canceled=True,
                reason="planner_response_canceled",
                marker="PLANNER_RESPONSE: CANCELED",
            )
            return result
        if event in {"ERR", "ERROR", "CANCELED", "CANCELLED"}:
            messages = [
                str(frame.get(key) or "").strip()
                for key in ("detail", "msg", "message", "text", "error")
            ]
            for marker, reason in cancel_markers:
                if any(msg == marker or msg.startswith(marker + " by ") for msg in messages):
                    result.update(
                        canceled=True,
                        terminal_planner_canceled=reason == "planner_response_canceled",
                        reason=reason,
                        marker=marker,
                    )
                    return result
            break
        run_state = str(frame.get("run_state") or frame.get("runState") or status).strip().upper()
        if run_state in idle_vals and event in {"", "STATE", "STATUS", "RUN_STATE"}:
            saw_trailing_idle = True
            continue
        # Any normal turn/tool/output line supersedes earlier cancellation markers.
        break

    if saw_trailing_idle:
        result["idle_silent"] = True
        result["reason"] = "silent_idle"
        result["marker"] = "IDLE"
        return result
    return result


def _inspect_lane_transcript(
    card: dict[str, Any],
    transcript_path: Path | str | None = None,
    *,
    tail_bytes: int = 32768,
) -> dict[str, Any]:
    """Combine transcript tail cancellation detection with shift-card IDLE state."""
    detect_fn = _f("detect_transcript_cancellation", detect_transcript_cancellation)
    idle_vals = _f("IDLE_STATE_VALUES", IDLE_STATE_VALUES)
    signal = detect_fn(transcript_path, tail_bytes=tail_bytes)
    if signal["canceled"] or signal["idle_silent"]:
        return signal
    for key in ("run_state", "status"):
        val = card.get(key)
        if isinstance(val, str) and val.strip().upper() in idle_vals:
            signal["idle_silent"] = True
            signal["reason"] = "silent_idle"
            signal["marker"] = "IDLE"
            return signal
    return signal
