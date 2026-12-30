# wiring-exempt: reason=Dedicated read-only <100ms operator CLI scorecard dashboard (issue #4882); intentionally invoked on-demand via CLI cell expiry=2027-06-30
"""Fast, pure-stdlib 4-System Compounding Scorecard & RSI Velocity aggregator.

Designed to stay well under 100ms on hot paths:
- Pure Python standard library only (zero heavy imports, zero subprocesses).
- Tail-reads large JSONL ledgers (default 256 KiB) so multi-MB files parse quickly.
- Truthful telemetry: missing/empty ledgers report exact 0 / 0.0 counts with
  ``sample_count: 0`` and ``source_path`` instead of fabricated numbers.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
DEFAULT_TAIL_BYTES = 262_144
_DEGRADED_TTL_HOURS = 24.0
_RECENT_GRADUATION_DAYS = 7.0
_MIN_ROUTING_SAMPLES_FOR_TREND = 4


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            ts = float(value)
            # Treat millisecond epoch values cleanly.
            if ts > 1e12:
                ts /= 1000.0
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _extract_entry_ts(entry: Mapping[str, Any]) -> datetime | None:
    for key in ("utc", "ts", "timestamp", "created_at", "recorded_at", "at"):
        if key in entry:
            dt = _parse_timestamp(entry.get(key))
            if dt is not None:
                return dt
    return None


def _extract_float(entry: Mapping[str, Any], keys: tuple[str, ...]) -> float | None:
    for key in keys:
        if key in entry and entry[key] is not None:
            val = entry[key]
            if isinstance(val, bool):
                continue
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _extract_bool(entry: Mapping[str, Any], keys: tuple[str, ...]) -> bool | None:
    for key in keys:
        if key in entry and entry[key] is not None:
            val = entry[key]
            if isinstance(val, bool):
                return val
            if isinstance(val, (int, float)):
                return bool(val)
            if isinstance(val, str):
                low = val.strip().lower()
                if low in ("1", "true", "yes", "ok", "pass", "passed", "success", "succeeded"):
                    return True
                if low in ("0", "false", "no", "fail", "failed", "error", "err"):
                    return False
    return None


def _read_jsonl_tail(path: Path, tail_bytes: int = DEFAULT_TAIL_BYTES) -> list[dict[str, Any]]:
    """Read JSONL records from the tail of ``path``.

    When the file exceeds ``tail_bytes``, seek to ``size - tail_bytes`` and skip
    the potentially truncated first line.
    """
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        if size == 0:
            return []
        with path.open("rb") as fh:
            if tail_bytes > 0 and size > tail_bytes:
                fh.seek(size - tail_bytes)
                raw = fh.read()
                newline_idx = raw.find(b"\n")
                if newline_idx == -1:
                    return []
                raw = raw[newline_idx + 1 :]
            else:
                raw = fh.read()
    except OSError:
        return []

    records: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def _read_json_file(path: Path) -> Any:
    if not path.is_file():
        return None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return None


def _rel_path(path: Path, repo_root: Path) -> str:
    try:
        return path.relative_to(repo_root).as_posix()
    except ValueError:
        return path.as_posix()


def _classify_system(entry: Mapping[str, Any], default: str | None = None) -> str | None:
    """Classify a telemetry record into one of the 4 systems via clean tokens."""
    parts: list[str] = []
    for key in (
        "system",
        "tier",
        "lane",
        "engine",
        "source",
        "router",
        "role",
        "organ",
        "handler",
        "model",
        "model_tier",
        "backend",
        "kind",
    ):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip().lower())
    haystack = " ".join(parts)
    if not haystack:
        return default
    if "native_blood" in haystack or "blood" in haystack or "s0" in haystack:
        return "s0_blood"
    if "jev" in haystack or "system1" in haystack or "system-1" in haystack or "s1" in haystack:
        return "s1_jev"
    if "deepseek" in haystack or "floor" in haystack or "fast_floor" in haystack or "fast-floor" in haystack:
        return "s2_deepseek_floor"
    if "swarm" in haystack or "l3" in haystack or "worker" in haystack:
        return "s2_swarm"
    return default


def _compute_four_system_share(
    repo_root: Path,
    tail_bytes: int,
    routing_records: list[dict[str, Any]],
) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    cap_path = ops_dir / "capability_ledger.jsonl"
    jev_path = ops_dir / "jev_receipts.jsonl"
    tier_path = ops_dir / "tier_outcomes.jsonl"
    routing_path = ops_dir / "routing_ledger.jsonl"

    cap_records = _read_jsonl_tail(cap_path, tail_bytes)
    jev_records = _read_jsonl_tail(jev_path, tail_bytes)
    tier_records = _read_jsonl_tail(tier_path, tail_bytes)

    counts = {
        "s0_blood": 0,
        "s1_jev": 0,
        "s2_deepseek_floor": 0,
        "s2_swarm": 0,
    }
    samples = {
        "s0_blood": 0,
        "s1_jev": 0,
        "s2_deepseek_floor": 0,
        "s2_swarm": 0,
    }

    for rec in cap_records:
        bucket = _classify_system(rec, default="s0_blood")
        if bucket in counts:
            counts[bucket] += 1
            samples[bucket] += 1

    for rec in jev_records:
        bucket = _classify_system(rec, default="s1_jev")
        if bucket in counts:
            counts[bucket] += 1
            samples[bucket] += 1

    for rec in tier_records:
        bucket = _classify_system(rec, default="s2_swarm")
        if bucket in counts:
            counts[bucket] += 1
            samples[bucket] += 1

    for rec in routing_records:
        bucket = _classify_system(rec, default=None)
        if bucket in counts:
            counts[bucket] += 1
            samples[bucket] += 1

    total = sum(counts.values())

    def _pct(count: int) -> float:
        if total <= 0:
            return 0.0
        return round((count / total) * 100.0, 2)

    systems = {
        "s0_blood": {
            "label": "S0 Blood",
            "count": counts["s0_blood"],
            "share_pct": _pct(counts["s0_blood"]),
            "sample_count": samples["s0_blood"],
            "source_path": _rel_path(cap_path, repo_root),
        },
        "s1_jev": {
            "label": "S1 System-1",
            "count": counts["s1_jev"],
            "share_pct": _pct(counts["s1_jev"]),
            "sample_count": samples["s1_jev"],
            "source_path": _rel_path(jev_path, repo_root),
        },
        "s2_deepseek_floor": {
            "label": "S2 Fast-Floor",
            "count": counts["s2_deepseek_floor"],
            "share_pct": _pct(counts["s2_deepseek_floor"]),
            "sample_count": samples["s2_deepseek_floor"],
            "source_path": _rel_path(routing_path, repo_root),
        },
        "s2_swarm": {
            "label": "S2 Swarm",
            "count": counts["s2_swarm"],
            "share_pct": _pct(counts["s2_swarm"]),
            "sample_count": samples["s2_swarm"],
            "source_path": _rel_path(tier_path, repo_root),
        },
    }

    return {
        "total_events": total,
        "systems": systems,
        "source_paths": [
            _rel_path(cap_path, repo_root),
            _rel_path(jev_path, repo_root),
            _rel_path(tier_path, repo_root),
            _rel_path(routing_path, repo_root),
        ],
    }


def _compute_zero_rot(
    repo_root: Path,
    now: datetime,
    tail_bytes: int,
) -> dict[str, Any]:
    path = repo_root / ".ops" / "degraded_organs.jsonl"
    present = path.is_file()
    records = _read_jsonl_tail(path, tail_bytes)
    default_ttl = timedelta(hours=_DEGRADED_TTL_HOURS)

    active_count = 0
    expired_count = 0
    active_organs: list[str] = []

    for rec in records:
        if rec.get("resolved") is True or rec.get("active") is False:
            expired_count += 1
            continue

        entry_ts = _extract_entry_ts(rec)
        expires_ts: datetime | None = None
        for exp_key in ("expires_utc", "expiry_utc"):
            if exp_key in rec:
                expires_ts = _parse_timestamp(rec.get(exp_key))
                if expires_ts is not None:
                    break

        if expires_ts is None:
            ttl_sec = _extract_float(rec, ("ttl_seconds", "ttl_sec"))
            if entry_ts is not None and ttl_sec is not None:
                expires_ts = entry_ts + timedelta(seconds=ttl_sec)
            elif entry_ts is not None:
                expires_ts = entry_ts + default_ttl

        is_expired = (
            (expires_ts is not None and now >= expires_ts)
            or (expires_ts is None and entry_ts is not None and (now - entry_ts) >= default_ttl)
        )
        if is_expired:
            expired_count += 1
        else:
            active_count += 1
            organ_name = rec.get("organ") or rec.get("name") or rec.get("id")
            if isinstance(organ_name, str) and organ_name.strip():
                active_organs.append(organ_name.strip())

    return {
        "zero_rot": active_count == 0,
        "active_count": active_count,
        "expired_count": expired_count,
        "sample_count": len(records),
        "active_organs": sorted(set(active_organs)),
        "present": present,
        "source_path": _rel_path(path, repo_root),
    }


def _extract_organ_counts(obj: Mapping[str, Any]) -> tuple[int, int]:
    active_val = obj.get("active_count")
    total_val = obj.get("total_count")
    if isinstance(active_val, (int, float)) and isinstance(total_val, (int, float)):
        return int(active_val), int(total_val)

    organs = obj.get("organs")
    if isinstance(organs, list):
        total = len(organs)
        active = 0
        for item in organs:
            if isinstance(item, Mapping):
                status = str(item.get("status", "")).strip().lower()
                if item.get("active") is True or item.get("live") is True or status in ("active", "live", "ok", "healthy"):
                    active += 1
            elif isinstance(item, str) and item.strip():
                active += 1
        return active, total
    if isinstance(organs, Mapping):
        total = len(organs)
        active = 0
        for item in organs.values():
            if isinstance(item, bool):
                if item:
                    active += 1
            elif isinstance(item, Mapping):
                status = str(item.get("status", "")).strip().lower()
                if item.get("active") is True or item.get("live") is True or status in ("active", "live", "ok", "healthy"):
                    active += 1
            elif isinstance(item, str) and item.strip().lower() in ("active", "live", "ok", "healthy"):
                active += 1
        return active, total

    return 0, 0


def _compute_organ_activation(repo_root: Path, tail_bytes: int) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    json_path = ops_dir / "organ_activation_audit.json"
    jsonl_path = ops_dir / "organ_activation_audit.jsonl"
    history_path = ops_dir / "organ_activation_history.jsonl"

    json_obj = _read_json_file(json_path)
    history_records: list[dict[str, Any]] = []
    source_path = _rel_path(json_path, repo_root)

    if jsonl_path.is_file():
        history_records = _read_jsonl_tail(jsonl_path, tail_bytes)
        if not json_path.is_file():
            source_path = _rel_path(jsonl_path, repo_root)
    elif history_path.is_file():
        history_records = _read_jsonl_tail(history_path, tail_bytes)
        if not json_path.is_file():
            source_path = _rel_path(history_path, repo_root)

    present = isinstance(json_obj, Mapping) or bool(history_records)
    active_count = 0
    total_count = 0
    sample_count = 0

    if isinstance(json_obj, Mapping):
        active_count, total_count = _extract_organ_counts(json_obj)
        sample_count = 1
    elif history_records:
        active_count, total_count = _extract_organ_counts(history_records[-1])

    if history_records:
        sample_count = len(history_records)

    ratio = round(active_count / total_count, 4) if total_count > 0 else 0.0
    all_active_live = total_count > 0 and active_count >= total_count

    consecutive_full_streak = 0
    if history_records:
        for rec in reversed(history_records):
            rec_active, rec_total = _extract_organ_counts(rec)
            if rec_total > 0 and rec_active >= rec_total:
                consecutive_full_streak += 1
            else:
                break
    elif all_active_live:
        consecutive_full_streak = 1

    return {
        "active_count": active_count,
        "total_count": total_count,
        "ratio": ratio,
        "all_active_live": all_active_live,
        "consecutive_full_streak": consecutive_full_streak,
        "sample_count": sample_count,
        "present": present,
        "source_path": source_path,
    }


def _compute_smartscripts(
    repo_root: Path,
    now: datetime,
    tail_bytes: int,
) -> dict[str, Any]:
    ops_dir = repo_root / ".ops"
    ss_dir = repo_root / "smartscripts"
    ops_ss_dir = ops_dir / "smartscripts"
    grad_path = ops_dir / "smartscript_graduation.jsonl"
    depot_path = ops_dir / "smartscript_depot.jsonl"
    registry_path = ops_dir / "smartscripts_registry.json"

    source_paths: list[str] = []
    active_pack_names: set[str] = set()

    if ss_dir.is_dir():
        source_paths.append(_rel_path(ss_dir, repo_root))
        try:
            with os.scandir(ss_dir) as it:
                for entry in it:
                    name = entry.name
                    if name.endswith(".smartscript.json") and entry.is_file(follow_symlinks=False):
                        active_pack_names.add(name)
                    elif name == "packs" and entry.is_dir(follow_symlinks=False):
                        with os.scandir(entry.path) as pit:
                            for pentry in pit:
                                if pentry.is_dir(follow_symlinks=False) or pentry.name.endswith(".json"):
                                    active_pack_names.add(pentry.name)
        except OSError:
            pass

    if ops_ss_dir.is_dir():
        source_paths.append(_rel_path(ops_ss_dir, repo_root))
        try:
            with os.scandir(ops_ss_dir) as it:
                for entry in it:
                    if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                        active_pack_names.add(entry.name)
        except OSError:
            pass

    registry_obj = _read_json_file(registry_path)
    if isinstance(registry_obj, Mapping):
        source_paths.append(_rel_path(registry_path, repo_root))
        packs = registry_obj.get("packs") or registry_obj.get("smartscripts") or registry_obj.get("active_packs")
        if isinstance(packs, list):
            for idx, item in enumerate(packs):
                if isinstance(item, Mapping):
                    name = str(item.get("id") or item.get("name") or f"pack_{idx}")
                    active_pack_names.add(name)
                elif isinstance(item, str) and item.strip():
                    active_pack_names.add(item.strip())
        elif isinstance(packs, Mapping):
            for name in packs:
                active_pack_names.add(str(name))

    grad_records = _read_jsonl_tail(grad_path, tail_bytes)
    if grad_path.is_file():
        source_paths.append(_rel_path(grad_path, repo_root))

    depot_records = _read_jsonl_tail(depot_path, tail_bytes)
    if depot_path.is_file():
        source_paths.append(_rel_path(depot_path, repo_root))

    cutoff_7d = now - timedelta(days=_RECENT_GRADUATION_DAYS)
    recent_7d_graduations = 0
    for rec in grad_records:
        ts = _extract_entry_ts(rec)
        if ts is not None and ts >= cutoff_7d:
            recent_7d_graduations += 1

    graduated_count = len(grad_records)
    depot_promotions = len(depot_records)
    graduation_rate_per_day = round(recent_7d_graduations / _RECENT_GRADUATION_DAYS, 4)
    graduation_rate_per_week = round(float(recent_7d_graduations), 4)

    return {
        "active_packs": len(active_pack_names),
        "graduated_count": graduated_count,
        "depot_promotions": depot_promotions,
        "recent_7d_graduations": recent_7d_graduations,
        "graduation_rate_per_day": graduation_rate_per_day,
        "graduation_rate_per_week": graduation_rate_per_week,
        "sample_count": graduated_count + depot_promotions,
        "source_paths": source_paths,
    }


def _compute_routing_ledger_samples(
    repo_root: Path,
    routing_records: list[dict[str, Any]],
) -> dict[str, Any]:
    path = repo_root / ".ops" / "routing_ledger.jsonl"
    present = path.is_file()
    sample_count = len(routing_records)

    def _window_stats(window: list[dict[str, Any]]) -> tuple[float | None, float | None]:
        acc_vals: list[float] = []
        lat_vals: list[float] = []
        for rec in window:
            ok = _extract_bool(rec, ("correct", "success", "ok", "matched", "hit", "passed"))
            if ok is not None:
                acc_vals.append(1.0 if ok else 0.0)
            else:
                score = _extract_float(rec, ("accuracy", "score"))
                if score is not None:
                    acc_vals.append(score)
            lat = _extract_float(rec, ("latency_ms", "elapsed_ms", "duration_ms", "ms"))
            if lat is not None:
                lat_vals.append(lat)
        mean_acc = round(sum(acc_vals) / len(acc_vals), 4) if acc_vals else None
        mean_lat = round(sum(lat_vals) / len(lat_vals), 2) if lat_vals else None
        return mean_acc, mean_lat

    early_acc: float | None = None
    recent_acc: float | None = None
    acc_delta: float | None = None
    early_lat: float | None = None
    recent_lat: float | None = None
    lat_delta: float | None = None
    trend = "insufficient_data"

    if sample_count >= _MIN_ROUTING_SAMPLES_FOR_TREND:
        mid = sample_count // 2
        early_acc, early_lat = _window_stats(routing_records[:mid])
        recent_acc, recent_lat = _window_stats(routing_records[mid:])
        if early_acc is not None and recent_acc is not None:
            acc_delta = round(recent_acc - early_acc, 4)
        if early_lat is not None and recent_lat is not None:
            lat_delta = round(recent_lat - early_lat, 2)

        if acc_delta is not None:
            if acc_delta > 0.02:
                trend = "improving"
            elif acc_delta < -0.02:
                trend = "regressing"
            else:
                trend = "stable"
        elif lat_delta is not None:
            if lat_delta < -5.0:
                trend = "improving"
            elif lat_delta > 5.0:
                trend = "regressing"
            else:
                trend = "stable"

    return {
        "sample_count": sample_count,
        "early_window_accuracy": early_acc,
        "recent_window_accuracy": recent_acc,
        "accuracy_delta": acc_delta,
        "early_window_latency_ms": early_lat,
        "recent_window_latency_ms": recent_lat,
        "latency_delta_ms": lat_delta,
        "trend": trend,
        "present": present,
        "source_path": _rel_path(path, repo_root),
    }


def compute_compounding_scorecard(
    repo_root: Path | str | None = None,
    *,
    now_utc: datetime | None = None,
    tail_bytes: int = DEFAULT_TAIL_BYTES,
) -> dict[str, Any]:
    """Compute the live 4-System Compounding Scorecard & RSI Velocity metrics."""
    t0 = time.perf_counter()
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    now = _utc_now(now_utc)

    routing_records = _read_jsonl_tail(root / ".ops" / "routing_ledger.jsonl", tail_bytes)
    four_system_share = _compute_four_system_share(root, tail_bytes, routing_records)
    zero_rot = _compute_zero_rot(root, now, tail_bytes)
    organ_activation = _compute_organ_activation(root, tail_bytes)
    smartscripts = _compute_smartscripts(root, now, tail_bytes)
    routing_ledger_samples = _compute_routing_ledger_samples(root, routing_records)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": now.isoformat(),
        "repo_root": str(root),
        "elapsed_ms": elapsed_ms,
        "four_system_share": four_system_share,
        "degraded_organs": zero_rot,
        "organ_activation_audit": organ_activation,
        "smartscript_graduation": smartscripts,
        "routing_ledger_samples": routing_ledger_samples,
    }


def format_compounding_scorecard(scorecard: Mapping[str, Any]) -> str:
    """Format a scorecard dict as a concise, human-readable text report."""
    lines: list[str] = []
    schema = scorecard.get("schema_version", SCHEMA_VERSION)
    elapsed_ms = scorecard.get("elapsed_ms", 0.0)
    lines.append(f"4-System Compounding Scorecard (v{schema}, {elapsed_ms}ms)")

    share = scorecard.get("four_system_share", {})
    total_events = share.get("total_events", 0)
    lines.append(f"  Total Events: {total_events}")
    systems = share.get("systems", {})
    for key in ("s0_blood", "s1_jev", "s2_deepseek_floor", "s2_swarm"):
        entry = systems.get(key, {})
        label = entry.get("label", key)
        count = entry.get("count", 0)
        pct = entry.get("share_pct", 0.0)
        samples = entry.get("sample_count", 0)
        lines.append(f"    - {label}: {count} ({pct:.2f}%, n={samples})")

    rot = scorecard.get("degraded_organs", {})
    rot_status = "OK (zero rot)" if rot.get("zero_rot", True) else f"DEGRADED ({rot.get('active_count', 0)} active)"
    lines.append(
        f"  Zero-Rot: {rot_status} | active={rot.get('active_count', 0)} expired={rot.get('expired_count', 0)}"
    )

    org = scorecard.get("organ_activation_audit", {})
    lines.append(
        f"  Organ Activation: {org.get('active_count', 0)}/{org.get('total_count', 0)} "
        f"(ratio={org.get('ratio', 0.0):.2f}, streak={org.get('consecutive_full_streak', 0)})"
    )

    ss = scorecard.get("smartscript_graduation", {})
    lines.append(
        f"  SmartScripts: packs={ss.get('active_packs', 0)} "
        f"graduated={ss.get('graduated_count', 0)} "
        f"depot={ss.get('depot_promotions', 0)} "
        f"7d_rate={ss.get('graduation_rate_per_week', 0.0)}/wk"
    )

    rl = scorecard.get("routing_ledger_samples", {})
    lines.append(
        f"  Routing Curve: trend={rl.get('trend', 'insufficient_data')} "
        f"n={rl.get('sample_count', 0)} "
        f"acc_delta={rl.get('accuracy_delta')} "
        f"lat_delta_ms={rl.get('latency_delta_ms')}"
    )
    return "\n".join(lines)
