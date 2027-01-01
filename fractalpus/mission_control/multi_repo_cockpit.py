"""Read-only Multi-Repo Swarm Cockpit Aggregator (Issue #5755).

Discovers enrolled Autopilot Hub workspaces (or accepts explicit ``workspace_roots``)
and aggregates live read-only fleet health, active waves, running shift counts,
open/queued PR counts, and degraded-organ alerts without invented concurrency or
workspace caps.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_hub import list_enrolled_repos
from fractalpus.mission_control.data import (
    _prefer_local_ops_dir,
    _read_json_safe,
    _summarize_active_waves,
    collect_autopilot_health,
    collect_prs_and_ci,
    collect_release_train_status,
    collect_swarm_status,
    collect_world_state_summary,
)

MULTI_REPO_COCKPIT_SCHEMA_VERSION = "mission_control.multi_repo_cockpit.v1"
MULTI_REPO_SSE_SCHEMA_VERSION = "mission_control.multi_repo_sse.v1"

_ACTIVE_STATUSES: frozenset[str] = frozenset({"active", "running", "in_progress"})
_DEGRADED_STATUSES: frozenset[str] = frozenset(
    {"degraded", "error", "failed", "blocked", "stuck", "offline", "unhealthy"}
)

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_INTERNAL_KV_RE = re.compile(
    r"\b(?:cid|slot|conversation_id|parent_cid|parent_id)\s*[:=]\s*[^\s,;)]*",
    re.IGNORECASE,
)
_LANE_TAG_RE = re.compile(r"\[L[0-3][^\]]*\]")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>|,;)]+")
_POSIX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[^\s\"'<>|,;)]+")
_TILDE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])~/[^\s\"'<>|,;)]+")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _compute_age_seconds(iso_ts: Any, *, now_utc: datetime | None = None) -> float | None:
    """Return non-negative age in seconds for an ISO-8601 UTC timestamp, or ``None``."""
    raw = str(iso_ts or "").strip()
    if not raw:
        return None
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    ref = now_utc if now_utc is not None else datetime.now(timezone.utc)
    age_s = (ref - parsed.astimezone(timezone.utc)).total_seconds()
    return round(max(0.0, age_s), 2)


def _normalize_path_key(path: Path | str) -> str:
    resolved = str(Path(path).expanduser().resolve())
    return os.path.normcase(resolved) if os.name == "nt" else resolved


def _sanitize_text(text: Any) -> str:
    """Strip raw UUIDs, internal IDs, lane tags, and local paths for default views."""
    cleaned = str(text or "")
    cleaned = _INTERNAL_KV_RE.sub("", cleaned)
    cleaned = _UUID_RE.sub("", cleaned)
    cleaned = _LANE_TAG_RE.sub("", cleaned)
    cleaned = _WIN_PATH_RE.sub("", cleaned)
    cleaned = _POSIX_HOME_PATH_RE.sub("", cleaned)
    cleaned = _TILDE_PATH_RE.sub("", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip(" ,;:-")
    return cleaned


def _safe_nonneg_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    if isinstance(value, list):
        return len(value)
    return None


def _try_load_json_with_error(path: Path) -> tuple[Any | None, str | None]:
    """Read JSON from ``path`` distinguishing missing from unreadable/malformed."""
    try:
        if not path.is_file():
            return None, None
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"unreadable {path.name}: {exc.__class__.__name__}"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError:
        return None, f"malformed JSON in {path.name}"


def discover_cockpit_workspaces(
    workspace_roots: Sequence[Path | str] | None = None,
    *,
    hub_state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
) -> tuple[list[tuple[Path, dict[str, Any]]], str]:
    """Discover workspaces from explicit roots or the Autopilot Hub registry.

    Returns ``(entries, discovery_source)`` where each entry is
    ``(resolved_path, hub_metadata_dict)``. Zero invented workspace limits.
    """
    seen: set[str] = set()
    ordered: list[tuple[Path, dict[str, Any]]] = []

    if workspace_roots is not None:
        for raw_root in workspace_roots:
            text = str(raw_root or "").strip()
            if not text:
                continue
            resolved = Path(text).expanduser().resolve()
            key = _normalize_path_key(resolved)
            if key in seen:
                continue
            seen.add(key)
            ordered.append((resolved, {}))
        return ordered, "explicit"

    enrolled = list_enrolled_repos(state_path=hub_state_path, hub_dir=hub_dir)
    for entry in enrolled:
        if not isinstance(entry, Mapping):
            continue
        raw_dir = str(entry.get("repo_dir") or "").strip()
        if not raw_dir:
            continue
        resolved = Path(raw_dir).expanduser().resolve()
        key = _normalize_path_key(resolved)
        if key in seen:
            continue
        seen.add(key)
        ordered.append((resolved, dict(entry)))
    return ordered, "autopilot_hub"


def _make_alert(
    organ: str,
    summary: str,
    *,
    severity: str = "warning",
    detail: str = "",
) -> dict[str, str]:
    clean_summary = _sanitize_text(summary) or f"{organ} reported an issue"
    return {
        "organ": str(organ).strip() or "unknown",
        "severity": "critical" if severity == "critical" else "warning",
        "summary": clean_summary,
        "detail": str(detail or summary).strip(),
    }


def _extract_pr_counts(
    repo_root: Path,
    ops_dir: Path,
    daemon_state: Mapping[str, Any] | None,
    *,
    include_prs: bool,
) -> tuple[int, int, str]:
    """Return ``(open_prs, queued_prs, source)`` from local state or live ``gh``."""
    open_prs = 0
    queued_prs = 0
    source = "none"

    if include_prs:
        prs_bundle = collect_prs_and_ci(repo_root)
        if prs_bundle.get("observed"):
            open_prs = len(prs_bundle.get("prs") or [])
            source = "gh"

    pr_queue_data = _read_json_safe(ops_dir / "pr_queue.json")
    if isinstance(pr_queue_data, Mapping):
        q_val = _safe_nonneg_int(pr_queue_data.get("queued_prs"))
        if q_val is None:
            q_val = _safe_nonneg_int(pr_queue_data.get("queue"))
        if q_val is not None:
            queued_prs = q_val
            if source == "none":
                source = "local_pr_queue"
        o_val = _safe_nonneg_int(pr_queue_data.get("open_prs"))
        if o_val is not None and source != "gh":
            open_prs = o_val
            source = "local_pr_queue"
    elif isinstance(pr_queue_data, list):
        queued_prs = len(pr_queue_data)
        if source == "none":
            source = "local_pr_queue"

    rt_state = _read_json_safe(ops_dir / "release_train_subsystem_state.json")
    if isinstance(rt_state, Mapping):
        if queued_prs == 0:
            rt_q = _safe_nonneg_int(rt_state.get("queued_prs"))
            if rt_q is None:
                rt_q = _safe_nonneg_int(rt_state.get("pending_prs"))
            if rt_q is not None:
                queued_prs = rt_q
                if source == "none":
                    source = "release_train_state"
        if open_prs == 0 and source != "gh":
            rt_o = _safe_nonneg_int(rt_state.get("open_prs"))
            if rt_o is not None:
                open_prs = rt_o
                source = "release_train_state"

    if isinstance(daemon_state, Mapping):
        if open_prs == 0 and source != "gh":
            d_o = _safe_nonneg_int(daemon_state.get("open_prs"))
            if d_o is not None:
                open_prs = d_o
                source = "autopilot_daemon"
        if queued_prs == 0:
            d_q = _safe_nonneg_int(daemon_state.get("queued_prs"))
            if d_q is not None:
                queued_prs = d_q
                if source == "none":
                    source = "autopilot_daemon"

    return open_prs, queued_prs, source


def _collect_degraded_organ_alerts(
    ops_dir: Path,
    hub_meta: Mapping[str, Any],
    daemon_state: Mapping[str, Any] | None,
    daemon_error: str | None,
    autopilot_health: Mapping[str, Any],
    release_train: Mapping[str, Any],
) -> list[dict[str, str]]:
    alerts: list[dict[str, str]] = []

    if daemon_error:
        alerts.append(_make_alert("autopilot_daemon", daemon_error, severity="warning"))

    hub_status = str(hub_meta.get("status") or "").strip().lower()
    hub_errors = hub_meta.get("last_errors")
    if hub_status in _DEGRADED_STATUSES:
        detail = f"hub status={hub_status}"
        alerts.append(_make_alert("autopilot_hub", f"Hub reports {hub_status}", detail=detail))
    if isinstance(hub_errors, list):
        for err in hub_errors:
            text = str(err or "").strip()
            if text:
                alerts.append(_make_alert("autopilot_hub", text, detail=text))

    ap_status = str(autopilot_health.get("status") or "").strip().lower()
    if ap_status in _DEGRADED_STATUSES:
        alerts.append(
            _make_alert(
                "autopilot",
                f"Autopilot is {ap_status}",
                severity="critical" if ap_status in {"error", "failed", "offline"} else "warning",
                detail=str(autopilot_health.get("summary") or ap_status),
            )
        )

    if isinstance(daemon_state, Mapping):
        raw_degraded = daemon_state.get("degraded_organs")
        if isinstance(raw_degraded, Mapping):
            for organ, info in sorted(raw_degraded.items()):
                msg = info.get("reason") or info.get("summary") or info.get("error") if isinstance(info, Mapping) else info
                alerts.append(
                    _make_alert(
                        str(organ),
                        str(msg or f"{organ} is degraded"),
                        severity="warning",
                        detail=str(msg or organ),
                    )
                )
        elif isinstance(raw_degraded, list):
            for item in raw_degraded:
                if isinstance(item, Mapping):
                    organ = str(item.get("organ") or item.get("name") or "organ")
                    msg = str(item.get("reason") or item.get("summary") or item.get("error") or f"{organ} is degraded")
                    sev = str(item.get("severity") or "warning")
                    alerts.append(_make_alert(organ, msg, severity=sev, detail=msg))
                elif str(item or "").strip():
                    name = str(item).strip()
                    alerts.append(_make_alert(name, f"{name} is degraded", detail=name))

        last_errors = daemon_state.get("last_errors")
        if isinstance(last_errors, list):
            for err in last_errors:
                text = str(err or "").strip()
                if text:
                    alerts.append(_make_alert("autopilot", text, detail=text))

    organs_health, organs_err = _try_load_json_with_error(ops_dir / "organs_health.json")
    if organs_err:
        alerts.append(_make_alert("organs_health", organs_err, severity="warning"))
    elif isinstance(organs_health, Mapping):
        for organ, info in sorted(organs_health.items()):
            if isinstance(info, Mapping):
                st = str(info.get("status") or info.get("state") or "").strip().lower()
                if st in _DEGRADED_STATUSES:
                    reason = str(info.get("reason") or info.get("summary") or info.get("error") or f"{organ} is {st}")
                    alerts.append(
                        _make_alert(
                            str(organ),
                            reason,
                            severity="critical" if st in {"failed", "offline"} else "warning",
                            detail=reason,
                        )
                    )

    rt_status = str(release_train.get("train_status") or "").strip().lower()
    if rt_status in _DEGRADED_STATUSES:
        alerts.append(
            _make_alert(
                "release_train",
                f"Release train is {rt_status}",
                detail=str(release_train.get("summary") or rt_status),
            )
        )

    return alerts


def _collect_active_waves_count(
    ops_dir: Path,
    daemon_state: Mapping[str, Any] | None,
    active_waves_summary: Mapping[str, Any],
    swarm: Mapping[str, Any],
) -> int:
    if isinstance(daemon_state, Mapping):
        explicit = _safe_nonneg_int(daemon_state.get("active_waves"))
        if explicit is not None:
            return explicit

    waves_dir = ops_dir / "waves"
    if waves_dir.is_dir():
        active_wave_files = 0
        try:
            wave_entries = sorted(waves_dir.glob("*.json"))
        except OSError:
            wave_entries = []
        for wf in wave_entries:
            data = _read_json_safe(wf)
            if not isinstance(data, Mapping):
                continue
            st = str(data.get("status") or data.get("state") or "").strip().lower()
            if st in _ACTIVE_STATUSES:
                active_wave_files += 1
        if active_wave_files > 0:
            return active_wave_files

    active_running = _safe_nonneg_int(active_waves_summary.get("active_running")) or 0
    if active_running > 0:
        return active_running
    hierarchy = swarm.get("hierarchy") or {}
    return sum(
        1
        for lvl in ("L0", "L1", "L2")
        for node in (hierarchy.get(lvl) or [])
        if isinstance(node, Mapping) and str(node.get("status") or "").strip().lower() in _ACTIVE_STATUSES
    )


def _empty_world_state_summary() -> dict[str, Any]:
    return {
        "observed": False,
        "read_share": {
            "observed": False,
            "status": "unavailable",
            "hits": 0,
            "misses": 0,
            "total_requests": 0,
            "hit_rate_ratio": None,
            "hit_rate_pct": None,
            "source": "",
        },
        "hdesk_seats": {
            "observed": False,
            "status": "empty",
            "counts": {
                "total": 0,
                "active": 0,
                "available": 0,
                "degraded": 0,
                "offline": 0,
                "unknown": 0,
            },
            "seats": [],
            "sources": [],
        },
        "hub_runtime": {
            "observed": False,
            "native": {
                "runtime": "native",
                "observed": False,
                "pid": None,
                "state": "not_running",
                "rss_bytes": None,
                "rss_mb": None,
                "source": "",
            },
            "python": {
                "runtime": "python",
                "observed": False,
                "pid": None,
                "state": "not_running",
                "rss_bytes": None,
                "rss_mb": None,
                "source": "",
            },
            "preferred_runtime": "none",
        },
    }


def _collect_workspace_status(
    repo_root: Path,
    hub_meta: Mapping[str, Any],
    *,
    include_prs: bool,
) -> dict[str, Any]:
    repo_name = repo_root.name or str(repo_root)
    try:
        repo_exists = repo_root.is_dir()
    except OSError as exc:
        repo_exists = False
        alert = _make_alert(
            "workspace",
            "Repository directory is unreachable",
            severity="critical",
            detail=f"unreachable directory ({exc.__class__.__name__}): {repo_root}",
        )
        return {
            "repo_name": repo_name,
            "repo_root": str(repo_root),
            "exists": False,
            "ops_initialized": False,
            "status": "degraded",
            "hub_status": str(hub_meta.get("status") or "offline"),
            "active_waves": 0,
            "active_shifts": 0,
            "active_shift_ids": [],
            "total_shifts": 0,
            "open_prs": 0,
            "queued_prs": 0,
            "pr_source": "none",
            "tick_count": int(hub_meta.get("tick_count") or 0),
            "tick_latency_ms": None,
            "last_tick_utc": "",
            "last_tick_age_s": None,
            "degraded_organ_alerts": [alert],
            "world_state": _empty_world_state_summary(),
        }
    if not repo_exists:
        alert = _make_alert(
            "workspace",
            "Repository directory is offline or missing",
            severity="critical",
            detail=f"missing directory: {repo_root}",
        )
        return {
            "repo_name": repo_name,
            "repo_root": str(repo_root),
            "exists": False,
            "ops_initialized": False,
            "status": "degraded",
            "hub_status": str(hub_meta.get("status") or "offline"),
            "active_waves": 0,
            "active_shifts": 0,
            "active_shift_ids": [],
            "total_shifts": 0,
            "open_prs": 0,
            "queued_prs": 0,
            "pr_source": "none",
            "tick_count": int(hub_meta.get("tick_count") or 0),
            "tick_latency_ms": None,
            "last_tick_utc": "",
            "last_tick_age_s": None,
            "degraded_organ_alerts": [alert],
            "world_state": _empty_world_state_summary(),
        }

    ops_dir = _prefer_local_ops_dir(repo_root)
    try:
        ops_initialized = ops_dir.is_dir()
    except OSError:
        ops_initialized = False

    daemon_state, daemon_error = (
        _try_load_json_with_error(ops_dir / "autopilot_daemon.json")
        if ops_initialized
        else (None, None)
    )
    daemon_map = daemon_state if isinstance(daemon_state, Mapping) else None

    swarm = collect_swarm_status(repo_root) if ops_initialized else {"observed": False, "counts": {}, "hierarchy": {}, "total_agents": 0}
    active_waves_summary = _summarize_active_waves(swarm)
    autopilot_health = collect_autopilot_health(repo_root) if ops_initialized else {"observed": False, "status": "idle", "summary": "Uninitialized"}
    release_train = collect_release_train_status(repo_root) if ops_initialized else {"observed": False, "train_status": "unknown", "summary": ""}

    # Collect active shifts and IDs (IDs only surfaced when include_ids/verbose is set).
    active_shift_ids: list[str] = []
    hierarchy = swarm.get("hierarchy") or {}
    for lvl in ("L0", "L1", "L2", "L3"):
        for node in hierarchy.get(lvl) or []:
            st = str(node.get("status") or "").strip().lower()
            if st in _ACTIVE_STATUSES:
                node_id = str(node.get("id") or "").strip()
                if node_id:
                    active_shift_ids.append(node_id)

    active_shifts = int(active_waves_summary.get("active_running") or 0)
    total_shifts = int(swarm.get("total_agents") or 0)
    active_waves = _collect_active_waves_count(ops_dir, daemon_map, active_waves_summary, swarm)

    open_prs, queued_prs, pr_source = _extract_pr_counts(
        repo_root,
        ops_dir,
        daemon_map,
        include_prs=include_prs,
    )

    # Detect corrupt shift cards without crashing.
    alerts = _collect_degraded_organ_alerts(
        ops_dir,
        hub_meta,
        daemon_map,
        daemon_error,
        autopilot_health,
        release_train,
    )
    shifts_dir = ops_dir / "shifts"
    if shifts_dir.is_dir():
        try:
            shift_files = sorted(
                p for p in shifts_dir.glob("*.json") if p.is_file() and not p.name.endswith(".staleness.json")
            )
        except OSError:
            shift_files = []
        for sf in shift_files:
            _, sf_err = _try_load_json_with_error(sf)
            if sf_err:
                alerts.append(_make_alert("shifts", sf_err, severity="warning"))

    status = "degraded" if alerts else "healthy"
    raw_tick_count = autopilot_health.get("tick_count")
    hub_tick_count = _safe_nonneg_int(hub_meta.get("tick_count")) or 0
    tick_count = (
        raw_tick_count
        if isinstance(raw_tick_count, int) and not isinstance(raw_tick_count, bool) and raw_tick_count > 0
        else hub_tick_count
    )
    last_tick_utc = str(autopilot_health.get("last_tick_utc") or hub_meta.get("last_tick_utc") or "").strip()
    last_tick_age_s = _compute_age_seconds(last_tick_utc)

    world_state = collect_world_state_summary(repo_root) if ops_initialized else _empty_world_state_summary()

    return {
        "repo_name": repo_name,
        "repo_root": str(repo_root),
        "exists": True,
        "ops_initialized": ops_initialized,
        "status": status,
        "hub_status": str(hub_meta.get("status") or ("uninitialized" if not ops_initialized else autopilot_health.get("status") or "idle")),
        "active_waves": active_waves,
        "active_shifts": active_shifts,
        "active_shift_ids": active_shift_ids,
        "total_shifts": total_shifts,
        "open_prs": open_prs,
        "queued_prs": queued_prs,
        "pr_source": pr_source,
        "tick_count": tick_count,
        "tick_latency_ms": autopilot_health.get("tick_latency_ms"),
        "last_tick_utc": last_tick_utc,
        "last_tick_age_s": last_tick_age_s,
        "degraded_organ_alerts": alerts,
        "world_state": world_state,
    }


def collect_multi_repo_cockpit(
    workspace_roots: Sequence[Path | str] | None = None,
    *,
    hub_state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    include_prs: bool = False,
) -> dict[str, Any]:
    """Aggregate read-only swarm cockpit state across enrolled or explicit workspaces."""
    discovered, source = discover_cockpit_workspaces(
        workspace_roots,
        hub_state_path=hub_state_path,
        hub_dir=hub_dir,
    )
    repos = [
        _collect_workspace_status(repo_root, hub_meta, include_prs=include_prs)
        for repo_root, hub_meta in discovered
    ]

    healthy_repos = sum(1 for r in repos if r["status"] == "healthy")
    degraded_repos = sum(1 for r in repos if r["status"] != "healthy")
    latencies = [
        float(r["tick_latency_ms"])
        for r in repos
        if isinstance(r.get("tick_latency_ms"), (int, float))
        and not isinstance(r.get("tick_latency_ms"), bool)
        and math.isfinite(float(r["tick_latency_ms"]))
    ]
    ages = [
        float(r["last_tick_age_s"])
        for r in repos
        if isinstance(r.get("last_tick_age_s"), (int, float))
        and not isinstance(r.get("last_tick_age_s"), bool)
        and math.isfinite(float(r["last_tick_age_s"]))
    ]
    totals = {
        "enrolled_repos": len(repos),
        "healthy_repos": healthy_repos,
        "degraded_repos": degraded_repos,
        "active_waves": sum(_safe_nonneg_int(r.get("active_waves")) or 0 for r in repos),
        "active_shifts": sum(_safe_nonneg_int(r.get("active_shifts")) or 0 for r in repos),
        "open_prs": sum(_safe_nonneg_int(r.get("open_prs")) or 0 for r in repos),
        "queued_prs": sum(_safe_nonneg_int(r.get("queued_prs")) or 0 for r in repos),
        "degraded_organ_alerts": sum(len(r.get("degraded_organ_alerts") or []) for r in repos),
        "max_tick_latency_ms": max(latencies) if latencies else None,
        "max_tick_age_s": max(ages) if ages else None,
    }

    ws_observed = any(bool((r.get("world_state") or {}).get("observed")) for r in repos)
    rs_hits = 0
    rs_misses = 0
    rs_total = 0
    rs_observed = False
    seat_totals = {
        "total": 0,
        "active": 0,
        "available": 0,
        "degraded": 0,
        "offline": 0,
        "unknown": 0,
    }
    seats_observed = False
    native_running = 0
    python_running = 0
    hub_observed = False

    for r in repos:
        ws = r.get("world_state") or {}
        rs = ws.get("read_share") or {}
        if rs.get("observed"):
            rs_observed = True
        rs_hits += _safe_nonneg_int(rs.get("hits")) or 0
        rs_misses += _safe_nonneg_int(rs.get("misses")) or 0
        rs_total += _safe_nonneg_int(rs.get("total_requests")) or 0

        hs = ws.get("hdesk_seats") or {}
        if hs.get("observed"):
            seats_observed = True
        counts = hs.get("counts") or {}
        for key in seat_totals:
            seat_totals[key] += _safe_nonneg_int(counts.get(key)) or 0

        hr = ws.get("hub_runtime") or {}
        if hr.get("observed"):
            hub_observed = True
        if str((hr.get("native") or {}).get("state") or "").strip().lower() == "running":
            native_running += 1
        if str((hr.get("python") or {}).get("state") or "").strip().lower() == "running":
            python_running += 1

    rs_ratio = round(rs_hits / rs_total, 4) if rs_total > 0 else None
    rs_pct = round(rs_ratio * 100.0, 2) if rs_ratio is not None else None
    world_state_summary = {
        "observed": ws_observed,
        "read_share": {
            "observed": rs_observed,
            "hits": rs_hits,
            "misses": rs_misses,
            "total_requests": rs_total,
            "hit_rate_ratio": rs_ratio,
            "hit_rate_pct": rs_pct,
        },
        "hdesk_seats": {
            "observed": seats_observed,
            **seat_totals,
        },
        "hub_runtime": {
            "observed": hub_observed,
            "native_running": native_running,
            "python_running": python_running,
        },
    }

    return {
        "schema_version": MULTI_REPO_COCKPIT_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "discovery_source": source,
        "totals": totals,
        "world_state_summary": world_state_summary,
        "repos": repos,
    }


def render_multi_repo_cockpit_json(snapshot: Mapping[str, Any]) -> str:
    """Render a deterministic JSON string for a multi-repo cockpit snapshot."""
    return json.dumps(dict(snapshot), indent=2, sort_keys=True) + "\n"


def render_multi_repo_cockpit_plain(
    snapshot: Mapping[str, Any],
    *,
    verbose: bool = False,
    include_ids: bool = False,
) -> str:
    """Render a plain-English multi-repo fleet cockpit view.

    Default output (``verbose=False, include_ids=False``) excludes raw UUIDs,
    internal ID tokens, and local filesystem paths.
    """
    totals = snapshot.get("totals") or {}
    repos = snapshot.get("repos") or []
    show_details = bool(verbose or include_ids)

    lines: list[str] = [
        "Multi-Repo Swarm Cockpit",
        "-" * 60,
        (
            f"Fleet: {int(totals.get('enrolled_repos') or 0)} enrolled repo(s) "
            f"({int(totals.get('healthy_repos') or 0)} healthy, "
            f"{int(totals.get('degraded_repos') or 0)} degraded)"
        ),
        (
            f"Activity: {int(totals.get('active_waves') or 0)} active wave(s), "
            f"{int(totals.get('active_shifts') or 0)} active shift(s), "
            f"{int(totals.get('open_prs') or 0)} open PR(s), "
            f"{int(totals.get('queued_prs') or 0)} queued PR(s), "
            f"{int(totals.get('degraded_organ_alerts') or 0)} alert(s)"
        ),
    ]

    if show_details:
        lines.append(
            f"Source: {snapshot.get('discovery_source') or 'unknown'} | "
            f"Generated: {snapshot.get('generated_utc') or 'unknown'}"
        )

    lines.append("")
    if not repos:
        lines.append("No enrolled repositories discovered.")
        return "\n".join(lines) + "\n"

    for repo in repos:
        name = _sanitize_text(repo.get("repo_name") or "workspace") or "workspace"
        status = str(repo.get("status") or "unknown").upper()
        alerts = repo.get("degraded_organ_alerts") or []
        lines.append(
            f"[{status}] {name} — "
            f"waves: {int(repo.get('active_waves') or 0)}, "
            f"shifts: {int(repo.get('active_shifts') or 0)}, "
            f"open PRs: {int(repo.get('open_prs') or 0)}, "
            f"queued PRs: {int(repo.get('queued_prs') or 0)}, "
            f"alerts: {len(alerts)}"
        )

        if show_details:
            path_text = str(repo.get("repo_root") or "")
            if path_text:
                lines.append(f"  path: {path_text}")
            shift_ids = [str(s) for s in (repo.get("active_shift_ids") or []) if str(s).strip()]
            if shift_ids:
                lines.append(f"  shift_ids: {', '.join(shift_ids)}")
            lines.append(
                f"  ops_initialized: {bool(repo.get('ops_initialized'))}, "
                f"hub_status: {repo.get('hub_status') or 'unknown'}, "
                f"ticks: {int(repo.get('tick_count') or 0)}"
            )

        for alert in alerts:
            organ = _sanitize_text(alert.get("organ") or "organ") or "organ"
            summary = _sanitize_text(alert.get("summary") or "reported an issue")
            if show_details:
                detail = str(alert.get("detail") or summary)
                lines.append(f"  ! [{organ}] {detail}")
            else:
                lines.append(f"  ! {organ}: {summary}")

    return "\n".join(lines) + "\n"


_SLUG_NON_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _repo_slug(repo_root: Path, hub_meta: Mapping[str, Any] | None = None) -> str:
    """Return a stable, sanitized slug for a repository."""
    if isinstance(hub_meta, Mapping):
        for key in ("repo_slug", "slug"):
            raw = str(hub_meta.get(key) or "").strip()
            if raw:
                cleaned = _SLUG_NON_SAFE_RE.sub("-", raw).strip("-._")
                if cleaned:
                    return cleaned
    fallback = str(repo_root.name or repo_root).strip()
    cleaned = _SLUG_NON_SAFE_RE.sub("-", fallback).strip("-._")
    return cleaned or "workspace"


def poll_multi_repo_events(
    workspace_roots: Sequence[Path | str] | None = None,
    *,
    hub_state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    include_prs: bool = False,
    since_seq: int = 0,
) -> dict[str, Any]:
    """Poll each discovered workspace independently and emit isolated SSE event dicts."""
    discovered, source = discover_cockpit_workspaces(
        workspace_roots,
        hub_state_path=hub_state_path,
        hub_dir=hub_dir,
    )
    start_seq = max(0, int(since_seq or 0))
    seq = start_seq
    events: list[dict[str, Any]] = []

    for repo_root, hub_meta in discovered:
        seq += 1
        slug = _repo_slug(repo_root, hub_meta)
        ts = _utc_now_iso()
        try:
            ws = _collect_workspace_status(repo_root, hub_meta, include_prs=include_prs)
        except Exception as exc:  # noqa: BLE001 - isolate failing repo from healthy repos
            err_msg = f"{exc.__class__.__name__}: {exc}"
            events.append(
                {
                    "repo_slug": slug,
                    "seq": seq,
                    "event": "repo_degraded",
                    "category": "repo_degraded",
                    "timestamp_utc": ts,
                    "status": "degraded",
                    "error": err_msg,
                    "degraded_organ_alerts": [
                        _make_alert("workspace", err_msg, severity="critical", detail=err_msg)
                    ],
                }
            )
            continue

        status = str(ws.get("status") or "degraded")
        if status != "healthy":
            alerts = list(ws.get("degraded_organ_alerts") or [])
            err_msg = (
                str(alerts[0].get("summary") or "workspace degraded")
                if alerts and isinstance(alerts[0], Mapping)
                else f"workspace status is {status}"
            )
            events.append(
                {
                    "repo_slug": slug,
                    "seq": seq,
                    "event": "repo_degraded",
                    "category": "repo_degraded",
                    "timestamp_utc": ts,
                    "status": status,
                    "error": err_msg,
                    "degraded_organ_alerts": alerts,
                    "active_waves": int(ws.get("active_waves") or 0),
                    "active_shifts": int(ws.get("active_shifts") or 0),
                    "open_prs": int(ws.get("open_prs") or 0),
                    "queued_prs": int(ws.get("queued_prs") or 0),
                }
            )
        else:
            events.append(
                {
                    "repo_slug": slug,
                    "seq": seq,
                    "event": "repo_update",
                    "category": "repo_update",
                    "timestamp_utc": ts,
                    "status": "healthy",
                    "active_waves": int(ws.get("active_waves") or 0),
                    "active_shifts": int(ws.get("active_shifts") or 0),
                    "open_prs": int(ws.get("open_prs") or 0),
                    "queued_prs": int(ws.get("queued_prs") or 0),
                }
            )

    return {
        "schema_version": MULTI_REPO_SSE_SCHEMA_VERSION,
        "generated_utc": _utc_now_iso(),
        "discovery_source": source,
        "since_seq": start_seq,
        "latest_seq": seq,
        "events": events,
    }


class MultiRepoSSEMultiplexer:
    """Per-repo isolated SSE event multiplexer."""

    def __init__(
        self,
        workspace_roots: Sequence[Path | str] | None = None,
        *,
        hub_state_path: Path | str | None = None,
        hub_dir: Path | str | None = None,
        include_prs: bool = False,
    ) -> None:
        self.workspace_roots = list(workspace_roots) if workspace_roots is not None else None
        self.hub_state_path = hub_state_path
        self.hub_dir = hub_dir
        self.include_prs = include_prs
        self._seq = 0

    def poll(self, *, since_seq: int | None = None) -> dict[str, Any]:
        cursor = self._seq if since_seq is None else max(0, int(since_seq))
        batch = poll_multi_repo_events(
            self.workspace_roots,
            hub_state_path=self.hub_state_path,
            hub_dir=self.hub_dir,
            include_prs=self.include_prs,
            since_seq=cursor,
        )
        self._seq = max(self._seq, int(batch.get("latest_seq") or cursor))
        return batch

    @staticmethod
    def format_sse_frame(event_id: int | str, event_name: str, payload: Any) -> bytes:
        safe_event = str(event_name or "message").replace("\r", "").replace("\n", "")
        safe_id = str(event_id).replace("\r", "").replace("\n", "")
        data_json = json.dumps(payload, separators=(",", ":"), default=str)
        frame = f"id: {safe_id}\nevent: {safe_event}\ndata: {data_json}\n\n"
        return frame.encode("utf-8")

    def iter_sse_frames(
        self,
        *,
        since_seq: int = 0,
        once: bool = False,
        max_events: int | None = None,
        poll_interval_ms: int = 100,
    ) -> Iterator[bytes]:
        cursor = max(0, int(since_seq or 0))
        emitted = 0
        interval_s = max(10, int(poll_interval_ms)) / 1000.0
        while True:
            batch = self.poll(since_seq=cursor)
            events = batch.get("events") or []
            latest_seq = int(batch.get("latest_seq") or cursor)
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                ev_seq = int(ev.get("seq") or latest_seq)
                ev_name = str(ev.get("event") or ev.get("category") or "message")
                yield self.format_sse_frame(ev_seq, ev_name, ev)
                emitted += 1
                cursor = max(cursor, ev_seq)
                if max_events is not None and emitted >= max_events:
                    return
            cursor = max(cursor, latest_seq)
            if once:
                return
            if max_events is not None and emitted >= max_events:
                return
            time.sleep(interval_s)


def iter_multi_repo_sse_frames(
    workspace_roots: Sequence[Path | str] | None = None,
    *,
    hub_state_path: Path | str | None = None,
    hub_dir: Path | str | None = None,
    include_prs: bool = False,
    since_seq: int = 0,
    once: bool = False,
    max_events: int | None = None,
    poll_interval_ms: int = 100,
) -> Iterator[bytes]:
    """Convenience wrapper around :class:`MultiRepoSSEMultiplexer.iter_sse_frames`."""
    mux = MultiRepoSSEMultiplexer(
        workspace_roots=workspace_roots,
        hub_state_path=hub_state_path,
        hub_dir=hub_dir,
        include_prs=include_prs,
    )
    yield from mux.iter_sse_frames(
        since_seq=since_seq,
        once=once,
        max_events=max_events,
        poll_interval_ms=poll_interval_ms,
    )
