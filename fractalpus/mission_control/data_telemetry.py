"""Telemetry, ROI, backlog, seat-health, and hub runtime collectors."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .data_helpers import (
    _prefer_local_ops_dir,
    _read_installed_version,
    _read_json_safe,
    _read_jsonl_tail_safe,
    _resolve_repo_root,
    _safe_finite_float,
    _safe_nonneg_int,
)


def collect_backlog_runway(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, $0 local Backlog Runway summary from ``.ops/`` caches."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    audit = _read_json_safe(ops_dir / "board_audit_cache.json")
    mega_epics = _read_json_safe(ops_dir / "mega_epics_cache.json")
    backlog = _read_json_safe(ops_dir / "integration_backlog.json")

    observed = False
    total_findings = 0
    stale_in_progress = 0
    starved_epics = 0
    updated_utc = ""
    mega_epics_tracked = 0
    queued_items = 0

    if isinstance(audit, dict):
        observed = True
        total_findings = _safe_nonneg_int(audit.get("total_findings"))
        stale_in_progress = _safe_nonneg_int(audit.get("stale_in_progress"))
        starved_epics = _safe_nonneg_int(audit.get("starved_mega_epics"))
        updated_utc = str(audit.get("generated_at") or "")

    if isinstance(mega_epics, dict):
        observed = True
        epics_val = mega_epics.get("epics") or mega_epics.get("mega_epics") or mega_epics.get("items")
        if isinstance(epics_val, (list, dict)):
            mega_epics_tracked = len(epics_val)
    elif isinstance(mega_epics, list):
        observed = True
        mega_epics_tracked = len(mega_epics)

    if isinstance(backlog, dict):
        observed = True
        items_val = backlog.get("items") or backlog.get("entries") or backlog.get("backlog")
        if isinstance(items_val, (list, dict)):
            queued_items = len(items_val)
    elif isinstance(backlog, list):
        observed = True
        queued_items = len(backlog)

    total_items = max(total_findings, queued_items)
    if not observed:
        status = "not_observed"
        summary = "No local backlog cache recorded yet."
    elif stale_in_progress > 0 or starved_epics > 0:
        status = "needs_attention"
        parts: list[str] = []
        if starved_epics > 0:
            parts.append(f"{starved_epics} goal area(s) need more ready work")
        if stale_in_progress > 0:
            parts.append(f"{stale_in_progress} stalled active item(s)")
        summary = "Needs attention: " + ", ".join(parts) + "."
    elif total_items > 0 or mega_epics_tracked > 0:
        status = "healthy"
        details: list[str] = []
        if mega_epics_tracked > 0:
            details.append(f"{mega_epics_tracked} active goal area(s)")
        if total_items > 0:
            details.append(f"{total_items} tracked item(s)")
        summary = "Healthy runway: " + ", ".join(details) + "."
    else:
        status = "empty"
        summary = "Backlog is clear with no pending items recorded."

    return {
        "observed": observed,
        "status": status,
        "summary": summary,
        "total_items": total_items,
        "stale_in_progress": stale_in_progress,
        "starved_epics": starved_epics,
        "mega_epics_tracked": mega_epics_tracked,
        "updated_utc": updated_utc,
    }


def collect_release_train_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, $0 local Release Train summary without exposing paths."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    rt = _read_json_safe(ops_dir / "release_train_subsystem_state.json")
    act = _read_json_safe(ops_dir / "live_release_activation_receipt.json")

    observed = False
    current_version = ""
    last_released_version = ""
    enabled: bool | None = None
    raw_status = ""
    skip_reason = ""
    updated_utc = ""

    if isinstance(act, dict):
        observed = True
        current_version = str(act.get("activated_version") or "").strip()
        updated_utc = str(act.get("activated_utc") or "").strip()

    if isinstance(rt, dict):
        observed = True
        last_released_version = str(rt.get("last_released_version") or "").strip()
        if not current_version:
            current_version = last_released_version
        if "enabled" in rt:
            enabled = bool(rt.get("enabled"))
        raw_status = str(rt.get("status") or "").strip().lower()
        skip_reason = str(rt.get("skip_reason") or "").strip().lower()
        if rt.get("updated_utc"):
            updated_utc = str(rt["updated_utc"]).strip()

    if not current_version:
        current_version = _read_installed_version()

    if not observed:
        train_status = "unknown"
        if current_version:
            summary = f"Version {current_version} installed; no release train state recorded yet."
        else:
            summary = "No release train state recorded yet."
    elif enabled is False or skip_reason == "disabled":
        train_status = "paused"
        ver_part = f"Version {current_version} live" if current_version else "Release installed"
        last_part = (
            f" (last automated cut {last_released_version})"
            if last_released_version and last_released_version != current_version
            else ""
        )
        summary = f"{ver_part}{last_part}; automated release train is paused."
    elif raw_status in {"ok", "published", "ready", "idle", "completed"}:
        train_status = "ready"
        ver_part = f"Version {current_version} live" if current_version else "Release train ready"
        summary = f"{ver_part}; release train is ready."
    elif raw_status in {"running", "active", "cutting"}:
        train_status = "active"
        ver_part = f"Version {current_version}" if current_version else "Release"
        summary = f"{ver_part} live; release train is cutting a new version."
    else:
        train_status = raw_status or "unknown"
        ver_part = f"Version {current_version} live" if current_version else "Release state observed"
        summary = f"{ver_part}; release train status is {train_status}."

    return {
        "observed": observed,
        "current_version": current_version,
        "last_released_version": last_released_version,
        "train_status": train_status,
        "enabled": enabled,
        "summary": summary,
        "updated_utc": updated_utc,
    }


def collect_autopilot_health(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, $0 local Autopilot Tick Health summary."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    state = _read_json_safe(ops_dir / "autopilot_daemon.json")

    if not isinstance(state, dict):
        return {
            "observed": False,
            "status": "idle",
            "tick_latency_ms": None,
            "tick_count": 0,
            "last_tick_utc": "",
            "can_spawn": None,
            "error_count": 0,
            "active_subsystems_count": 0,
            "summary": "Idle (autopilot has not reported a heartbeat yet).",
        }

    raw_status = str(state.get("status") or "unknown").strip().lower()
    raw_latency = state.get("tick_latency_ms")
    if raw_latency is None:
        raw_latency = state.get("duration_ms")
    if raw_latency is None and isinstance(state.get("tick_cells"), dict):
        raw_latency = state["tick_cells"].get("elapsed_ms")

    tick_latency_ms: float | None = None
    latency_num = _safe_finite_float(raw_latency)
    if latency_num is not None and latency_num >= 0:
        tick_latency_ms = round(latency_num, 1)

    tick_count_raw = state.get("tick_count")
    tick_count = tick_count_raw if isinstance(tick_count_raw, int) and not isinstance(tick_count_raw, bool) and tick_count_raw >= 0 else 0
    last_tick_utc = str(state.get("last_tick_utc") or "").strip()
    errors_raw = state.get("last_errors")
    error_count = len(errors_raw) if isinstance(errors_raw, list) else 0
    subsystems_raw = state.get("active_subsystems")
    active_subsystems_count = len(subsystems_raw) if isinstance(subsystems_raw, list) else 0
    bp = state.get("backpressure")
    can_spawn = bool(bp["can_spawn"]) if isinstance(bp, dict) and "can_spawn" in bp else None

    if raw_status in {"healthy", "running", "ok"}:
        display_status = "Healthy"
    elif raw_status == "degraded":
        display_status = "Degraded"
    elif raw_status in {"idle", "stopped", "paused"}:
        display_status = raw_status.capitalize()
    else:
        display_status = raw_status.replace("_", " ").capitalize() or "Unknown"

    if tick_latency_ms is not None:
        latency_str = f"{tick_latency_ms:,.0f} ms tick" if tick_latency_ms >= 10 else f"{tick_latency_ms:.1f} ms tick"
        if error_count > 0:
            err_word = "warning" if error_count == 1 else "warnings"
            summary = f"{display_status} ({latency_str}, {error_count} recent {err_word})"
        else:
            summary = f"{display_status} ({latency_str})"
    elif error_count > 0:
        err_word = "warning" if error_count == 1 else "warnings"
        summary = f"{display_status} ({error_count} recent {err_word})"
    else:
        summary = f"{display_status}"

    return {
        "observed": True,
        "status": raw_status,
        "tick_latency_ms": tick_latency_ms,
        "tick_count": tick_count,
        "last_tick_utc": last_tick_utc,
        "can_spawn": can_spawn,
        "error_count": error_count,
        "active_subsystems_count": active_subsystems_count,
        "summary": summary,
    }


def collect_cost_savings_roi(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect a fast, bounded-read $0 local Cost & Savings ROI summary."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)

    local_zero_cost_runs = 0
    fast_triage_runs = 0
    deep_reasoning_runs = 0
    realized_spend_usd = 0.0
    cache_savings_usd = 0.0
    observed = False
    truncated = False

    def _add_money(row: dict[str, Any]) -> None:
        nonlocal realized_spend_usd, cache_savings_usd
        spend = row.get("cost_usd")
        if spend is None:
            spend = row.get("cost_usd_est")
        if spend is None:
            spend = row.get("spend_usd")
        spend_num = _safe_finite_float(spend)
        if spend_num is not None:
            realized_spend_usd += spend_num
        saved_num = _safe_finite_float(row.get("cache_savings_usd"))
        if saved_num is not None:
            cache_savings_usd += saved_num

    # 1. Local zero-cost capability ledger (skip paired 'invoked' rows to avoid double-counting)
    cap_path = ops_dir / "capability_ledger.jsonl"
    if cap_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(cap_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            for row in rows:
                state_val = str(row.get("state") or "").strip().lower()
                if state_val == "invoked":
                    continue
                kind_val = str(row.get("kind") or "").strip().lower()
                if kind_val in {"native_blood", "smartscript", "local", "zero_cost"}:
                    local_zero_cost_runs += 1
                    _add_money(row)

    # 2. SmartScript execution receipts ($0 local automation)
    ss_path = ops_dir / "smartscripts" / "exec_receipts.jsonl"
    if ss_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(ss_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            local_zero_cost_runs += len(rows)
            for row in rows:
                _add_money(row)

    # 3. Fast triage receipts
    jev_path = ops_dir / "jev_receipts.jsonl"
    if jev_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(jev_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            fast_triage_runs += len(rows)
            for row in rows:
                _add_money(row)

    # 4. Deep reasoning receipts
    or_path = ops_dir / "openrouter" / "receipts.jsonl"
    if or_path.is_file():
        rows, was_cut = _read_jsonl_tail_safe(or_path)
        truncated = truncated or was_cut
        if rows:
            observed = True
            deep_reasoning_runs += len(rows)
            for row in rows:
                _add_money(row)

    total_runs = local_zero_cost_runs + fast_triage_runs + deep_reasoning_runs
    realized_spend_usd = round(realized_spend_usd, 4)
    cache_savings_usd = round(cache_savings_usd, 4)
    window_label = "recent window" if truncated else "all recorded"

    if not observed or total_runs == 0:
        summary = "No cost receipts recorded yet (local checks run at $0)."
    else:
        local_pct = round((local_zero_cost_runs / total_runs) * 100)
        summary = (
            f"{local_zero_cost_runs} zero-cost local run(s) ({local_pct}% of {total_runs} {window_label}); "
            f"${realized_spend_usd:.4f} spent, ${cache_savings_usd:.4f} saved via caching."
        )

    return {
        "observed": observed,
        "local_zero_cost_runs": local_zero_cost_runs,
        "fast_triage_runs": fast_triage_runs,
        "deep_reasoning_runs": deep_reasoning_runs,
        "total_runs": total_runs,
        "realized_spend_usd": realized_spend_usd,
        "cache_savings_usd": cache_savings_usd,
        "window_label": window_label,
        "summary": summary,
    }


def _summarize_active_waves(swarm: dict[str, Any]) -> dict[str, Any]:
    """Convert raw swarm hierarchy into plain-English wave counts (zero IDs/slots)."""
    counts = swarm.get("counts") or {}
    total_agents = int(swarm.get("total_agents") or 0)
    observed = bool(swarm.get("observed"))
    coordinators = int(counts.get("L0", 0)) + int(counts.get("L1", 0)) + int(counts.get("L2", 0))
    builders = int(counts.get("L3", 0))

    active_count = 0
    for lvl in ("L0", "L1", "L2", "L3"):
        for node in (swarm.get("hierarchy") or {}).get(lvl) or []:
            st = str(node.get("status") or "").strip().lower()
            if st in {"active", "running", "in_progress"}:
                active_count += 1

    if not observed:
        summary = "No active work waves recorded locally."
    elif total_agents == 0:
        summary = "Quiet: no active work waves right now."
    else:
        active_note = f"{active_count} actively running" if active_count > 0 else "registered"
        summary = (
            f"{total_agents} active session(s) ({active_note}): "
            f"{coordinators} coordinator(s), {builders} builder lane(s)."
        )

    return {
        "observed": observed,
        "total_sessions": total_agents,
        "active_running": active_count,
        "coordinators": coordinators,
        "builder_lanes": builders,
        "summary": summary,
    }


def _discover_read_share_candidates(ops_dir: Path) -> list[tuple[str, Path]]:
    """Discover read-share telemetry JSON files dynamically under ``ops_dir``."""
    found: list[tuple[str, Path]] = []
    seen: set[Path] = set()
    for subdir in ("", "metrics", "cache"):
        base = ops_dir / subdir if subdir else ops_dir
        if not base.is_dir():
            continue
        try:
            matches = sorted(base.glob("*read_share*.json"))
        except OSError:
            continue
        for path in matches:
            if not path.is_file() or path in seen:
                continue
            seen.add(path)
            rel = f"{subdir}/{path.name}" if subdir else path.name
            found.append((rel, path))
    return found


def collect_read_share_metrics(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect read-share cache hit/miss metrics from ``.ops/`` without fabricating hits."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    for rel, candidate in _discover_read_share_candidates(ops_dir):
        data = _read_json_safe(candidate)
        if not isinstance(data, dict):
            continue
        raw_hits = data.get("hits") if data.get("hits") is not None else data.get("cache_hits")
        raw_misses = data.get("misses") if data.get("misses") is not None else data.get("cache_misses")
        raw_total = data.get("total_requests") if data.get("total_requests") is not None else data.get("total")
        hits = _safe_nonneg_int(raw_hits, 0)
        misses = _safe_nonneg_int(raw_misses, 0)
        total = _safe_nonneg_int(raw_total, hits + misses) if raw_total is not None else (hits + misses)
        total = max(total, hits + misses)
        if total > 0:
            ratio = round(hits / total, 4)
            pct = round((hits / total) * 100.0, 2)
        else:
            ratio = None
            pct = None
        return {
            "observed": True,
            "status": "active",
            "hits": hits,
            "misses": misses,
            "total_requests": total,
            "hit_rate_ratio": ratio,
            "hit_rate_pct": pct,
            "source": f".ops/{rel}",
        }
    return {
        "observed": False,
        "status": "unavailable",
        "hits": 0,
        "misses": 0,
        "total_requests": 0,
        "hit_rate_ratio": None,
        "hit_rate_pct": None,
        "source": "",
    }


def _normalize_seat_health_status(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    if text in {"active", "running", "busy", "in_use", "leased", "healthy", "online"}:
        return "active"
    if text in {"available", "idle", "free", "ready", "standby"}:
        return "available"
    if text in {"degraded", "warning", "unhealthy", "stale", "tier_b_paused", "paused"}:
        return "degraded"
    if text in {"offline", "stopped", "down", "dead", "disconnected", "error"}:
        return "offline"
    return "unknown"


def _extract_seat_entries(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("seats", "leases", "items", "entries", "nodes"):
            val = data.get(key)
            if isinstance(val, list):
                return [item for item in val if isinstance(item, dict)]
            if isinstance(val, dict):
                return [
                    {"seat_id": k, **v}
                    for k, v in val.items()
                    if isinstance(v, dict)
                ]
        return [data]
    return []


def collect_hdesk_seat_health(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect multi-HDesk seat health records from ``.ops/``."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    seats: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    sources: list[str] = []

    def _ingest(path: Path, source_label: str) -> None:
        data = _read_json_safe(path)
        if data is None:
            return
        entries = _extract_seat_entries(data)
        if not entries:
            return
        added_any = False
        for entry in entries:
            seat_id = str(
                entry.get("seat_id")
                or entry.get("id")
                or entry.get("lease_id")
                or entry.get("hdesk_name")
                or entry.get("seat_name")
                or path.stem
            ).strip()
            if not seat_id or seat_id in seen_ids:
                continue
            seen_ids.add(seat_id)
            raw_health = (
                entry.get("health_status")
                or entry.get("health")
                or entry.get("status")
                or entry.get("state")
            )
            if entry.get("tier_b_paused") or entry.get("paused_for_tier_b"):
                health_status = "degraded"
            else:
                health_status = _normalize_seat_health_status(raw_health)
            seats.append(
                {
                    "seat_id": seat_id,
                    "seat_name": str(
                        entry.get("seat_name")
                        or entry.get("hdesk_name")
                        or entry.get("name")
                        or seat_id
                    ),
                    "health_status": health_status,
                    "owner": str(entry.get("owner") or entry.get("holder") or entry.get("agent") or ""),
                    "last_heartbeat_utc": str(
                        entry.get("last_heartbeat_utc")
                        or entry.get("heartbeat_utc")
                        or entry.get("updated_utc")
                        or ""
                    ),
                    "source": source_label,
                }
            )
            added_any = True
        if added_any:
            sources.append(source_label)

    for rel in ("hdesk/seats.json", "hdesk_seats.json", "multi_hdesk_seats.json"):
        _ingest(ops_dir / rel, f".ops/{rel}")

    for dir_rel in ("hdesk/seats", "ghost_hands/leases"):
        target_dir = ops_dir / dir_rel
        if not target_dir.is_dir():
            continue
        try:
            json_files = sorted(p for p in target_dir.glob("*.json") if p.is_file())[:64]
        except OSError:
            continue
        for json_file in json_files:
            _ingest(json_file, f".ops/{dir_rel}/{json_file.name}")

    counts = {
        "total": len(seats),
        "active": 0,
        "available": 0,
        "degraded": 0,
        "offline": 0,
        "unknown": 0,
    }
    for seat in seats:
        key = seat["health_status"]
        if key in counts:
            counts[key] += 1
        else:
            counts["unknown"] += 1

    if not seats:
        status = "empty"
    elif counts["degraded"] > 0 or counts["offline"] > 0:
        status = "degraded"
    else:
        status = "active"

    return {
        "observed": bool(seats) or bool(sources),
        "status": status,
        "counts": counts,
        "seats": seats,
        "sources": sorted(set(sources)),
    }


def _read_pid_file(path: Path) -> int | None:
    try:
        if not path.is_file() or path.stat().st_size > 1024:
            return None
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not raw:
        return None
    first = raw.splitlines()[0].strip()
    if first.isdigit():
        pid = int(first)
        return pid if pid > 0 else None
    return None


def _probe_hub_flavor(
    ops_dir: Path,
    runtime: str,
    candidates: tuple[str, ...],
) -> dict[str, Any]:
    for rel in candidates:
        path = ops_dir / rel
        if not path.is_file():
            continue
        if rel.endswith(".pid"):
            pid = _read_pid_file(path)
            return {
                "runtime": runtime,
                "observed": True,
                "pid": pid,
                "state": "running" if pid is not None else "unknown",
                "rss_bytes": None,
                "rss_mb": None,
                "source": f".ops/{rel}",
            }
        data = _read_json_safe(path)
        if not isinstance(data, dict):
            continue
        raw_pid = data.get("pid")
        pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
        raw_state = str(data.get("state") or data.get("status") or "").strip().lower()
        if raw_state in {"running", "active", "online", "healthy", "up"}:
            state = "running"
        elif raw_state in {"stopped", "offline", "exited", "dead"}:
            state = "stopped"
        elif raw_state in {"not_running", "idle", "inactive"}:
            state = "not_running"
        elif pid is not None:
            state = "running"
        else:
            state = "unknown"
        raw_rss = data.get("rss_bytes")
        rss_bytes: int | None = None
        if isinstance(raw_rss, int) and not isinstance(raw_rss, bool) and raw_rss >= 0:
            rss_bytes = raw_rss
        rss_mb_raw = _safe_finite_float(data.get("rss_mb"))
        if rss_mb_raw is not None and rss_mb_raw >= 0:
            rss_mb: float | None = round(rss_mb_raw, 2)
        elif rss_bytes is not None:
            rss_mb = round(rss_bytes / (1024 * 1024), 2)
        else:
            rss_mb = None
        return {
            "runtime": runtime,
            "observed": True,
            "pid": pid,
            "state": state,
            "rss_bytes": rss_bytes,
            "rss_mb": rss_mb,
            "source": f".ops/{rel}",
        }
    return {
        "runtime": runtime,
        "observed": False,
        "pid": None,
        "state": "not_running",
        "rss_bytes": None,
        "rss_mb": None,
        "source": "",
    }


def collect_hub_runtime_status(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect native and Python autopilot hub runtime status from ``.ops/``."""
    root = _resolve_repo_root(repo_root)
    ops_dir = _prefer_local_ops_dir(root)
    native = _probe_hub_flavor(
        ops_dir,
        "native",
        (
            "native_hub.json",
            "hub_native.json",
            "autopilot_hub_native.json",
            "native_hub.pid",
        ),
    )
    python = _probe_hub_flavor(
        ops_dir,
        "python",
        (
            "autopilot_hub.json",
            "python_hub.json",
            "hub_python.json",
            "autopilot_daemon.json",
            "autopilot_hub.pid",
        ),
    )
    if native["state"] == "running":
        preferred = "native"
    elif python["state"] == "running":
        preferred = "python"
    elif native["observed"]:
        preferred = "native"
    elif python["observed"]:
        preferred = "python"
    else:
        preferred = "none"
    return {
        "observed": bool(native["observed"] or python["observed"]),
        "native": native,
        "python": python,
        "preferred_runtime": preferred,
    }


def collect_world_state_summary(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Collect unified read-only world-state telemetry summary."""
    root = _resolve_repo_root(repo_root)
    read_share = collect_read_share_metrics(root)
    hdesk_seats = collect_hdesk_seat_health(root)
    hub_runtime = collect_hub_runtime_status(root)
    return {
        "observed": bool(read_share["observed"] or hdesk_seats["observed"] or hub_runtime["observed"]),
        "read_share": read_share,
        "hdesk_seats": hdesk_seats,
        "hub_runtime": hub_runtime,
    }
